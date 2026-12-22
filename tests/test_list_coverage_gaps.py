# SPDX-FileCopyrightText: 2026 EsperaLux
# SPDX-License-Identifier: MIT
"""The listing command: every way the bus can answer, and what it warns about."""

from __future__ import annotations

import asyncio
import builtins
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
import websockets
from bin import identity, shared
from bin import list as list_cli

from tests import script_entry

SCRIPT = Path(list_cli.__file__)
PAST = "2026-01-01T00:00:00+00:00"
NOW = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
STATE_PATH = Path("/state/42.session")
STATE = {
    "name": "milk",
    "session_id": "sess-1",
    "listener_pid": 77,
    "host": "10.0.0.5",
    "port": 4321,
    "token": "tok",
    "nonce": "non",
}


class FrozenDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW


class Socket:
    """A bus that answers with scripted frames; a Timeout entry times out."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.sent: list[dict] = []
        self.closed = False

    async def send(self, raw):
        self.sent.append(json.loads(raw))

    async def recv(self):
        reply = self.replies.pop(0)
        if reply is asyncio.TimeoutError:
            raise asyncio.TimeoutError
        return json.dumps(reply)

    async def close(self):
        self.closed = True


@pytest.fixture
def bus(monkeypatch):
    """Patches the state lookup, identity check and connection; returns knobs."""
    knobs = SimpleNamespace(
        state=dict(STATE), unlinked=[], connected=[], socket=None, connect_error=None
    )
    monkeypatch.setattr(
        list_cli.discover,
        "find_listener_state_with_path",
        lambda: (knobs.state, STATE_PATH if knobs.state else None),
    )
    monkeypatch.setattr(
        list_cli.discover,
        "unlink_if_matches",
        lambda path, state: knobs.unlinked.append((path, state)) or True,
    )
    monkeypatch.setattr(shared, "verify_server_identity", lambda host, port: True)
    monkeypatch.setattr(identity, "live_holders", lambda: ({}, True))
    monkeypatch.setattr(list_cli, "datetime", FrozenDatetime)

    async def connect(url, **kwargs):
        knobs.connected.append((url, kwargs))
        if knobs.connect_error is not None:
            raise knobs.connect_error
        return knobs.socket

    monkeypatch.setattr(websockets, "connect", connect)
    return knobs


def _args(**flags):
    return SimpleNamespace(**{"self": False, "all": False, **flags})


def _session(**fields):
    return {
        "name": "nami",
        "label": "claude",
        "cwd": "/work/repo",
        "since": "2026-06-01T11:59:00+00:00",
        "session_id": "0123456789abcdef",
        **fields,
    }


WELCOME = {"op": "welcome"}


def _listing(*sessions, **extra):
    return {
        "op": "list_ok",
        "sessions": list(sessions),
        "receive_checked": True,
        **extra,
    }


# -- elapsed time -------------------------------------------------------------


@pytest.mark.parametrize(
    ("since", "shown"),
    [
        ("2026-06-01T11:59:59+00:00", "1s"),
        ("2026-06-01T11:59:01+00:00", "59s"),
        ("2026-06-01T11:59:00+00:00", "1m"),
        ("2026-06-01T11:00:01+00:00", "59m"),
        ("2026-06-01T11:00:00+00:00", "1h"),
        ("2026-05-30T12:00:00+00:00", "48h"),
        ("", "?"),
        ("yesterday", "?"),
    ],
)
def test_elapsed_time_is_shown_in_the_largest_whole_unit(bus, since, shown):
    assert list_cli._format_since(since) == shown


# -- warnings -----------------------------------------------------------------


def test_the_message_owed_says_how_many_and_for_how_long(bus):
    entry = {"waiting": 3, "since": "2026-06-01T09:00:00+00:00"}

    assert list_cli._owed(entry) == "3 mensajes esperando desde hace 3h"


@pytest.mark.parametrize(
    ("holders", "expected"),
    [
        (({"nami": [5]}, True), "PID 5"),
        (({"nami": [5, 6]}, True), "PIDs 5, 6"),
        (({"nami": [5]}, False), "PID 5, puede haber otros sin comprobar"),
        (({"nami": [5, 6]}, False), "PIDs 5, 6, puede haber otros sin comprobar"),
        (({}, True), "ya no encuentro ese proceso"),
        (({"other": [9]}, True), "ya no encuentro ese proceso"),
        (({}, False), "NO PUDE comprobar con qué PID"),
        (({"nami": []}, False), "NO PUDE comprobar con qué PID"),
    ],
)
def test_the_process_backing_a_live_name_is_named_as_far_as_it_could_be_checked(
    holders, expected
):
    assert list_cli._backing("nami", holders) == expected


def test_a_state_this_build_does_not_know_is_shown_as_deaf_with_its_raw_name():
    entry = {"name": "zoro", "state": "brand_new", "waiting": 1, "since": PAST}

    assert list_cli._why_deaf(entry, ({}, True)) == "brand_new"
    assert list_cli._deaf_lines([entry], ({}, True)) == [
        f"NO RECIBE: zoro (brand_new); 1 mensajes esperando desde hace "
        f"{list_cli._format_since(PAST)}"
    ]


def test_deaf_lines_leave_out_sessions_that_ended_are_unknown_or_stale(bus):
    entries = [
        {"name": n, "state": s, "waiting": 1, "since": PAST}
        for n, s in [
            ("a", "ended"),
            ("b", "unknown"),
            ("c", "stale"),
            ("d", "unconfirmed"),
        ]
    ]

    lines = list_cli._deaf_lines(entries, ({}, True))

    assert [line.split(":")[1].split()[0] for line in lines] == ["d"]
    assert "conectado pero no confirma" in lines[0]


def test_absent_lines_tell_ended_and_unknown_apart_from_deaf(bus):
    entries = [
        {
            "name": "a",
            "state": "ended",
            "waiting": 2,
            "since": "2026-06-01T11:59:00+00:00",
        },
        {
            "name": "b",
            "state": "unknown",
            "waiting": 1,
            "since": "2026-06-01T11:59:30+00:00",
        },
        {"name": "c", "state": "no_monitor", "waiting": 1, "since": PAST},
    ]

    assert list_cli._absent_lines(entries, show_stale=False) == [
        "SESIÓN TERMINADA: a (su sesión terminó); 2 mensajes esperando desde hace 1m",
        "NO SE SABE: b (sin proceso conocido); 1 mensajes esperando desde hace 30s",
    ]


@pytest.mark.parametrize(
    ("show_stale", "who"),
    [(True, ": old1, old2"), (False, " (--all los nombra)")],
)
def test_stale_names_are_counted_and_only_named_on_request(bus, show_stale, who):
    entries = [
        {"name": "old1", "state": "stale", "waiting": 2, "since": PAST},
        {"name": "old2", "state": "stale", "waiting": 5, "since": PAST},
    ]

    assert list_cli._absent_lines(entries, show_stale) == [
        "SIN DATOS: 2 nombres sin actividad en 7 días tienen 7 mensajes esperando; "
        f"no se sabe si existen{who}"
    ]


def test_there_is_no_stale_line_when_nothing_is_stale(bus):
    entries = [{"name": "a", "state": "ended", "waiting": 1, "since": PAST}]

    assert not any(
        line.startswith("SIN DATOS") for line in list_cli._absent_lines(entries, True)
    )


def test_a_listing_that_may_be_incomplete_says_who_is_missing_and_why(bus):
    resp = {
        "missing": [
            {"name": "luffy", "reason": "reconnecting", "gone_seconds": 12},
            {"name": "zoro", "reason": "closed", "gone_seconds": 90},
        ],
        "warming_up": True,
    }

    assert list_cli._warnings(resp) == [
        "PARCIAL: faltan luffy (reconnecting, 12s ago), zoro (closed, 90s ago)",
        "PARCIAL: el servidor acaba de arrancar; pueden faltar agentes",
    ]


def test_a_clean_listing_warns_about_nothing(bus):
    resp = {
        "sessions": [_session(), _session(unanswered=0)],
        "receive_checked": True,
        "processes_checked": True,
        "missing": [],
        "cannot_receive": [],
    }

    assert list_cli._warnings(resp) == []


def test_an_unanswered_peer_is_flagged_with_how_long_it_has_been_silent(bus):
    resp = {
        "sessions": [
            _session(
                name="zoro", unanswered=2, unanswered_since="2026-06-01T10:00:00+00:00"
            ),
            _session(name="sanji", unanswered=1),
        ]
    }

    assert list_cli._warnings(resp) == [
        "SIN LEER: zoro tiene 2 mensajes sin responder desde hace 2h y no ha enviado "
        "nada desde entonces",
        "SIN LEER: sanji tiene 1 mensajes sin responder desde hace ? y no ha enviado "
        "nada desde entonces",
    ]


def test_unverified_checks_are_reported_each_in_its_own_line(bus):
    resp = {"receive_checked": False, "processes_checked": False}

    assert list_cli._warnings(resp) == [
        "NO PUDE comprobar quién no está recibiendo",
        "NO PUDE comprobar qué procesos siguen vivos",
    ]


def test_warnings_come_in_a_fixed_order_with_absent_lines_last(bus):
    resp = {
        "missing": [{"name": "m", "reason": "r", "gone_seconds": 1}],
        "warming_up": True,
        "cannot_receive": [
            {"name": "d", "state": "unconfirmed", "waiting": 1, "since": PAST},
            {"name": "e", "state": "ended", "waiting": 1, "since": PAST},
        ],
        "receive_checked": False,
        "sessions": [_session(name="s", unanswered=1, unanswered_since=PAST)],
        "processes_checked": False,
    }

    kinds = [line.split(":")[0] for line in list_cli._warnings(resp)]

    assert kinds == [
        "PARCIAL",
        "PARCIAL",
        "NO RECIBE",
        "NO PUDE comprobar quién no está recibiendo",
        "SIN LEER",
        "NO PUDE comprobar qué procesos siguen vivos",
        "SESIÓN TERMINADA",
    ]


# -- this session -------------------------------------------------------------


async def test_without_a_listener_the_self_view_says_not_connected(bus, capsys):
    bus.state = None

    assert await list_cli._run(_args(self=True)) == 0

    captured = capsys.readouterr()
    assert captured.out == "not connected\n"
    assert captured.err == ""


async def test_without_a_listener_the_listing_asks_to_connect_first(bus, capsys):
    bus.state = None

    assert await list_cli._run(_args()) == 1

    captured = capsys.readouterr()
    assert captured.err == (
        "not connected; run /interagents in this AI agent session first\n"
    )
    assert captured.out == ""
    assert bus.connected == []


async def test_a_live_listener_prints_its_own_identity(bus, monkeypatch, capsys):
    monkeypatch.setattr(shared, "safe_pid_alive", lambda pid: pid == 77)

    assert await list_cli._run(_args(self=True)) == 0

    assert capsys.readouterr().out.splitlines() == [
        "name=milk",
        "session_id=sess-1",
        "listener_pid=77",
        "host=10.0.0.5",
        "port=4321",
    ]
    assert bus.unlinked == []


async def test_a_nameless_listener_without_host_or_port_shows_the_defaults(
    bus, monkeypatch, capsys
):
    bus.state = {"session_id": "s", "listener_pid": 5}
    monkeypatch.setattr(shared, "safe_pid_alive", lambda pid: True)

    await list_cli._run(_args(self=True))

    assert capsys.readouterr().out.splitlines() == [
        "name=(unnamed)",
        "session_id=s",
        "listener_pid=5",
        "host=127.0.0.1",
        f"port={shared.DEFAULT_PORT}",
    ]


@pytest.mark.parametrize("pid", [0, 77])
async def test_a_dead_or_missing_listener_pid_cleans_the_state_up(
    bus, monkeypatch, capsys, pid
):
    bus.state["listener_pid"] = pid
    monkeypatch.setattr(shared, "safe_pid_alive", lambda p: False)

    assert await list_cli._run(_args(self=True)) == 0

    assert capsys.readouterr().out == "not connected (stale state cleaned up)\n"
    assert bus.unlinked == [(STATE_PATH, bus.state)]


# -- the listing --------------------------------------------------------------


async def test_a_server_that_is_not_ours_gets_no_connection(bus, monkeypatch, capsys):
    monkeypatch.setattr(shared, "verify_server_identity", lambda host, port: False)

    assert await list_cli._run(_args()) == 1

    assert capsys.readouterr().err == (
        "server identity check failed (10.0.0.5:4321 not held by bin/server.py)\n"
    )
    assert bus.connected == []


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

    assert await list_cli._run(_args()) == 1

    assert capsys.readouterr().err == f"connect failed: {shown}\n"


async def test_the_listing_connects_to_the_recorded_host_and_says_hello_as_control(
    bus,
):
    bus.socket = Socket(WELCOME, _listing())

    await list_cli._run(_args())

    url, options = bus.connected[0]
    assert url == "ws://10.0.0.5:4321/"
    assert options == {
        "max_size": shared.WS_FRAME_CAP,
        "open_timeout": shared.CLIENT_CONNECT_TIMEOUT_S,
    }
    hello, request = bus.socket.sent
    assert request == {"op": "list"}
    assert hello["op"] == "hello"
    assert hello["role"] == shared.Role.CONTROL.value
    assert (hello["for_session"], hello["nonce"], hello["token"]) == (
        "sess-1",
        "non",
        "tok",
    )
    assert (hello["name"], hello["label"]) == ("", "")


async def test_a_server_that_never_answers_hello_is_named_and_the_socket_closed(
    bus, capsys
):
    bus.socket = Socket(asyncio.TimeoutError)

    assert await list_cli._run(_args()) == 1

    assert capsys.readouterr().err == (
        f"server did not answer hello within {shared.CLIENT_REPLY_TIMEOUT_S:g}s\n"
    )
    assert bus.socket.closed


@pytest.mark.parametrize(
    "code", [shared.ErrorCode.UNKNOWN_PEER, shared.ErrorCode.UNAUTHORIZED]
)
async def test_a_session_the_server_no_longer_knows_loses_its_state_file(
    bus, capsys, code
):
    bus.socket = Socket({"op": "error", "code": code})

    assert await list_cli._run(_args()) == 1

    assert capsys.readouterr().err == (
        "not connected; run /interagents in this AI agent session first\n"
    )
    assert bus.unlinked == [(STATE_PATH, bus.state)]
    assert bus.socket.closed


async def test_any_other_hello_error_is_reported_and_keeps_the_state(bus, capsys):
    bus.socket = Socket({"op": "error", "code": "rate_limited"})

    assert await list_cli._run(_args()) == 1

    assert capsys.readouterr().err == "hello error: rate_limited\n"
    assert bus.unlinked == []
    assert bus.socket.closed


async def test_a_hello_error_without_a_code_is_reported_with_an_empty_code(bus, capsys):
    bus.socket = Socket({"op": "error"})

    assert await list_cli._run(_args()) == 1

    assert capsys.readouterr().err == "hello error: \n"
    assert bus.unlinked == []


async def test_a_server_that_never_answers_the_list_request_is_named(bus, capsys):
    bus.socket = Socket(WELCOME, asyncio.TimeoutError)

    assert await list_cli._run(_args()) == 1

    assert capsys.readouterr().err == (
        f"server did not answer list within {shared.CLIENT_REPLY_TIMEOUT_S:g}s\n"
    )
    assert bus.socket.closed


async def test_an_answer_that_is_not_a_listing_is_shown_and_fails(bus, capsys):
    bus.socket = Socket(WELCOME, {"op": "nope"})

    assert await list_cli._run(_args()) == 1

    captured = capsys.readouterr()
    assert captured.err == "unexpected response: {'op': 'nope'}\n"
    assert captured.out == ""
    assert bus.socket.closed


async def test_the_table_lists_each_session_and_marks_those_that_cannot_receive(
    bus, capsys
):
    long_cwd = "/very/long/path/" + "d" * 60
    bus.socket = Socket(
        WELCOME,
        _listing(
            _session(name="nami", cwd="/work/repo"),
            _session(name="", label="", cwd=long_cwd, session_id="ffffffffffffffff"),
            _session(name="zoro", since="2026-06-01T10:00:00+00:00"),
            cannot_receive=[
                {"name": "zoro", "state": "no_monitor", "waiting": 1, "since": PAST},
                {"name": "nami", "state": "ended", "waiting": 1, "since": PAST},
            ],
        ),
    )

    assert await list_cli._run(_args()) == 0

    out = capsys.readouterr().out.splitlines()
    assert out[0] == f"{'NAME':<24} {'LABEL':<24} {'CWD':<40} {'SINCE':<8} ID"
    assert (
        out[1] == f"{'nami':<24} {'claude':<24} {'/work/repo':<40} {'1m':<8} 01234567"
    )
    shortened = "…" + long_cwd[-37:]
    assert len(shortened) == 38
    assert out[2] == f"{'(unnamed)':<24} {'':<24} {shortened:<40} {'1m':<8} ffffffff"
    assert (
        out[3]
        == f"{'zoro':<24} {'claude':<24} {'/work/repo':<40} {'2h':<8} 01234567 NO-RECIBE"
    )
    assert len(out) == 4
    assert bus.socket.closed


async def test_a_cwd_of_exactly_38_characters_is_not_shortened(bus, capsys):
    cwd = "/" + "c" * 37
    bus.socket = Socket(WELCOME, _listing(_session(cwd=cwd)))

    await list_cli._run(_args())

    assert cwd in capsys.readouterr().out


async def test_a_session_with_missing_fields_still_gets_a_row(bus, capsys):
    bus.socket = Socket(WELCOME, _listing({}))

    await list_cli._run(_args())

    row = capsys.readouterr().out.splitlines()[1]
    assert row == f"{'(unnamed)':<24} {'':<24} {'':<40} {'?':<8} "


async def test_an_older_server_is_named_as_the_reason_receiving_was_not_checked(
    bus, capsys
):
    bus.socket = Socket(WELCOME, {"op": "list_ok", "sessions": []})

    assert await list_cli._run(_args()) == 0

    assert capsys.readouterr().err == (
        "NO PUDE comprobar quién no está recibiendo: el servidor es de una "
        "versión anterior\n"
    )


async def test_warnings_go_to_stderr_and_the_flag_all_names_the_stale(bus, capsys):
    stale = {"name": "viejo", "state": "stale", "waiting": 4, "since": PAST}
    bus.socket = Socket(WELCOME, _listing(cannot_receive=[stale]))

    assert await list_cli._run(_args(all=True)) == 0

    captured = capsys.readouterr()
    assert captured.err == (
        "SIN DATOS: 1 nombres sin actividad en 7 días tienen 4 mensajes esperando; "
        "no se sabe si existen: viejo\n"
    )
    assert "viejo" not in captured.out


async def test_without_the_all_flag_the_stale_are_not_named(bus, capsys):
    stale = {"name": "viejo", "state": "stale", "waiting": 4, "since": PAST}
    bus.socket = Socket(WELCOME, _listing(cannot_receive=[stale]))

    await list_cli._run(SimpleNamespace(self=False))

    assert "(--all los nombra)" in capsys.readouterr().err


async def test_a_partial_listing_exits_with_the_partial_code(bus):
    bus.socket = Socket(WELCOME, _listing(partial=True))

    assert await list_cli._run(_args()) == list_cli.EXIT_PARTIAL == 3


async def test_a_complete_listing_exits_zero(bus):
    bus.socket = Socket(WELCOME, _listing(partial=False))

    assert await list_cli._run(_args()) == 0


# -- entry points -------------------------------------------------------------


@pytest.mark.parametrize(
    ("argv", "flags"),
    [
        ([], (False, False)),
        (["--self"], (True, False)),
        (["--all", "--self"], (True, True)),
    ],
)
def test_the_command_line_selects_self_and_all(monkeypatch, argv, flags):
    seen = []

    async def fake_run(args):
        seen.append((args.self, args.all))
        return 9

    monkeypatch.setattr(sys, "argv", ["list", *argv])
    monkeypatch.setattr(list_cli, "_run", fake_run)

    assert list_cli.main() == 9
    assert seen == [flags]


def test_run_as_a_script_exits_with_the_listing_code(bus, monkeypatch, capsys):
    monkeypatch.setenv(script_entry.NO_REEXEC, "1")
    bus.state = None

    assert script_entry.run_script(SCRIPT, ["--self"], monkeypatch) == 0
    assert capsys.readouterr().out == "not connected\n"


def test_the_script_hands_over_to_the_runtime_venv(monkeypatch, tmp_path):
    python = script_entry.arm_reexec(monkeypatch, tmp_path)

    with pytest.raises(script_entry.Exec) as handed:
        script_entry.run_script(SCRIPT, ["--self"], monkeypatch)

    assert handed.value.argv == [str(python), str(SCRIPT), "--self"]


def test_the_script_adds_the_skill_dir_to_sys_path_when_it_is_missing(bus, monkeypatch):
    monkeypatch.setenv(script_entry.NO_REEXEC, "1")
    bus.state = None
    script_entry.without_skill_dir(monkeypatch, SCRIPT.parent.parent)

    script_entry.run_script(SCRIPT, ["--self"], monkeypatch)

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
