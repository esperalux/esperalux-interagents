# SPDX-FileCopyrightText: 2026 EsperaLux
# SPDX-License-Identifier: MIT
"""Server handshake validation, name resolution, renames, failure handling of the
store and of the log, and the process entry points."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import runpy
import socket
import sys
import uuid
from collections import deque
from pathlib import Path
from types import SimpleNamespace

import pytest
import websockets
from bin import presence, shared
from bin import server as server_mod
from bin.server import ClientState, Server

from tests.waiting import WAIT_S, WaitTimedOut, wait_until_async

SERVER_FILE = Path(server_mod.__file__)


async def recv(ws):
    try:
        return json.loads(await asyncio.wait_for(ws.recv(), WAIT_S))
    except asyncio.TimeoutError:
        raise WaitTimedOut("a frame from the server", WAIT_S) from None


async def recv_op(ws, op):
    """The next frame with this op; peer_joined/peer_left/renamed are skipped."""
    while True:
        frame = await recv(ws)
        if frame["op"] == op or frame["op"] == "error":
            return frame


async def flush(ws):
    """Return once the server has handled everything sent so far on `ws`."""
    await ws.send(json.dumps({"op": "ping"}))
    await recv_op(ws, "pong")


class Observer:
    def __init__(self):
        self.events = []

    def on_lifecycle(self, event):
        self.events.append((event.kind, event.name, event.reason))


class Bus:
    def __init__(self, srv, port, token):
        self.srv, self.port, self.token = srv, port, token
        self.sockets = []

    async def connect(self):
        ws = await websockets.connect(
            f"ws://127.0.0.1:{self.port}/", max_size=shared.WS_FRAME_CAP
        )
        self.sockets.append(ws)
        return ws

    async def agent(self, name="alpha", **fields):
        """An agent that completed its hello; the welcome is in `.welcome`."""
        ws = await self.connect()
        frame = {
            "op": "hello",
            "session_id": str(uuid.uuid4()),
            "nonce": uuid.uuid4().hex,
            "name": name,
            "label": "",
            "cwd": "/tmp",
            "pid": 4242,
            "role": "agent",
            "token": self.token,
            **fields,
        }
        await ws.send(json.dumps(frame))
        welcome = await recv(ws)
        return SimpleNamespace(
            ws=ws, sid=frame["session_id"], nonce=frame["nonce"], welcome=welcome
        )

    async def hello_raw(self, **fields):
        """Hello with fields replaced; returns (ws, first answer, session id)."""
        ws = await self.connect()
        frame = {
            "op": "hello",
            "session_id": str(uuid.uuid4()),
            "name": "alpha",
            "label": "",
            "cwd": "/tmp",
            "pid": 4242,
            "role": "agent",
            "token": self.token,
            **fields,
        }
        await ws.send(json.dumps(frame))
        return ws, await recv(ws), frame["session_id"]

    async def control_for(self, listener, **fields):
        ws = await self.connect()
        frame = {
            "op": "hello",
            "role": "control",
            "token": self.token,
            "for_session": listener.sid,
            "nonce": listener.nonce,
            "pid": 1,
            **fields,
        }
        await ws.send(json.dumps(frame))
        return SimpleNamespace(ws=ws, welcome=await recv(ws))


@pytest.fixture
async def launch(tmp_data_dir):
    started = []

    async def start(*, sock=None, port=None, **kwargs):
        shared.secure_dir(tmp_data_dir)
        token = shared.ensure_token(shared.token_path())
        if sock is None:
            probe = socket.socket()
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
            probe.close()
        srv = Server(host="127.0.0.1", port=port, sock=sock, **kwargs)
        task = asyncio.create_task(srv.serve())
        bus = Bus(srv, port, token)
        started.append((bus, task))
        await srv.wait_ready()
        return bus

    yield start
    for bus, task in started:
        for ws in bus.sockets:
            await ws.close()
        bus.srv.stop()
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), WAIT_S)


@pytest.fixture
async def bus(launch):
    return await launch(idle_shutdown_minutes=10)


# --- the first frame -----------------------------------------------------


async def test_a_first_frame_that_is_not_json_is_refused_and_the_socket_closed(bus):
    ws = await bus.connect()
    await ws.send("{ nope")
    assert await recv(ws) == {
        "op": "error",
        "code": shared.ErrorCode.UNKNOWN_OP,
        "message": "malformed JSON",
    }
    await asyncio.wait_for(ws.wait_closed(), WAIT_S)


async def test_a_first_frame_that_is_not_an_object_is_refused(bus):
    ws = await bus.connect()
    await ws.send("[1, 2]")
    assert await recv(ws) == {
        "op": "error",
        "code": shared.ErrorCode.INVALID_PAYLOAD,
        "message": "frame must be a JSON object",
    }


async def test_a_first_frame_other_than_hello_is_refused(bus):
    ws = await bus.connect()
    await ws.send(json.dumps({"op": "ping"}))
    assert await recv(ws) == {
        "op": "error",
        "code": shared.ErrorCode.UNKNOWN_OP,
        "message": "first frame must be hello",
    }
    await asyncio.wait_for(ws.wait_closed(), WAIT_S)


async def test_a_connection_that_never_says_hello_is_dropped(bus, monkeypatch):
    real_wait_for = asyncio.wait_for

    def hurried(awaitable, timeout=None):
        return real_wait_for(awaitable, 0.05 if timeout == 10.0 else timeout)

    monkeypatch.setattr(server_mod.asyncio, "wait_for", hurried)
    ws = await bus.connect()
    await asyncio.wait_for(ws.wait_closed(), WAIT_S)
    assert bus.srv._registry == {}


async def test_an_unexpected_failure_closes_the_connection_and_is_logged(
    bus, monkeypatch, caplog
):
    async def explode(ws, payload):
        raise RuntimeError("boom")

    monkeypatch.setattr(bus.srv, "_handle_hello", explode)
    ws = await bus.connect()
    with caplog.at_level(logging.ERROR, logger="interagents.server"):
        await ws.send(json.dumps({"op": "hello", "token": bus.token}))
        await asyncio.wait_for(ws.wait_closed(), WAIT_S)
    assert "handler error: boom" in [r.getMessage() for r in caplog.records]


# --- what a hello may say ------------------------------------------------


@pytest.mark.parametrize("role", ["admin", 7, ["agent"]])
async def test_an_unknown_role_is_refused(bus, role):
    _, answer, _ = await bus.hello_raw(role=role)
    assert answer == {
        "op": "error",
        "code": shared.ErrorCode.INVALID_PAYLOAD,
        "message": "bad role",
    }


@pytest.mark.parametrize(
    "field,message",
    [
        ("session_id", "session_id must be a string"),
        ("nonce", "nonce must be a string"),
    ],
)
async def test_identifiers_that_are_not_strings_are_refused(bus, field, message):
    _, answer, _ = await bus.hello_raw(**{field: 12345})
    assert answer == {
        "op": "error",
        "code": shared.ErrorCode.INVALID_PAYLOAD,
        "message": message,
    }


@pytest.mark.parametrize(
    "fields,attribute,expected",
    [
        pytest.param({"pid": "x"}, "pid", 0, id="pid_not_a_number"),
        pytest.param({"parent_pid": "x"}, "parent_pid", 0, id="parent_not_a_number"),
        pytest.param({"parent_pid": 77}, "parent_pid", 77, id="parent_kept"),
        pytest.param({"container_pid": "x"}, "container_pid", 0, id="container_junk"),
        pytest.param({"container_pid": None}, "container_pid", 0, id="container_null"),
        pytest.param({"container_pid": 88}, "container_pid", 88, id="container_kept"),
        pytest.param({"container_kind": 5}, "container_kind", "unknown", id="kind_int"),
        pytest.param(
            {"container_kind": ""}, "container_kind", "unknown", id="kind_empty"
        ),
        pytest.param(
            {"container_kind": "k" * 60}, "container_kind", "k" * 40, id="kind_long"
        ),
        pytest.param({"container_title": 5}, "container_title", "", id="title_int"),
        pytest.param(
            {"container_title": "\x1b[31mred\x1b[0m"},
            "container_title",
            "red",
            id="title_ansi",
        ),
        pytest.param(
            {"container_title": "t" * 200},
            "container_title",
            "t" * 120,
            id="title_long",
        ),
        pytest.param({"cwd": 5}, "cwd", "", id="cwd_int"),
        pytest.param({"cwd": "/a\x1b[2Jb"}, "cwd", "/ab", id="cwd_escape"),
        pytest.param(
            {"cwd": "/" + "d" * 300}, "cwd", ("/" + "d" * 300)[:256], id="cwd_long"
        ),
    ],
)
async def test_hello_fields_are_coerced_before_they_are_stored(
    bus, fields, attribute, expected
):
    _, answer, sid = await bus.hello_raw(**fields)
    assert answer["op"] == "welcome"
    assert getattr(bus.srv._registry[sid], attribute) == expected


# --- control connections -------------------------------------------------


async def test_a_control_for_a_listener_acts_under_the_listeners_name(bus):
    listener = await bus.agent("alpha")
    control = await bus.control_for(listener)
    assert control.welcome["op"] == "welcome"
    assert control.welcome["assigned_name"] == "alpha"
    assert control.welcome["for_session"] == listener.sid
    await control.ws.send(json.dumps({"op": "ping"}))
    assert (await recv(control.ws))["op"] == "pong", (
        "a control has no session of its own to heartbeat, but still answers"
    )


async def test_a_control_must_name_its_listener_by_a_string(bus):
    listener = await bus.agent("alpha")
    control = await bus.control_for(listener, for_session=["x"])
    assert control.welcome == {
        "op": "error",
        "code": shared.ErrorCode.INVALID_PAYLOAD,
        "message": "for_session must be a string",
    }


@pytest.mark.parametrize("nonce", ["", "someone-elses"])
async def test_a_control_with_a_stale_nonce_is_refused(bus, nonce):
    listener = await bus.agent("alpha")
    control = await bus.control_for(listener, nonce=nonce)
    assert control.welcome == {
        "op": "error",
        "code": shared.ErrorCode.UNAUTHORIZED,
        "message": "stale listener state; reconnect",
    }


async def test_a_control_for_a_listener_that_is_not_connected_is_refused(bus):
    ghost = SimpleNamespace(sid="no-such-session", nonce="n")
    control = await bus.control_for(ghost)
    assert control.welcome["code"] == shared.ErrorCode.UNKNOWN_PEER
    assert control.welcome["message"] == "no listener for 'no-such-session'"


# --- reconnecting over an old connection ---------------------------------


async def test_a_reconnect_succeeds_even_when_the_old_socket_will_not_close(bus):
    first = await bus.agent("alpha")
    old_server_side = bus.srv._registry[first.sid].ws

    async def stuck(code=1000, reason=""):
        raise RuntimeError("socket wedged")

    old_server_side.close = stuck
    _, answer, _ = await bus.hello_raw(
        session_id=first.sid, nonce=first.nonce, name="alpha"
    )
    assert answer["op"] == "welcome"
    assert bus.srv._registry[first.sid].ws is not old_server_side, (
        "the new connection must take the place of the old one"
    )


# --- after the hello -----------------------------------------------------


async def test_a_malformed_frame_after_hello_is_reported_and_the_session_goes_on(bus):
    agent = await bus.agent("alpha")
    await agent.ws.send("{ nope")
    assert await recv(agent.ws) == {
        "op": "error",
        "code": shared.ErrorCode.UNKNOWN_OP,
        "message": "malformed JSON",
    }
    await flush(agent.ws)


async def test_a_second_hello_is_refused_without_ending_the_session(bus):
    agent = await bus.agent("alpha")
    await agent.ws.send(json.dumps({"op": "hello", "token": bus.token}))
    assert await recv(agent.ws) == {
        "op": "error",
        "code": shared.ErrorCode.UNKNOWN_OP,
        "message": "duplicate hello",
    }
    await flush(agent.ws)


# --- sending -------------------------------------------------------------


@pytest.fixture
async def trio(bus):
    """Three agents with known session ids; `alpha-one` is the sender."""
    sender = await bus.agent(
        "alpha-one", session_id="aaaa1111-0000-0000-0000-000000000000"
    )
    first = await bus.agent("beta", session_id="dead0001-0000-0000-0000-000000000000")
    second = await bus.agent("gamma", session_id="dead0002-0000-0000-0000-000000000000")
    return SimpleNamespace(sender=sender, beta=first, gamma=second)


async def error_for_send(agent, **fields):
    await agent.ws.send(json.dumps({"op": "send", "text": "hi", **fields}))
    return await recv_op(agent.ws, "never")


@pytest.mark.parametrize(
    "target",
    [
        pytest.param("aaaa1111-0000-0000-0000-000000000000", id="own_session_id"),
        pytest.param("alpha-one", id="own_name"),
        pytest.param("alpha-o", id="prefix_of_own_name"),
        pytest.param("aaaa", id="prefix_of_own_session_id"),
    ],
)
async def test_an_agent_cannot_send_to_itself_by_any_address(trio, target):
    answer = await error_for_send(trio.sender, to=target)
    assert answer == {
        "op": "error",
        "code": shared.ErrorCode.UNKNOWN_PEER,
        "message": "cannot send to self",
    }


async def test_an_ambiguous_session_id_prefix_names_the_candidates(trio):
    answer = await error_for_send(trio.sender, to="dead")
    assert answer == {
        "op": "error",
        "code": shared.ErrorCode.AMBIGUOUS,
        "message": "ambiguous session_id prefix 'dead'",
        "matches": ["dead0001", "dead0002"],
    }


@pytest.mark.parametrize("target", ["", "dea", "nobody"])
async def test_a_target_that_matches_nothing_is_unknown(trio, target):
    answer = await error_for_send(trio.sender, to=target)
    assert answer == {
        "op": "error",
        "code": shared.ErrorCode.UNKNOWN_PEER,
        "message": f"no agent matches {target!r}",
    }


async def test_a_session_id_prefix_reaches_the_one_agent_it_names(trio):
    await trio.sender.ws.send(
        json.dumps({"op": "send", "to": "dead0002", "text": "hi"})
    )
    delivered = await recv_op(trio.gamma.ws, "msg")
    assert (delivered["text"], delivered["from_name"]) == ("hi", "alpha-one")


@pytest.mark.parametrize(
    "fields,message",
    [
        ({"to": 5}, "to must be a string"),
        (
            {"to": "beta", "in_reply_to_message_id": 5},
            "in_reply_to_message_id must be a string",
        ),
    ],
)
async def test_send_arguments_must_be_strings(trio, fields, message):
    answer = await error_for_send(trio.sender, **fields)
    assert answer == {
        "op": "error",
        "code": shared.ErrorCode.INVALID_PAYLOAD,
        "message": message,
    }


# --- broadcasting --------------------------------------------------------


async def test_a_broadcast_reply_reference_must_be_a_string(trio):
    await trio.sender.ws.send(
        json.dumps({"op": "broadcast", "text": "hi", "in_reply_to_message_id": 5})
    )
    assert await recv_op(trio.sender.ws, "never") == {
        "op": "error",
        "code": shared.ErrorCode.INVALID_PAYLOAD,
        "message": "in_reply_to_message_id must be a string",
    }


async def test_a_broadcast_carries_the_message_it_answers(trio):
    await trio.sender.ws.send(
        json.dumps(
            {"op": "broadcast", "text": "hi", "in_reply_to_message_id": "abc123"}
        )
    )
    delivered = await recv_op(trio.beta.ws, "msg")
    assert delivered["in_reply_to_message_id"] == "abc123"


async def test_old_broadcasts_stop_counting_against_the_rate_limit(bus, trio):
    now = server_mod.time.monotonic()
    sender_sid = trio.sender.sid
    bus.srv._broadcast_windows[sender_sid] = deque(
        [now - 120] * shared.BROADCAST_RATE_LIMIT_PER_MIN
    )
    await trio.sender.ws.send(json.dumps({"op": "broadcast", "text": "hi"}))
    assert (await recv_op(trio.beta.ws, "msg"))["text"] == "hi"
    assert len(bus.srv._broadcast_windows[sender_sid]) == 1


# --- renaming ------------------------------------------------------------


async def test_a_rename_to_a_name_in_use_is_refused(trio):
    await trio.sender.ws.send(json.dumps({"op": "rename", "name": "beta"}))
    assert await recv_op(trio.sender.ws, "renamed") == {
        "op": "error",
        "code": shared.ErrorCode.NAME_TAKEN,
        "message": "name 'beta' is taken",
    }


async def test_a_listener_can_give_up_its_name(bus, trio):
    await trio.sender.ws.send(json.dumps({"op": "rename", "name": ""}))
    assert await recv_op(trio.sender.ws, "renamed") == {"op": "renamed", "name": ""}
    assert bus.srv._registry[trio.sender.sid].name == ""


async def test_renaming_to_ones_own_name_announces_nothing_new(launch):
    observer = Observer()
    bus = await launch(idle_shutdown_minutes=10, observers=(observer,))
    agent = await bus.agent("alpha")
    await agent.ws.send(json.dumps({"op": "rename", "name": "alpha"}))
    assert await recv_op(agent.ws, "renamed") == {"op": "renamed", "name": "alpha"}
    assert observer.events == [("connected", "alpha", "")]


async def test_a_real_rename_is_a_departure_and_an_arrival(launch):
    observer = Observer()
    bus = await launch(idle_shutdown_minutes=10, observers=(observer,))
    agent = await bus.agent("alpha")
    await agent.ws.send(json.dumps({"op": "rename", "name": "omega"}))
    await recv_op(agent.ws, "renamed")
    assert observer.events == [
        ("connected", "alpha", ""),
        ("left", "alpha", presence.RENAMED),
        ("connected", "omega", ""),
    ]


async def test_a_control_whose_listener_left_cannot_rename_it(bus):
    listener = await bus.agent("alpha")
    control = await bus.control_for(listener)
    await listener.ws.close()
    await wait_until_async(
        lambda: listener.sid not in bus.srv._registry, "the listener never left"
    )
    await control.ws.send(json.dumps({"op": "rename", "name": "omega"}))
    assert await recv_op(control.ws, "renamed") == {
        "op": "error",
        "code": shared.ErrorCode.UNKNOWN_PEER,
        "message": "no listener to rename",
    }


# --- the server's own bookkeeping ----------------------------------------


def lone_state(ws, role=shared.Role.AGENT):
    return ClientState(
        session_id="s1", role=role, name="n", label="", cwd="", pid=1, nonce="", ws=ws
    )


class ClosedSocket:
    async def send(self, text):
        raise websockets.ConnectionClosed(None, None)


async def test_a_push_to_a_closed_socket_reports_that_it_did_not_arrive(bus):
    assert await bus.srv._safe_send(lone_state(ClosedSocket()), {"op": "msg"}) is False


async def test_an_error_to_a_closed_socket_is_dropped_quietly(bus):
    await bus.srv._send_error(ClosedSocket(), shared.ErrorCode.UNKNOWN_OP, "late")


def test_a_control_without_a_listener_is_not_alive(bus):
    control = lone_state(None, role=shared.Role.CONTROL)
    assert bus.srv._listener_alive_locked(control) is False


@pytest.mark.parametrize(
    "raw,expected",
    [(None, 3.0), ("", 3.0), ("abc", 3.0), ("2.5", 2.5), ("-4", 0.0)],
)
def test_numeric_settings_fall_back_to_the_default_when_unusable(
    monkeypatch, raw, expected
):
    if raw is None:
        monkeypatch.delenv("SOME_SETTING", raising=False)
    else:
        monkeypatch.setenv("SOME_SETTING", raw)
    assert Server._env_float("SOME_SETTING", default=3.0) == expected


async def test_without_a_store_session_bookkeeping_is_skipped(bus):
    bus.srv._store = None
    control = lone_state(None, role=shared.Role.CONTROL)
    bus.srv._touch_session(control)
    bus.srv._mark_session_disconnected(control)
    bus.srv._persist_session(control)


# --- failures of the store are logged, not fatal -------------------------


def refuse(*args, **kwargs):
    raise RuntimeError("disk gone")


async def test_a_session_that_cannot_be_stored_still_gets_its_welcome(
    bus, monkeypatch, caplog
):
    monkeypatch.setattr(bus.srv._store, "upsert_session", refuse)
    with caplog.at_level(logging.WARNING, logger="interagents.server"):
        agent = await bus.agent("alpha")
    assert agent.welcome["op"] == "welcome"
    assert "sqlite session persistence failed: disk gone" in caplog.text


async def test_a_heartbeat_that_cannot_be_stored_still_gets_its_pong(
    bus, monkeypatch, caplog
):
    agent = await bus.agent("alpha")
    monkeypatch.setattr(bus.srv._store, "touch_session", refuse)
    with caplog.at_level(logging.WARNING, logger="interagents.server"):
        await flush(agent.ws)
    assert "sqlite session heartbeat failed: disk gone" in caplog.text


async def test_a_disconnect_that_cannot_be_stored_still_removes_the_agent(
    bus, monkeypatch, caplog
):
    agent = await bus.agent("alpha")
    monkeypatch.setattr(bus.srv._store, "mark_session_disconnected", refuse)
    with caplog.at_level(logging.WARNING, logger="interagents.server"):
        await agent.ws.close()
        await wait_until_async(
            lambda: agent.sid not in bus.srv._registry, "the agent never left"
        )
    assert "sqlite session disconnect persistence failed: disk gone" in caplog.text


async def test_a_delivery_that_cannot_be_marked_is_still_delivered(
    bus, monkeypatch, caplog
):
    sender = await bus.agent("alpha")
    receiver = await bus.agent("beta")
    monkeypatch.setattr(bus.srv._store, "mark_read", refuse)
    monkeypatch.setattr(bus.srv._store, "mark_delivered", refuse)
    with caplog.at_level(logging.WARNING, logger="interagents.server"):
        await sender.ws.send(json.dumps({"op": "send", "to": "beta", "text": "hi"}))
        assert (await recv_op(receiver.ws, "msg"))["text"] == "hi"
        await flush(sender.ws)
    assert "sqlite delivery marking failed: disk gone" in caplog.text


async def test_an_offline_lookup_that_fails_leaves_the_name_unknown(
    bus, monkeypatch, caplog
):
    sender = await bus.agent("alpha")
    monkeypatch.setattr(bus.srv._store, "latest_session_for_name", refuse)
    with caplog.at_level(logging.WARNING, logger="interagents.server"):
        await sender.ws.send(json.dumps({"op": "send", "to": "ghost", "text": "hi"}))
        answer = await recv_op(sender.ws, "queued")
    assert answer == {
        "op": "error",
        "code": shared.ErrorCode.UNKNOWN_PEER,
        "message": "no agent matches 'ghost'",
    }
    assert "sqlite offline lookup failed: disk gone" in caplog.text


async def test_a_broadcast_catch_up_that_fails_does_not_block_the_hello(
    launch, monkeypatch, caplog
):
    monkeypatch.setenv("INTERAGENTS_BROADCAST_CATCHUP_SECONDS", "60")
    bus = await launch(idle_shutdown_minutes=10)
    monkeypatch.setattr(bus.srv._store, "catch_up_broadcasts", refuse)
    with caplog.at_level(logging.WARNING, logger="interagents.server"):
        agent = await bus.agent("alpha")
    assert agent.welcome["op"] == "welcome"
    assert "sqlite broadcast catch-up failed: disk gone" in caplog.text


# --- the message log -----------------------------------------------------


async def test_a_log_that_cannot_be_tightened_does_not_stop_delivery(bus, monkeypatch):
    sender = await bus.agent("alpha")
    receiver = await bus.agent("beta")
    real_chmod = os.chmod

    def chmod(path, mode):
        if str(path).endswith("messages.log"):
            raise PermissionError("not yours")
        real_chmod(path, mode)

    monkeypatch.setattr(server_mod.os, "chmod", chmod)
    await sender.ws.send(json.dumps({"op": "send", "to": "beta", "text": "hi"}))
    assert (await recv_op(receiver.ws, "msg"))["text"] == "hi"
    assert "hi" in shared.messages_log_path().read_text()


async def test_a_log_that_cannot_be_written_does_not_stop_delivery(bus, monkeypatch):
    sender = await bus.agent("alpha")
    receiver = await bus.agent("beta")

    def unwritable(*args, **kwargs):
        raise PermissionError("read-only disk")

    monkeypatch.setattr(server_mod, "open", unwritable, raising=False)
    await sender.ws.send(json.dumps({"op": "send", "to": "beta", "text": "hi"}))
    assert (await recv_op(receiver.ws, "msg"))["text"] == "hi"


# --- starting and stopping -----------------------------------------------


def bound_socket():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    return sock


async def test_a_server_adopts_the_socket_it_was_handed(launch):
    sock = bound_socket()
    port = sock.getsockname()[1]
    bus = await launch(sock=sock, port=port, idle_shutdown_minutes=10)
    agent = await bus.agent("alpha")
    assert agent.welcome["op"] == "welcome"
    assert shared.pidfile_path(port).read_text().strip() == str(os.getpid())


async def test_a_server_that_cannot_publish_its_identity_cleans_up_and_fails(
    tmp_data_dir, monkeypatch
):
    shared.secure_dir(tmp_data_dir)
    sock = bound_socket()
    port = sock.getsockname()[1]
    srv = Server(port=port, sock=sock)

    def refuse_identity(pid, host, port):
        shared.pidfile_path(port).write_text(str(os.getpid()))
        raise OSError("disk full")

    monkeypatch.setattr(shared, "write_server_identity", refuse_identity)
    with pytest.raises(OSError, match="disk full"):
        await srv.serve()
    assert sock.fileno() == -1, "the socket it was given must be released"
    assert not shared.pidfile_path(port).exists(), "half-written identity is removed"


def test_a_host_that_resolves_to_nothing_cannot_be_bound(monkeypatch):
    monkeypatch.setattr(server_mod.socket, "getaddrinfo", lambda *a, **kw: [])
    with pytest.raises(OSError, match="could not resolve bind address 'nowhere':9"):
        Server(host="nowhere", port=9)._bind_socket()


async def test_an_idle_server_with_nobody_connected_shuts_itself_down(
    launch, tmp_data_dir
):
    bus = await launch(idle_shutdown_minutes=0.0005)
    await wait_until_async(
        lambda: bus.srv._stop.is_set(), "the idle server never stopped"
    )
    await wait_until_async(
        lambda: not shared.pidfile_path(bus.port).exists(),
        "the stopped server kept its identity",
    )


async def test_idle_shutdown_disabled_returns_without_waiting(bus):
    quiet = Server(idle_shutdown_minutes=0)
    await quiet._idle_shutdown_loop()
    assert not quiet._stop.is_set()


def own_identity(srv):
    return shared.pidfile_path(srv.port, srv.host), shared.pidfile_meta_path(
        srv.port, srv.host
    )


def test_a_server_removes_its_own_identity_files(tmp_data_dir):
    shared.secure_dir(tmp_data_dir)
    srv = Server(port=5252)
    shared.write_server_identity(os.getpid(), srv.host, srv.port)
    srv._unlink_own_identity()
    assert [p.exists() for p in own_identity(srv)] == [False, False]


def test_a_server_leaves_the_identity_of_its_successor_alone(tmp_data_dir):
    shared.secure_dir(tmp_data_dir)
    srv = Server(port=5252)
    shared.write_server_identity(os.getpid() + 1, srv.host, srv.port)
    srv._unlink_own_identity()
    assert [p.exists() for p in own_identity(srv)] == [True, True]


def test_identity_files_that_are_unreadable_or_odd_are_left_in_place(tmp_data_dir):
    shared.secure_dir(tmp_data_dir)
    srv = Server(port=5252)
    pid_path, meta_path = own_identity(srv)
    pid_path.write_text("not a pid")
    meta_path.write_text("[1, 2]")
    srv._unlink_own_identity()
    assert [pid_path.exists(), meta_path.exists()] == [True, True]


def test_identity_files_that_cannot_be_removed_do_not_break_shutdown(
    tmp_data_dir, monkeypatch
):
    shared.secure_dir(tmp_data_dir)
    srv = Server(port=5252)
    shared.write_server_identity(os.getpid(), srv.host, srv.port)

    def stuck(self, missing_ok=False):
        raise PermissionError("immutable")

    monkeypatch.setattr(Path, "unlink", stuck)
    srv._unlink_own_identity()


# --- running the script --------------------------------------------------


@pytest.fixture
def replaced(monkeypatch, tmp_path):
    venv_python = tmp_path / ".esperalux" / "interagents" / "venv" / "bin" / "python"
    venv_python.parent.mkdir(parents=True)
    venv_python.write_text("")
    calls = []
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("INTERAGENTS_DATA_DIR", raising=False)
    monkeypatch.delenv("INTERAGENTS_NO_REEXEC")
    monkeypatch.setattr(os, "execv", lambda path, argv: calls.append((path, argv)))
    monkeypatch.setattr(sys, "argv", ["server.py", "--port", "1"])
    return SimpleNamespace(calls=calls, python=venv_python)


def test_the_script_hands_over_to_the_runtime_venv_when_there_is_one(replaced):
    runpy.run_path(str(SERVER_FILE), run_name="imported")
    assert replaced.calls == [
        (
            str(replaced.python),
            [str(replaced.python), str(SERVER_FILE), "--port", "1"],
        )
    ]


def test_the_script_stays_put_inside_the_runtime_venv(replaced, monkeypatch):
    monkeypatch.setattr(sys, "prefix", str(replaced.python.parent.parent))
    runpy.run_path(str(SERVER_FILE), run_name="imported")
    assert replaced.calls == []


def test_the_script_looks_for_the_runtime_venv_in_the_data_dir(
    replaced, monkeypatch, tmp_path
):
    data_dir = tmp_path / "custom-data"
    custom_python = data_dir / "venv" / "bin" / "python"
    custom_python.parent.mkdir(parents=True)
    custom_python.write_text("")
    monkeypatch.setenv("INTERAGENTS_DATA_DIR", str(data_dir))
    runpy.run_path(str(SERVER_FILE), run_name="imported")
    assert replaced.calls == [
        (
            str(custom_python),
            [str(custom_python), str(SERVER_FILE), "--port", "1"],
        )
    ]


def test_the_script_ignores_the_default_venv_when_the_data_dir_has_none(
    replaced, monkeypatch, tmp_path
):
    monkeypatch.setenv("INTERAGENTS_DATA_DIR", str(tmp_path / "empty-data"))
    runpy.run_path(str(SERVER_FILE), run_name="imported")
    assert replaced.calls == []


# --- the command line ----------------------------------------------------


@pytest.fixture
def entry(monkeypatch):
    seen = SimpleNamespace(servers=[], loops=[], levels=[])

    class FakeServer:
        def __init__(self, **kwargs):
            seen.servers.append(kwargs)

        def stop(self):
            pass

        async def serve(self):
            return None

    def add_signal_handler(loop, sig, callback):
        seen.loops.append((loop, sig, callback))

    monkeypatch.setattr(server_mod, "Server", FakeServer)
    monkeypatch.setattr(
        asyncio.unix_events._UnixSelectorEventLoop,
        "add_signal_handler",
        add_signal_handler,
    )
    monkeypatch.setattr(
        logging, "basicConfig", lambda **kwargs: seen.levels.append(kwargs["level"])
    )
    for name in ("websockets.server", "websockets"):
        monkeypatch.setattr(
            logging.getLogger(name), "level", logging.getLogger(name).level
        )

    def run(*argv):
        monkeypatch.setattr(sys, "argv", ["server.py", *argv])
        return server_mod.main()

    seen.run = run
    return seen


def test_main_serves_on_the_requested_endpoint_and_exits_cleanly(entry):
    code = entry.run(
        "--host",
        "127.0.0.2",
        "--port",
        "5353",
        "--idle-shutdown-minutes",
        "3",
        "--log-level",
        "DEBUG",
    )
    assert code == 0
    assert entry.servers == [
        {"host": "127.0.0.2", "port": 5353, "idle_shutdown_minutes": 3.0, "sock": None}
    ]
    assert entry.levels == ["DEBUG"]
    assert entry.loops[0][0].is_closed()
    assert logging.getLogger("websockets").level == logging.WARNING


def test_main_asks_the_server_to_stop_on_sigterm_and_sigint(entry):
    import signal

    entry.run()
    assert [sig for _, sig, _ in entry.loops] == [signal.SIGTERM, signal.SIGINT]
    assert all(callback.__name__ == "stop" for _, _, callback in entry.loops)


def test_main_adopts_an_inherited_socket(entry):
    sock = bound_socket()
    fd = sock.detach()
    entry.run("--fd", str(fd))
    adopted = entry.servers[0]["sock"]
    try:
        assert adopted.fileno() == fd
        assert adopted.getblocking() is False
    finally:
        adopted.close()


def test_main_tolerates_a_platform_without_signal_handlers(entry, monkeypatch):
    def unsupported(loop, sig, callback):
        raise NotImplementedError

    monkeypatch.setattr(
        asyncio.unix_events._UnixSelectorEventLoop, "add_signal_handler", unsupported
    )
    assert entry.run() == 0
