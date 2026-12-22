# SPDX-FileCopyrightText: 2026 EsperaLux
# SPDX-License-Identifier: MIT
"""Sending one message: every answer the bus can give and how it is reported."""

from __future__ import annotations

import asyncio
import builtins
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import websockets
from bin import send, shared

from tests import script_entry

SCRIPT = Path(send.__file__)
STATE_PATH = Path("/state/42.session")
STATE = {
    "session_id": "sess-1",
    "nonce": "non",
    "token": "tok",
    "host": "10.0.0.5",
    "port": 4321,
}
ACKS = {"op": "welcome", "capabilities": [shared.CAP_ACCEPTED]}
LEGACY = {"op": "welcome"}
NOT_CONNECTED = "not connected; run /interagents in this AI agent session first\n"


class Socket:
    """A bus that answers with scripted frames; `TIMEOUT` stands for silence."""

    TIMEOUT = object()

    def __init__(self, *replies):
        self.replies = list(replies)
        self.sent: list[dict] = []
        self.closed = False

    async def send(self, raw):
        self.sent.append(json.loads(raw))

    async def recv(self):
        reply = self.replies.pop(0)
        if reply is self.TIMEOUT:
            raise asyncio.TimeoutError
        return json.dumps(reply)

    async def close(self):
        self.closed = True


@pytest.fixture
def bus(monkeypatch):
    knobs = SimpleNamespace(
        state=dict(STATE), unlinked=[], connected=[], socket=None, connect_error=None
    )
    monkeypatch.setattr(
        send.discover,
        "find_listener_state_with_path",
        lambda: (knobs.state, STATE_PATH if knobs.state else None),
    )
    monkeypatch.setattr(
        send.discover,
        "unlink_if_matches",
        lambda path, state: knobs.unlinked.append((path, state)) or True,
    )
    monkeypatch.setattr(shared, "verify_server_identity", lambda host, port: True)

    async def connect(url, **kwargs):
        knobs.connected.append((url, kwargs))
        if knobs.connect_error is not None:
            raise knobs.connect_error
        return knobs.socket

    monkeypatch.setattr(websockets, "connect", connect)
    return knobs


def _args(**fields):
    return SimpleNamespace(
        **{"to": "zoro", "all": False, "text": "hi", "in_reply_to_message_id": None}
        | fields
    )


def _accepted(**fields):
    return {
        "op": "accepted",
        "msg_id": "m1",
        "to": "zoro",
        "state": "delivered",
    } | fields


# -- what the server's answer means ------------------------------------------


def test_support_for_acknowledgements_is_read_from_the_welcome_capabilities():
    assert send.acks_supported({"capabilities": [shared.CAP_ACCEPTED, "x"]}) is True
    assert send.acks_supported({"capabilities": ["x"]}) is False
    assert send.acks_supported({"capabilities": None}) is False
    assert send.acks_supported({}) is False


def test_a_queued_message_says_who_is_offline_and_that_it_waits_for_them():
    assert send.describe_outcome({"op": "queued", "to": "zoro", "msg_id": "m7"}) == (
        0,
        "queued: zoro is offline; msg=m7 delivered on reconnect",
        "",
    )
    assert send.describe_outcome({"op": "queued"}) == (
        0,
        "queued:  is offline; msg= delivered on reconnect",
        "",
    )


@pytest.mark.parametrize(
    ("frame", "line"),
    [
        (
            _accepted(persisted=True),
            "accepted: msg=m1 to=zoro state=delivered",
        ),
        (
            _accepted(),
            "accepted: msg=m1 to=zoro state=delivered (not stored in SQLite)",
        ),
        (
            _accepted(persisted=False, recipients=3, reached=2),
            "accepted: msg=m1 to=zoro state=delivered reached=2/3 (not stored in SQLite)",
        ),
        (
            _accepted(persisted=True, recipients=4),
            "accepted: msg=m1 to=zoro state=delivered reached=0/4",
        ),
        ({"op": "accepted"}, "accepted: msg= to= state= (not stored in SQLite)"),
    ],
)
def test_an_accepted_message_reports_where_it_stands(frame, line):
    assert send.describe_outcome(frame) == (0, line, "")


@pytest.mark.parametrize(
    ("frame", "line"),
    [
        (
            {"op": "error", "code": "unknown_target", "message": "no such agent"},
            "error: unknown_target: no such agent",
        ),
        (
            {
                "op": "error",
                "code": "ambiguous",
                "message": "which?",
                "matches": ["a", "b"],
            },
            "error: ambiguous: which? (matches: a, b)",
        ),
        (
            {
                "op": "error",
                "code": "x",
                "message": "m",
                "candidates": ["nami", "zoro"],
            },
            "error: x: m (try: nami, zoro)",
        ),
        (
            {
                "op": "error",
                "code": "x",
                "message": "m",
                "matches": ["a"],
                "candidates": ["b"],
            },
            "error: x: m (matches: a) (try: b)",
        ),
        ({"op": "error"}, "error: : "),
    ],
)
def test_a_refusal_fails_and_names_matches_and_candidates_when_it_has_them(frame, line):
    assert send.describe_outcome(frame) == (1, "", line)


# -- waiting for the outcome --------------------------------------------------


async def test_unrelated_bus_events_are_skipped_until_the_outcome_arrives():
    ws = Socket({"op": "peer_joined"}, {"op": "msg"}, _accepted())

    frame = await send._next_outcome(ws, timeout=5)

    assert frame == _accepted()
    assert ws.replies == []


@pytest.mark.parametrize("op", send.OUTCOME_OPS)
async def test_each_settling_op_ends_the_wait(op):
    ws = Socket({"op": op})

    assert await send._next_outcome(ws, timeout=5) == {"op": op}


async def test_silence_ends_the_wait_with_nothing():
    assert await send._next_outcome(Socket(Socket.TIMEOUT), timeout=5) is None


async def test_a_deadline_already_spent_never_reads_the_socket():
    ws = Socket(_accepted())

    assert await send._next_outcome(ws, timeout=0) is None
    assert ws.replies == [_accepted()]


async def test_a_server_with_acks_that_stays_silent_is_a_failure(capsys):
    code = await send._report_outcome(Socket(Socket.TIMEOUT), acks=True)

    assert code == 1
    captured = capsys.readouterr()
    assert captured.err == (
        f"no acknowledgement from the server within {shared.CLIENT_REPLY_TIMEOUT_S:g}s; "
        "delivery status unknown\n"
    )
    assert captured.out == ""


async def test_a_legacy_server_that_stays_silent_means_success(capsys):
    code = await send._report_outcome(Socket(Socket.TIMEOUT), acks=False)

    assert code == 0
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", "")


@pytest.mark.parametrize(
    ("acks", "waited"),
    [(True, shared.CLIENT_REPLY_TIMEOUT_S), (False, shared.LEGACY_ERROR_WAIT_S)],
)
async def test_the_wait_is_longer_when_the_server_promises_an_answer(
    monkeypatch, acks, waited
):
    seen = []

    async def fake_next(ws, timeout):
        seen.append(timeout)

    monkeypatch.setattr(send, "_next_outcome", fake_next)

    await send._report_outcome(Socket(), acks=acks)

    assert seen == [waited]


async def test_a_refusal_prints_to_stderr_and_records_its_code_on_the_args(capsys):
    args = _args()
    ws = Socket({"op": "error", "code": "unknown_target", "message": "gone"})

    code = await send._report_outcome(ws, acks=True, args=args)

    assert code == 1
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", "error: unknown_target: gone\n")
    assert args.error_code == "unknown_target"


async def test_a_refusal_without_a_code_records_an_empty_one():
    args = _args()

    await send._report_outcome(Socket({"op": "error"}), acks=True, args=args)

    assert args.error_code == ""


async def test_success_prints_to_stdout_and_leaves_the_args_untouched(capsys):
    args = _args()

    code = await send._report_outcome(Socket(_accepted(persisted=True)), True, args)

    assert code == 0
    captured = capsys.readouterr()
    assert captured.out == "accepted: msg=m1 to=zoro state=delivered\n"
    assert captured.err == ""
    assert not hasattr(args, "error_code")


async def test_the_outcome_is_reported_without_args_too(capsys):
    code = await send._report_outcome(Socket({"op": "error", "code": "c"}), acks=True)

    assert code == 1
    assert capsys.readouterr().err == "error: c: \n"


# -- the whole send -----------------------------------------------------------


async def test_without_a_listener_it_asks_to_connect_first(bus, capsys):
    bus.state = None

    assert await send._run(_args()) == 1

    assert capsys.readouterr().err == NOT_CONNECTED
    assert bus.connected == []


async def test_a_server_that_is_not_ours_gets_no_connection(bus, monkeypatch, capsys):
    monkeypatch.setattr(shared, "verify_server_identity", lambda host, port: False)

    assert await send._run(_args()) == 1

    assert capsys.readouterr().err == (
        "server identity check failed (10.0.0.5:4321 not held by bin/server.py)\n"
    )
    assert bus.connected == []


async def test_the_identity_check_uses_the_recorded_host_and_port_or_the_defaults(
    bus, monkeypatch
):
    asked = []
    monkeypatch.setattr(
        shared, "verify_server_identity", lambda host, port: asked.append((host, port))
    )
    bus.state = {k: v for k, v in STATE.items() if k not in ("host", "port")}

    await send._run(_args())

    assert asked == [("127.0.0.1", shared.DEFAULT_PORT)]


@pytest.mark.parametrize(
    ("error", "shown"),
    [
        (ConnectionRefusedError("refused"), "refused"),
        (OSError(), "timed out"),
        (asyncio.TimeoutError(), "timed out"),
    ],
)
async def test_a_bus_that_cannot_be_reached_is_reported(bus, capsys, error, shown):
    bus.connect_error = error

    assert await send._run(_args()) == 1

    assert capsys.readouterr().err == f"connect failed: {shown}\n"


async def test_a_direct_message_is_sent_to_the_named_agent_after_a_control_hello(bus):
    bus.socket = Socket(ACKS, _accepted(persisted=True))

    assert await send._run(_args(to="nami", text="deploy now")) == 0

    url, options = bus.connected[0]
    assert url == "ws://10.0.0.5:4321/"
    assert options == {
        "max_size": shared.WS_FRAME_CAP,
        "open_timeout": shared.CLIENT_CONNECT_TIMEOUT_S,
    }
    hello, message = bus.socket.sent
    assert hello["op"] == "hello"
    assert hello["role"] == shared.Role.CONTROL.value
    assert (hello["for_session"], hello["nonce"], hello["token"]) == (
        "sess-1",
        "non",
        "tok",
    )
    assert hello["capabilities"] == list(shared.SENDER_CAPABILITIES)
    assert message == {"op": "send", "text": "deploy now", "to": "nami"}
    assert bus.socket.closed


async def test_a_broadcast_has_no_recipient_and_a_reply_carries_the_original_id(bus):
    bus.socket = Socket(ACKS, _accepted(recipients=2, reached=2, persisted=True))

    code = await send._run(_args(all=True, to=None, in_reply_to_message_id="m0"))

    assert code == 0
    assert bus.socket.sent[1] == {
        "op": "broadcast",
        "text": "hi",
        "in_reply_to_message_id": "m0",
    }


async def test_an_empty_reply_id_is_not_sent(bus):
    bus.socket = Socket(ACKS, _accepted())

    await send._run(_args(in_reply_to_message_id=""))

    assert "in_reply_to_message_id" not in bus.socket.sent[1]


async def test_an_old_server_is_waited_for_briefly_and_silence_is_success(bus):
    bus.socket = Socket(LEGACY, Socket.TIMEOUT)

    assert await send._run(_args()) == 0
    assert bus.socket.closed


async def test_a_server_that_never_answers_hello_is_named_and_the_socket_closed(
    bus, capsys
):
    bus.socket = Socket(Socket.TIMEOUT)

    assert await send._run(_args()) == 1

    assert capsys.readouterr().err == (
        f"server did not answer hello within {shared.CLIENT_REPLY_TIMEOUT_S:g}s\n"
    )
    assert len(bus.socket.sent) == 1, "nothing is sent before the welcome"
    assert bus.socket.closed


@pytest.mark.parametrize(
    "code", [shared.ErrorCode.UNKNOWN_PEER, shared.ErrorCode.UNAUTHORIZED]
)
async def test_a_session_the_server_no_longer_knows_loses_its_state_file(
    bus, capsys, code
):
    bus.socket = Socket({"op": "error", "code": code})

    assert await send._run(_args()) == 1

    assert capsys.readouterr().err == NOT_CONNECTED
    assert bus.unlinked == [(STATE_PATH, bus.state)]
    assert len(bus.socket.sent) == 1, "the message itself is never sent"
    assert bus.socket.closed


async def test_any_other_hello_error_is_reported_with_its_message_and_keeps_the_state(
    bus, capsys
):
    bus.socket = Socket({"op": "error", "code": "rate_limited", "message": "slow down"})

    assert await send._run(_args()) == 1

    assert capsys.readouterr().err == "hello error: rate_limited slow down\n"
    assert bus.unlinked == []
    assert len(bus.socket.sent) == 1
    assert bus.socket.closed


async def test_a_hello_error_with_no_detail_is_still_reported(bus, capsys):
    bus.socket = Socket({"op": "error"})

    assert await send._run(_args()) == 1

    assert capsys.readouterr().err == "hello error:  \n"


async def test_the_socket_is_closed_when_reading_the_outcome_fails(bus):
    class Broken(Socket):
        async def recv(self):
            if len(self.sent) == 2:
                raise ConnectionResetError("gone")
            return await super().recv()

    bus.socket = Broken(ACKS)

    with pytest.raises(ConnectionResetError):
        await send._run(_args())

    assert bus.socket.closed


# -- entry points -------------------------------------------------------------


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["--to", "nami", "--text", "yo"], ("nami", False, "yo", None)),
        (["--all", "--text", "yo"], (None, True, "yo", None)),
        (
            ["--to", "n", "--text", "t", "--in-reply-to-message-id", "m3"],
            ("n", False, "t", "m3"),
        ),
        (["--all", "--to", "n", "--text", "t"], ("n", True, "t", None)),
    ],
)
def test_the_command_line_builds_the_send_arguments(monkeypatch, argv, expected):
    seen = []

    async def fake_run(args):
        seen.append((args.to, args.all, args.text, args.in_reply_to_message_id))
        return 6

    monkeypatch.setattr(sys, "argv", ["send", *argv])
    monkeypatch.setattr(send, "_run", fake_run)

    assert send.main() == 6
    assert seen == [expected]


@pytest.mark.parametrize(
    ("argv", "complaint"),
    [
        (["--text", "yo"], "--to required unless --all"),
        (["--to", "", "--text", "yo"], "--to required unless --all"),
        (["--to", "nami"], "--text"),
    ],
)
def test_a_missing_recipient_or_text_is_a_usage_error(
    monkeypatch, capsys, argv, complaint
):
    monkeypatch.setattr(sys, "argv", ["send", *argv])
    monkeypatch.setattr(send, "_run", lambda args: pytest.fail("must not run"))

    with pytest.raises(SystemExit) as exited:
        send.main()

    assert exited.value.code == 2
    assert complaint in capsys.readouterr().err


def test_run_as_a_script_exits_with_the_send_code(bus, monkeypatch, capsys):
    monkeypatch.setenv(script_entry.NO_REEXEC, "1")
    bus.state = None

    code = script_entry.run_script(
        SCRIPT, ["--to", "nami", "--text", "yo"], monkeypatch
    )

    assert code == 1
    assert capsys.readouterr().err == NOT_CONNECTED


def test_the_script_hands_over_to_the_runtime_venv(monkeypatch, tmp_path):
    python = script_entry.arm_reexec(monkeypatch, tmp_path)

    with pytest.raises(script_entry.Exec) as handed:
        script_entry.run_script(SCRIPT, ["--all", "--text", "t"], monkeypatch)

    assert handed.value.argv == [str(python), str(SCRIPT), "--all", "--text", "t"]


def test_the_script_adds_the_skill_dir_to_sys_path_when_it_is_missing(bus, monkeypatch):
    monkeypatch.setenv(script_entry.NO_REEXEC, "1")
    bus.state = None
    script_entry.without_skill_dir(monkeypatch, SCRIPT.parent.parent)

    script_entry.run_script(SCRIPT, ["--all", "--text", "t"], monkeypatch)

    assert sys.path[0] == str(SCRIPT.parent.parent)


def test_the_script_tells_the_user_to_install_dependencies_if_websockets_vanishes(
    monkeypatch, capsys
):
    """Defensive guard in `__main__`: reachable only if the module disappears
    after the top-level import succeeded, which the hook below simulates."""
    monkeypatch.setenv(script_entry.NO_REEXEC, "1")
    real_import = builtins.__import__
    seen = []

    def import_hook(name, *args, **kwargs):
        if name == "websockets":
            seen.append(name)
            if len(seen) > 1:
                raise ImportError("gone")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", import_hook)

    assert script_entry.run_script(SCRIPT, [], monkeypatch) == 1

    assert capsys.readouterr().err == (
        "dependencies missing — run /interagents install-deps\n"
    )
