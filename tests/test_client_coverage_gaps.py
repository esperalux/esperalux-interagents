# SPDX-FileCopyrightText: 2026 EsperaLux
# SPDX-License-Identifier: MIT
"""The listener against a scripted bus: hello refusals, the message loop,
its heartbeat, the run loop's failure handling and its command line."""

from __future__ import annotations

import asyncio
import errno
import json
import logging
import os
import runpy
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import websockets
from bin import client as client_mod
from bin import identity, shared

from tests.waiting import wait_until_async

CLIENT_FILE = Path(client_mod.__file__)
PPID = os.getpid()


@pytest.fixture(autouse=True)
def reachable_bus(monkeypatch):
    """The scripted bus stands in for a verified server that is already up."""
    monkeypatch.setattr(shared, "verify_server_identity", lambda host, port: True)
    monkeypatch.setattr(client_mod.spawn, "ensure_server_running", lambda *a: True)


@pytest.fixture
def printed(monkeypatch):
    lines: list[str] = []
    monkeypatch.setattr(client_mod, "_print_line", lines.append)
    return lines


class ScriptedBus:
    """A websocket server that reads the hello and then plays `script`."""

    def __init__(self, script):
        self.script = script
        self.hellos: list[dict] = []
        self.inbound: list[dict] = []
        self.closed = asyncio.Event()
        self._server = None

    async def _handler(self, ws):
        self.hellos.append(json.loads(await ws.recv()))
        try:
            await self.script(self, ws)
            async for raw in ws:
                self.inbound.append(json.loads(raw))
        finally:
            self.closed.set()

    async def start(self):
        self._server = await websockets.serve(self._handler, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def stop(self):
        self._server.close()
        await self._server.wait_closed()


@pytest.fixture
async def bus_for(tmp_data_dir):
    started: list[ScriptedBus] = []

    async def start(script):
        bus = await ScriptedBus(script).start()
        started.append(bus)
        return bus

    yield start
    for bus in started:
        await bus.stop()


def reply_with(*frames, hold_open=False):
    """Send `frames`, then hang up unless the listener is meant to leave first."""

    async def script(bus, ws):
        for frame in frames:
            await ws.send(frame if isinstance(frame, str) else json.dumps(frame))
        if not hold_open:
            await ws.close()

    return script


def listener(bus, **kwargs):
    options = {
        "port": bus.port,
        "name": "alpha",
        "ppid": PPID,
        "ping_interval_s": 3600,
        "idle_shutdown_minutes": 1,
    }
    return client_mod.Client(**{**options, **kwargs})


# --- hello answers other than a welcome ----------------------------------


async def test_a_taken_name_is_replaced_by_the_buss_first_suggestion(bus_for, printed):
    bus = await bus_for(
        reply_with(
            {
                "op": "error",
                "code": shared.ErrorCode.NAME_TAKEN,
                "candidates": ["alpha-2", "alpha-3"],
            }
        )
    )
    client = listener(bus)
    await client._connect_and_serve()
    assert (client.name, client._collision_retries) == ("alpha-2", 1)
    assert printed == ["[interagents] name 'alpha' taken; using 'alpha-2'"]
    assert not client._stop.is_set(), "a renamed listener must reconnect, not stop"


async def test_a_taken_name_with_no_retries_left_stops_the_listener(bus_for, printed):
    bus = await bus_for(
        reply_with(
            {
                "op": "error",
                "code": shared.ErrorCode.NAME_TAKEN,
                "candidates": ["alpha-2"],
            }
        )
    )
    client = listener(bus, max_collision_retries=0)
    await client._connect_and_serve()
    assert client.name == "alpha", "the name must not change once retries are spent"
    assert printed == [
        "[interagents] name 'alpha' taken after 0 retries; "
        "run /interagents connect <other-name>"
    ]
    assert client._stop.is_set()


async def test_a_taken_name_without_suggestions_stops_the_listener(bus_for, printed):
    bus = await bus_for(
        reply_with(
            {"op": "error", "code": shared.ErrorCode.NAME_TAKEN, "candidates": []}
        )
    )
    client = listener(bus)
    await client._connect_and_serve()
    assert client.name == "alpha"
    assert printed == [
        "[interagents] name 'alpha' taken after 0 retries; "
        "run /interagents connect <other-name>"
    ]
    assert client._stop.is_set()


async def test_any_other_hello_error_is_reported_and_stops_the_listener(
    bus_for, printed
):
    bus = await bus_for(
        reply_with(
            {
                "op": "error",
                "code": shared.ErrorCode.UNAUTHORIZED,
                "message": "bad token",
            }
        )
    )
    client = listener(bus)
    await client._connect_and_serve()
    assert printed == ["[interagents] hello rejected: unauthorized bad token"]
    assert client._stop.is_set()


async def test_an_answer_that_is_not_a_welcome_is_reported_without_stopping(
    bus_for, printed
):
    bus = await bus_for(reply_with({"op": "surprise"}))
    client = listener(bus)
    await client._connect_and_serve()
    assert printed == ["[interagents] unexpected hello response: {'op': 'surprise'}"]
    assert not client._stop.is_set()
    assert not client.ever_connected


# --- the hello and the welcome -------------------------------------------


async def test_hello_identifies_this_listener_to_the_bus(bus_for, printed):
    bus = await bus_for(reply_with({"op": "surprise"}))
    client = listener(bus, label="build agent")
    await client._connect_and_serve()
    hello = bus.hellos[0]
    assert {k: hello[k] for k in ("op", "name", "label", "role", "pid", "cwd")} == {
        "op": "hello",
        "name": "alpha",
        "label": "build agent",
        "role": shared.Role.AGENT.value,
        "pid": os.getpid(),
        "cwd": os.getcwd(),
    }
    assert (hello["session_id"], hello["nonce"]) == (client.session_id, client.nonce)
    assert hello["capabilities"] == list(shared.LISTENER_CAPABILITIES)
    assert hello["token"], "the verified bus must receive the token"


@pytest.mark.parametrize("lapsed", [0, -2, "3", None])
async def test_no_expiry_notice_unless_a_positive_count_lapsed(
    bus_for, printed, lapsed
):
    bus = await bus_for(reply_with({"op": "welcome", "expired": lapsed}))
    await listener(bus)._connect_and_serve()
    assert printed == []


async def test_messages_that_lapsed_while_away_are_announced(bus_for, printed):
    bus = await bus_for(reply_with({"op": "welcome", "expired": 3}))
    await listener(bus)._connect_and_serve()
    assert printed == [shared.expired_notice(3, "alpha")]


# --- the message loop ----------------------------------------------------


async def test_messages_are_shown_acknowledged_and_unknown_traffic_ignored(
    bus_for, printed, monkeypatch
):
    clock = SimpleNamespace(now=100.0)

    def monotonic():
        clock.now += 1
        return clock.now

    monkeypatch.setattr(client_mod, "time", SimpleNamespace(monotonic=monotonic))
    bus = await bus_for(
        reply_with(
            {"op": "welcome", "capabilities": [shared.CAP_ACK]},
            "this is not json",
            {"op": "msg", "msg_id": "m1", "text": "hello", "from_name": "milk"},
            {"op": "peer_joined", "name": "vegeta"},
            {"op": "mystery"},
            {"op": "pong"},
            {"op": "disconnected", "by": "vegeta"},
            hold_open=True,
        )
    )
    client = listener(bus)
    await client._connect_and_serve()
    await wait_until_async(bus.closed.is_set, "the bus never saw the listener leave")

    assert printed == [
        '[interagents msg=m1 from="milk"] hello',
        "[interagents] disconnected by 'vegeta'; not reconnecting",
    ], "peer_joined and unknown ops are silent unless verbose"
    assert bus.inbound == [{"op": "ack", "msg_id": "m1"}]
    assert client._last_pong_at == 102.0, "a pong must refresh the heartbeat"
    assert client._stop.is_set(), "being disconnected must end the listener"
    assert identity.read(PPID) is None, "a disconnected listener forgets who it was"


async def test_without_the_ack_capability_nothing_is_acknowledged(bus_for, printed):
    bus = await bus_for(
        reply_with(
            {"op": "welcome", "capabilities": []},
            {"op": "msg", "msg_id": "m1", "text": "hello", "from_name": "milk"},
            {"op": "disconnected", "by": "x"},
            hold_open=True,
        )
    )
    await listener(bus)._connect_and_serve()
    await wait_until_async(bus.closed.is_set, "the bus never saw the listener leave")
    assert bus.inbound == []


async def test_a_verbose_listener_narrates_peer_traffic_and_unknown_ops(
    bus_for, printed
):
    bus = await bus_for(
        reply_with(
            {"op": "welcome"},
            {"op": "peer_left", "name": "vegeta"},
            {"op": "mystery"},
            {"op": "disconnected", "by": "x"},
        )
    )
    await listener(bus, verbose=True)._connect_and_serve()
    assert printed == [
        "[interagents] peer_left: {'op': 'peer_left', 'name': 'vegeta'}",
        "[interagents] mystery: {'op': 'mystery'}",
        "[interagents] disconnected by 'x'; not reconnecting",
    ]


async def test_the_disconnecting_session_name_is_cut_to_forty_characters(
    bus_for, printed
):
    bus = await bus_for(
        reply_with({"op": "welcome"}, {"op": "disconnected", "by": "n" * 60})
    )
    await listener(bus)._connect_and_serve()
    assert printed == [f"[interagents] disconnected by {'n' * 40!r}; not reconnecting"]


async def test_a_reconnect_is_announced_and_resets_the_attempt_counter(
    bus_for, printed
):
    bus = await bus_for(
        reply_with({"op": "welcome"}, {"op": "disconnected", "by": "x"})
    )
    client = listener(bus)
    client._ever_connected = True
    client._attempt = 2
    client._trouble = "old trouble"
    await client._connect_and_serve()
    assert printed[0] == "[interagents] reconnected"
    assert (client._attempt, client._trouble, client.ever_connected) == (0, "", True)


# --- the listener's own files --------------------------------------------


def test_the_session_state_is_written_privately_and_atomically(tmp_data_dir):
    client_mod._write_session_state(PPID, {"name": "alpha"})
    path = shared.client_session_path(PPID)
    assert json.loads(path.read_text()) == {"name": "alpha"}
    assert path.stat().st_mode & 0o777 == 0o600
    assert [p.name for p in path.parent.iterdir()] == [path.name], "no temp file stays"


@pytest.fixture
def clients_listing(tmp_data_dir):
    def listing():
        return sorted(p.name for p in shared.clients_dir().iterdir())

    return listing


def test_a_failed_flush_leaves_neither_state_nor_temp_file(
    monkeypatch, clients_listing
):
    def fsync(fd):
        raise OSError(errno.EIO, "disk on fire")

    monkeypatch.setattr(client_mod.os, "fsync", fsync)
    with pytest.raises(OSError, match="disk on fire"):
        client_mod._write_session_state(PPID, {"name": "alpha"})
    assert clients_listing() == []


def test_a_failed_replace_leaves_neither_state_nor_temp_file(
    monkeypatch, clients_listing
):
    def replace(src, dst):
        raise OSError(errno.EACCES, "replace refused")

    monkeypatch.setattr(client_mod.os, "replace", replace)
    with pytest.raises(OSError, match="replace refused"):
        client_mod._write_session_state(PPID, {"name": "alpha"})
    assert clients_listing() == []


def test_a_failing_cleanup_does_not_hide_the_original_error(
    monkeypatch, clients_listing
):
    def replace(src, dst):
        os.unlink(src)  # the temp file is already gone when cleanup looks for it
        raise OSError(errno.EACCES, "replace refused")

    monkeypatch.setattr(client_mod.os, "replace", replace)
    with pytest.raises(OSError, match="replace refused"):
        client_mod._write_session_state(PPID, {"name": "alpha"})
    assert clients_listing() == []


def test_the_drain_cursor_starts_at_the_end_of_the_message_log(tmp_data_dir):
    shared.secure_dir(shared.data_dir())
    shared.messages_log_path().write_text("0123456789")
    client_mod._init_drain_cursor("session-1")
    assert client_mod._cursor_path("session-1").read_text() == "10\n"


def test_the_drain_cursor_starts_at_zero_without_a_log(tmp_data_dir):
    client_mod._init_drain_cursor("session-1")
    assert client_mod._cursor_path("session-1").read_text() == "0\n"


def test_an_unwritable_drain_cursor_is_not_fatal(tmp_data_dir):
    shared.secure_dir(shared.clients_dir())
    cursor = client_mod._cursor_path("session-1")
    cursor.with_name(cursor.name + ".tmp").mkdir()
    client_mod._init_drain_cursor("session-1")
    assert not cursor.exists()


def test_a_listener_that_cannot_record_its_identity_says_so(
    printed, monkeypatch, tmp_data_dir
):
    def refuse(key, who):
        raise PermissionError("no")

    monkeypatch.setattr(client_mod.identity, "write", refuse)
    client_mod._remember_identity(PPID, identity.Identity("alpha", "s1", "", 1))
    assert printed == [
        "[interagents] hooks will not deliver after this monitor ends: PermissionError"
    ]


# --- the heartbeat -------------------------------------------------------


class FakeSocket:
    def __init__(self, on_send=None):
        self.sent: list[dict] = []
        self.closes = 0
        self.on_send = on_send

    async def send(self, text):
        self.sent.append(json.loads(text))
        if self.on_send:
            self.on_send()

    async def close(self):
        self.closes += 1


def quiet_client(**kwargs):
    return client_mod.Client(ppid=PPID, ping_interval_s=0, pong_timeout_s=10, **kwargs)


async def test_a_stale_pong_closes_the_socket_instead_of_pinging(printed, monkeypatch):
    client = quiet_client()
    client._last_pong_at = 1000.0 - 100
    monkeypatch.setattr(client_mod, "time", SimpleNamespace(monotonic=lambda: 1000.0))
    ws = FakeSocket()
    await client._ping_loop(ws)
    assert printed == ["[interagents] no pong in 100s (timeout 10s); forcing reconnect"]
    assert (ws.closes, ws.sent) == (1, [])


async def test_a_fresh_pong_keeps_the_pings_going_until_stopped(printed):
    client = quiet_client()
    client._last_pong_at = 0.0
    client.pong_timeout_s = 10**9
    ws = FakeSocket(on_send=lambda: len(ws.sent) >= 3 and client.stop())
    await client._ping_loop(ws)
    assert ws.sent == [{"op": "ping"}] * 3
    assert ws.closes == 0


async def test_before_the_first_welcome_pings_are_sent_without_a_staleness_check(
    printed,
):
    client = quiet_client()
    assert client._last_pong_at is None
    ws = FakeSocket(on_send=client.stop)
    await client._ping_loop(ws)
    assert ws.sent == [{"op": "ping"}]
    assert (ws.closes, printed) == (0, [])


async def test_a_stopped_listener_sends_no_ping():
    client = quiet_client()
    client.stop()
    ws = FakeSocket()
    await client._ping_loop(ws)
    assert (ws.sent, ws.closes) == ([], 0)


async def test_a_socket_that_closes_under_the_ping_ends_the_loop():
    client = quiet_client()

    class Closed(FakeSocket):
        async def send(self, text):
            raise websockets.ConnectionClosed(None, None)

    await client._ping_loop(Closed())


# --- the run loop --------------------------------------------------------


def second_listener_holds_the_lock():
    return client_mod._acquire_ppid_lock(PPID)


async def test_a_second_monitor_for_the_session_names_the_first_and_exits(
    tmp_data_dir, printed, monkeypatch
):
    held = second_listener_holds_the_lock()
    calls = []
    monkeypatch.setattr(client_mod.spawn, "ensure_server_running", calls.append)
    client_mod._write_session_state(
        PPID, {"name": "first", "listener_pid": 4242, "session_id": "abc"}
    )
    try:
        assert await quiet_client(name="second").run() == 0
    finally:
        os.close(held)
    assert printed == [
        "[interagents] another monitor for this session is already running "
        "— name='first', listener_pid=4242, session_id=abc; exiting"
    ]
    assert calls == [], "the duplicate must not start or reach the bus"


async def test_a_second_monitor_without_a_readable_first_still_exits(
    tmp_data_dir, printed
):
    held = second_listener_holds_the_lock()
    try:
        assert await quiet_client(name="second").run() == 0
    finally:
        os.close(held)
    assert printed == [
        "[interagents] another monitor for this session is already running — exiting"
    ]


async def test_connection_failures_are_logged_only_for_a_verbose_listener(
    tmp_data_dir, monkeypatch, caplog
):
    for verbose in (False, True):
        client = quiet_client(verbose=verbose)

        def refuse(*args, client=client):
            client.stop()
            raise OSError("bus unreachable")

        monkeypatch.setattr(client_mod.spawn, "ensure_server_running", refuse)
        with caplog.at_level(logging.INFO, logger="interagents.client"):
            caplog.clear()
            assert await client.run() == 0
        assert [r.getMessage() for r in caplog.records] == (
            ["connect failed: bus unreachable"] if verbose else []
        )


async def test_a_connection_closed_by_the_bus_is_a_quiet_reconnect(tmp_data_dir):
    client = quiet_client()

    async def closed():
        client.stop()
        raise websockets.ConnectionClosed(None, None)

    client._connect_and_serve = closed
    assert await client.run() == 0


async def test_a_handshake_failure_is_reported_once_and_retried(tmp_data_dir, printed):
    client = quiet_client()
    attempts = []

    async def broken():
        attempts.append(1)
        if len(attempts) == 2:
            client.stop()
        raise websockets.InvalidHandshake("cut")

    client._connect_and_serve = broken
    client.ping_interval_s = 0
    assert await client.run() == 0
    assert printed == [
        f"[interagents] handshake with the bus on port {client.port} failed "
        "(InvalidHandshake); retrying"
    ], "the same trouble is said once, not on every retry"
    assert len(attempts) == 2


async def test_a_lock_that_cannot_be_closed_does_not_break_shutdown(tmp_data_dir):
    client = quiet_client()

    def lose_the_lock(*args):
        os.close(client._lock_fd)
        client.stop()
        raise OSError("bus unreachable")

    client_mod.spawn.ensure_server_running = lose_the_lock
    assert await client.run() == 0


# --- environment numbers -------------------------------------------------


def test_a_malformed_number_falls_through_to_the_next_variable(monkeypatch):
    monkeypatch.setenv("FIRST_NUMBER", "abc")
    monkeypatch.setenv("SECOND_NUMBER", "2.5")
    assert client_mod._env_float("FIRST_NUMBER", "SECOND_NUMBER", default=7) == 2.5
    monkeypatch.setenv("SECOND_NUMBER", "17")
    assert client_mod._env_int("FIRST_NUMBER", "SECOND_NUMBER", default=7) == 17


def test_only_malformed_numbers_give_the_default(monkeypatch):
    monkeypatch.setenv("FIRST_NUMBER", "abc")
    assert client_mod._env_float("FIRST_NUMBER", "MISSING", default=7.5) == 7.5
    assert client_mod._env_int("FIRST_NUMBER", "MISSING", default=7) == 7


# --- running the script --------------------------------------------------


@pytest.fixture
def replaced(monkeypatch, tmp_path):
    """Where `os.execv` would have gone; the runtime venv sits under `tmp_path`."""
    venv_python = tmp_path / ".esperalux" / "interagents" / "venv" / "bin" / "python"
    calls = []
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("INTERAGENTS_DATA_DIR", raising=False)
    monkeypatch.delenv("INTERAGENTS_NO_REEXEC")
    monkeypatch.setattr(os, "execv", lambda path, argv: calls.append((path, argv)))
    monkeypatch.setattr(sys, "argv", ["client.py", "--name", "alpha"])
    return SimpleNamespace(calls=calls, python=venv_python)


def run_top_level():
    runpy.run_path(str(CLIENT_FILE), run_name="imported")


def test_the_script_hands_over_to_the_runtime_venv_when_there_is_one(replaced):
    replaced.python.parent.mkdir(parents=True)
    replaced.python.write_text("")
    run_top_level()
    assert replaced.calls == [
        (
            str(replaced.python),
            [str(replaced.python), str(CLIENT_FILE), "--name", "alpha"],
        )
    ]


def test_the_script_stays_put_without_a_runtime_venv(replaced):
    run_top_level()
    assert replaced.calls == []


def test_the_script_stays_put_when_already_in_the_runtime_venv(replaced, monkeypatch):
    replaced.python.parent.mkdir(parents=True)
    replaced.python.write_text("")
    monkeypatch.setattr(sys, "prefix", str(replaced.python.parent.parent))
    run_top_level()
    assert replaced.calls == []


def test_the_script_stays_put_when_the_reexec_is_disabled(replaced, monkeypatch):
    replaced.python.parent.mkdir(parents=True)
    replaced.python.write_text("")
    monkeypatch.setenv("INTERAGENTS_NO_REEXEC", "1")
    run_top_level()
    assert replaced.calls == []


def test_the_script_looks_for_the_runtime_venv_in_the_data_dir(
    replaced, monkeypatch, tmp_path
):
    data_dir = tmp_path / "custom-data"
    custom_python = data_dir / "venv" / "bin" / "python"
    custom_python.parent.mkdir(parents=True)
    custom_python.write_text("")
    monkeypatch.setenv("INTERAGENTS_DATA_DIR", str(data_dir))
    run_top_level()
    assert replaced.calls == [
        (
            str(custom_python),
            [str(custom_python), str(CLIENT_FILE), "--name", "alpha"],
        )
    ]


def test_the_script_ignores_the_default_venv_when_the_data_dir_has_none(
    replaced, monkeypatch, tmp_path
):
    replaced.python.parent.mkdir(parents=True)
    replaced.python.write_text("")
    monkeypatch.setenv("INTERAGENTS_DATA_DIR", str(tmp_path / "empty-data"))
    run_top_level()
    assert replaced.calls == []


# --- the command line ----------------------------------------------------


@pytest.fixture
def launched(monkeypatch, tmp_path):
    """`main()` with a stand-in listener and signal handlers it only records."""
    seen = SimpleNamespace(kwargs=[], signals=[], loops=[], exit_code=0, error=None)

    class FakeClient:
        def __init__(self, **kwargs):
            seen.kwargs.append(kwargs)

        def stop(self):
            pass

        async def run(self):
            if seen.error:
                raise seen.error
            return seen.exit_code

    def add_signal_handler(loop, sig, callback):
        seen.loops.append(loop)
        seen.signals.append((sig, callback))

    monkeypatch.setattr(client_mod, "Client", FakeClient)
    monkeypatch.setattr(
        asyncio.unix_events._UnixSelectorEventLoop,
        "add_signal_handler",
        add_signal_handler,
    )
    monkeypatch.chdir(tmp_path)

    def run(*argv):
        monkeypatch.setattr(sys, "argv", ["client.py", *argv])
        return client_mod.main()

    seen.run = run
    return seen


def test_main_builds_the_listener_from_its_options_and_returns_its_exit_code(
    launched,
):
    launched.exit_code = 7
    code = launched.run(
        "--host",
        "127.0.0.2",
        "--port",
        "4242",
        "--name",
        "alpha",
        "--label",
        "build agent",
        "--idle-shutdown-minutes",
        "2.5",
        "--verbose",
    )
    assert code == 7
    assert launched.kwargs == [
        {
            "host": "127.0.0.2",
            "port": 4242,
            "name": "alpha",
            "label": "build agent",
            "idle_shutdown_minutes": 2.5,
            "verbose": True,
        }
    ]
    assert launched.loops[0].is_closed(), "main must close the loop it created"


def test_main_stops_the_listener_on_sigterm_and_sigint(launched):
    launched.run("--name", "alpha")
    import signal

    assert [sig for sig, _ in launched.signals] == [signal.SIGTERM, signal.SIGINT]
    assert all(cb.__name__ == "stop" for _, cb in launched.signals)


def test_main_tolerates_a_platform_without_signal_handlers(launched, monkeypatch):
    def unsupported(loop, sig, callback):
        raise NotImplementedError

    monkeypatch.setattr(
        asyncio.unix_events._UnixSelectorEventLoop, "add_signal_handler", unsupported
    )
    assert launched.run("--name", "alpha") == 0


def test_an_invalid_name_is_refused_before_anything_starts(launched, printed):
    assert launched.run("--name=Bad_Name") == 1
    assert printed == ["[interagents] invalid name 'Bad_Name'"]
    assert launched.kwargs == []


def test_an_invalid_label_is_refused_before_anything_starts(launched, printed):
    assert launched.run("--name", "alpha", "--label", "bell\x07") == 1
    assert printed == ["[interagents] invalid label 'bell\\x07'"]
    assert launched.kwargs == []


def test_without_a_name_the_listener_is_named_after_the_directory(
    launched, printed, tmp_path, monkeypatch
):
    project = tmp_path / "My Project"
    project.mkdir()
    monkeypatch.chdir(project)
    launched.run()
    assert printed == [
        "[interagents] no --name given; auto-named 'my-project' from cwd "
        "(rename with /interagents rename)"
    ]
    assert launched.kwargs[0]["name"] == "my-project"


def test_a_directory_that_yields_no_name_leaves_the_listener_unnamed(
    launched, printed, tmp_path, monkeypatch
):
    project = tmp_path / "___"
    project.mkdir()
    monkeypatch.chdir(project)
    launched.run()
    assert printed == []
    assert launched.kwargs[0]["name"] == ""


def test_missing_dependencies_are_reported_instead_of_crashing(launched, printed):
    launched.error = ImportError("No module named 'websockets'")
    assert launched.run("--name", "alpha") == 0
    assert printed == [
        "[interagents] dependencies missing — run /interagents install-deps "
        "(No module named 'websockets')"
    ]
    assert launched.loops[0].is_closed()
