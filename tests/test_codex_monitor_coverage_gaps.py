# SPDX-FileCopyrightText: 2026 EsperaLux
# SPDX-License-Identifier: MIT
"""Startup, log recovery, thread setup and CLI of the Codex monitor adapter."""

import asyncio
import fcntl
import importlib.util
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from bin import storage

from tests.waiting import wait_until_async

ADAPTER = Path(__file__).resolve().parents[1] / "adapters/codex/monitor.py"


def load_monitor(name="codex_monitor_gaps"):
    spec = importlib.util.spec_from_file_location(name, ADAPTER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


monitor = load_monitor()


def build_monitor(tmp_path, *, thread_id="thread-test", position=None, log_text=None):
    journal = monitor.Journal(tmp_path / "journal.sqlite3", str(tmp_path))
    if thread_id:
        journal.set("thread_id", thread_id)
    if position is not None:
        journal.set("log_position", position)
    if log_text is not None:
        monitor.shared.secure_dir(monitor.shared.data_dir())
        monitor.shared.messages_log_path().write_text(log_text)
    rpc = SimpleNamespace(
        run_turn=AsyncMock(return_value="Listo"),
        request=AsyncMock(),
        start=AsyncMock(),
    )
    args = SimpleNamespace(
        name="codex-test",
        port=9474,
        allow_peer=[],
        turn_timeout=60,
        cwd=str(tmp_path),
    )
    return monitor.Monitor(args, journal, rpc)


@pytest.fixture
def bridge(tmp_data_dir, tmp_path):
    instance = build_monitor(tmp_path)
    yield instance
    instance.db.close()
    instance.journal.db.close()


def log_line(message_id, session_id, **extra):
    return (
        json.dumps(
            {
                "msg_id": message_id,
                "from": "peer-id",
                "from_name": "milk",
                "text": f"text of {message_id}",
                "ts": "2026-09-20",
                "to_session_id": session_id,
                **extra,
            }
        )
        + "\n"
    )


def stored_ids(bridge):
    return [r[0] for r in bridge.db.execute("select id from messages order by seq")]


# --- re-exec into the user's runtime -------------------------------------


def runtime_under(data_dir):
    runtime = data_dir / "venv/bin/python"
    runtime.parent.mkdir(parents=True)
    runtime.write_text("")
    return runtime


def test_module_hands_over_to_the_user_runtime_when_it_exists(tmp_path, monkeypatch):
    runtime = runtime_under(tmp_path)
    monkeypatch.setenv("INTERAGENTS_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("INTERAGENTS_NO_REEXEC")
    execv = Mock()
    monkeypatch.setattr(os, "execv", execv)
    monkeypatch.setattr(sys, "argv", ["monitor.py", "--cwd", "somewhere"])

    load_monitor("codex_monitor_reexec")

    execv.assert_called_once_with(
        str(runtime), [str(runtime), "monitor.py", "--cwd", "somewhere"]
    )


def test_module_stays_put_when_reexec_is_disabled(tmp_path, monkeypatch):
    runtime_under(tmp_path)
    monkeypatch.setenv("INTERAGENTS_DATA_DIR", str(tmp_path))
    execv = Mock()
    monkeypatch.setattr(os, "execv", execv)

    load_monitor("codex_monitor_no_reexec")

    execv.assert_not_called()


def test_module_stays_put_when_already_inside_the_user_runtime(tmp_path, monkeypatch):
    runtime = runtime_under(tmp_path)
    monkeypatch.setenv("INTERAGENTS_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("INTERAGENTS_NO_REEXEC")
    monkeypatch.setattr(sys, "prefix", str(runtime.parent.parent))
    execv = Mock()
    monkeypatch.setattr(os, "execv", execv)

    load_monitor("codex_monitor_inside")

    execv.assert_not_called()


def test_module_stays_put_when_the_user_runtime_is_absent(tmp_path, monkeypatch):
    monkeypatch.setenv("INTERAGENTS_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("INTERAGENTS_NO_REEXEC")
    execv = Mock()
    monkeypatch.setattr(os, "execv", execv)

    load_monitor("codex_monitor_no_runtime")

    execv.assert_not_called()


# --- where the monitor starts reading the legacy log ---------------------


def test_a_first_start_skips_the_history_already_in_the_log(tmp_data_dir, tmp_path):
    text = log_line("old", "someone")
    instance = build_monitor(tmp_path, log_text=text)
    try:
        assert instance.journal.get("log_position") == len(text.encode())
    finally:
        instance.db.close()
        instance.journal.db.close()


def test_a_first_start_without_a_log_begins_at_zero(tmp_data_dir, tmp_path):
    instance = build_monitor(tmp_path)
    try:
        assert instance.journal.get("log_position") == 0
    finally:
        instance.db.close()
        instance.journal.db.close()


def test_a_restart_keeps_the_position_it_had_reached(tmp_data_dir, tmp_path):
    instance = build_monitor(tmp_path, position=3, log_text=log_line("old", "someone"))
    try:
        assert instance.journal.get("log_position") == 3
    finally:
        instance.db.close()
        instance.journal.db.close()


# --- recovering what arrived while the websocket was down ----------------


def test_recovery_without_a_log_leaves_the_position_alone(bridge):
    bridge.journal.set("log_position", 42)
    bridge.recover_log()
    assert bridge.journal.get("log_position") == 42


def test_recovery_picks_up_new_lines_and_advances_the_position(bridge):
    first = log_line("one", bridge.listener.session_id)
    monitor.shared.messages_log_path().write_text(first)
    bridge.recover_log()
    second = log_line("two", bridge.listener.session_id)
    with monitor.shared.messages_log_path().open("a") as stream:
        stream.write(second)
    bridge.recover_log()
    assert stored_ids(bridge) == ["one", "two"]
    assert bridge.journal.get("log_position") == len((first + second).encode())


def test_recovery_with_nothing_new_does_not_reread(bridge):
    path = monitor.shared.messages_log_path()
    path.write_text(log_line("seen", bridge.listener.session_id))
    bridge.journal.set("log_position", path.stat().st_size)
    bridge.recover_log()
    assert stored_ids(bridge) == [], "lines before the position are already handled"


def test_recovery_restarts_from_the_top_when_the_log_was_replaced(bridge):
    path = monitor.shared.messages_log_path()
    bridge.journal.set("log_position", 10_000)
    text = log_line("fresh", bridge.listener.session_id)
    path.write_text(text)
    bridge.recover_log()
    assert stored_ids(bridge) == ["fresh"]
    assert bridge.journal.get("log_position") == len(text.encode())


def test_recovery_waits_for_an_append_still_in_progress(bridge):
    path = monitor.shared.messages_log_path()
    complete = log_line("done-line", bridge.listener.session_id)
    pending = log_line("late", bridge.listener.session_id)
    path.write_text(complete + pending[:25])
    bridge.recover_log()
    assert stored_ids(bridge) == ["done-line"]
    assert bridge.journal.get("log_position") == len(complete.encode()), (
        "the incomplete line must be read again once finished"
    )
    with path.open("a") as stream:
        stream.write(pending[25:])
    bridge.recover_log()
    assert stored_ids(bridge) == ["done-line", "late"]


# --- recognising a reply the bus already carries -------------------------


@pytest.fixture
def awaiting_reply(bridge):
    row = {"id": "request-1", "from_name": "milk", "from_session_id": "peer-id"}
    reply = "answer: [reply-to:request-1] listo"

    def sent(**fields):
        payload = {"from": bridge.listener.session_id, "text": reply, **fields}
        return json.dumps(payload) + "\n"

    return SimpleNamespace(row=row, reply=reply, sent=sent, bridge=bridge)


def test_a_reply_logged_by_name_is_acknowledged(awaiting_reply):
    monitor.shared.messages_log_path().write_text(awaiting_reply.sent(to="milk"))
    assert awaiting_reply.bridge.acknowledged(awaiting_reply.row, awaiting_reply.reply)


def test_a_reply_logged_by_session_is_acknowledged(awaiting_reply):
    monitor.shared.messages_log_path().write_text(
        awaiting_reply.sent(to_session_id="peer-id")
    )
    assert awaiting_reply.bridge.acknowledged(awaiting_reply.row, awaiting_reply.reply)


def test_a_reply_to_someone_else_is_not_an_acknowledgement(awaiting_reply):
    monitor.shared.messages_log_path().write_text(awaiting_reply.sent(to="vegeta"))
    assert not awaiting_reply.bridge.acknowledged(
        awaiting_reply.row, awaiting_reply.reply
    )


def test_a_reply_from_another_session_is_not_an_acknowledgement(awaiting_reply):
    monitor.shared.messages_log_path().write_text(
        awaiting_reply.sent(to="milk", **{"from": "impostor"})
    )
    assert not awaiting_reply.bridge.acknowledged(
        awaiting_reply.row, awaiting_reply.reply
    )


def test_a_different_text_is_not_an_acknowledgement(awaiting_reply):
    monitor.shared.messages_log_path().write_text(
        awaiting_reply.sent(to="milk", text="answer: something else")
    )
    assert not awaiting_reply.bridge.acknowledged(
        awaiting_reply.row, awaiting_reply.reply
    )


def test_a_corrupt_log_line_does_not_hide_the_reply_after_it(awaiting_reply):
    monitor.shared.messages_log_path().write_text(
        "{ not json\n" + awaiting_reply.sent(to="milk")
    )
    assert awaiting_reply.bridge.acknowledged(awaiting_reply.row, awaiting_reply.reply)


def test_a_rotated_log_is_searched_too(awaiting_reply):
    path = monitor.shared.messages_log_path()
    path.write_text(awaiting_reply.sent(to="vegeta"))
    path.with_name("messages.log.1").write_text(awaiting_reply.sent(to="milk"))
    assert awaiting_reply.bridge.acknowledged(awaiting_reply.row, awaiting_reply.reply)


def test_an_unreadable_log_entry_is_skipped_not_fatal(awaiting_reply):
    path = monitor.shared.messages_log_path()
    path.with_name("messages.log.0").mkdir()
    path.write_text(awaiting_reply.sent(to="milk"))
    assert awaiting_reply.bridge.acknowledged(awaiting_reply.row, awaiting_reply.reply)


def test_nothing_is_acknowledged_when_only_an_unreadable_entry_exists(awaiting_reply):
    monitor.shared.messages_log_path().with_name("messages.log.0").mkdir()
    assert not awaiting_reply.bridge.acknowledged(
        awaiting_reply.row, awaiting_reply.reply
    )


# --- the work loop -------------------------------------------------------


async def test_the_loop_leaves_deliveries_alone_until_the_bus_has_connected(bridge):
    storage.store_message(
        bridge.db,
        message_id="early",
        kind="direct",
        from_session_id="peer-id",
        from_name="milk",
        from_agent="claude",
        text="please act",
        created_at=datetime.now(timezone.utc).isoformat(),
        recipients=[bridge.listener.session_id],
    )
    passes = []
    clear = bridge.wakeup.clear
    bridge.wakeup.clear = lambda: (passes.append(1), clear())[1]
    task = asyncio.create_task(bridge.work())
    await wait_until_async(lambda: passes, "the loop never started")
    bridge.wakeup.set()
    await wait_until_async(lambda: len(passes) >= 2, "the loop never came around")
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)

    bridge.rpc.run_turn.assert_not_awaited()
    assert bridge.journal.job("early") is None, "no job may start before connecting"


# --- the Codex thread ----------------------------------------------------


async def test_first_start_opens_a_new_thread_and_remembers_it(
    tmp_data_dir, tmp_path, capsys
):
    instance = build_monitor(tmp_path, thread_id=None)
    instance.rpc.request.return_value = {"thread": {"id": "brand-new"}}
    try:
        await instance.initialize_thread()
        instance.rpc.request.assert_awaited_once_with(
            "thread/start",
            {"cwd": str(tmp_path), "developerInstructions": monitor.INSTRUCTIONS},
        )
        assert instance.journal.get("thread_id") == "brand-new"
        assert (
            f"name=codex-test thread=brand-new cwd={tmp_path}"
            in capsys.readouterr().out
        )
    finally:
        instance.db.close()
        instance.journal.db.close()


async def test_restart_resumes_the_thread_it_had(bridge):
    bridge.rpc.request.return_value = {"thread": {"id": "thread-test"}}
    await bridge.initialize_thread()
    bridge.rpc.request.assert_awaited_once_with(
        "thread/resume",
        {
            "cwd": bridge.args.cwd,
            "developerInstructions": monitor.INSTRUCTIONS,
            "threadId": "thread-test",
        },
    )


# --- the lifecycle -------------------------------------------------------


@pytest.fixture
def lifecycle(bridge, monkeypatch):
    seen = SimpleNamespace(order=[], cancelled=[], stopped=0)
    bridge.rpc.start = AsyncMock(side_effect=lambda: seen.order.append("rpc.start"))
    bridge.initialize_thread = AsyncMock(
        side_effect=lambda: seen.order.append("initialize_thread")
    )

    async def forever(name):
        seen.order.append(name)
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            seen.cancelled.append(name)
            raise

    def stop():
        seen.stopped += 1

    bridge.listener.stop = stop
    seen.forever = forever
    return seen


async def test_run_starts_codex_then_the_thread_then_both_loops(bridge, lifecycle):
    async def work():
        raise RuntimeError("stop here")

    bridge.listener.run = lambda: lifecycle.forever("listener")
    bridge.work = work
    with pytest.raises(RuntimeError, match="^stop here$"):
        await bridge.run()
    assert lifecycle.order[:3] == ["rpc.start", "initialize_thread", "listener"]


async def test_a_failing_loop_stops_the_listener_and_cancels_the_other(
    bridge, lifecycle
):
    async def work():
        await wait_until_async(
            lambda: "listener" in lifecycle.order, "listener never started"
        )
        raise RuntimeError("worker died")

    bridge.listener.run = lambda: lifecycle.forever("listener")
    bridge.work = work
    with pytest.raises(RuntimeError, match="^worker died$"):
        await bridge.run()
    assert lifecycle.stopped == 1
    assert lifecycle.cancelled == ["listener"]


async def test_a_listener_that_ends_also_ends_the_run_and_cancels_the_worker(
    bridge, lifecycle
):
    async def listener():
        await wait_until_async(
            lambda: "worker" in lifecycle.order, "worker never started"
        )
        return 0

    bridge.listener.run = listener
    bridge.work = lambda: lifecycle.forever("worker")
    await bridge.run()
    assert lifecycle.stopped == 1
    assert lifecycle.cancelled == ["worker"]


# --- the command line ----------------------------------------------------


@pytest.fixture
def cli(tmp_data_dir, tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("INTERAGENTS_PPID_OVERRIDE", "unset-by-test")

    def invoke(*argv):
        monkeypatch.setattr(monitor.sys, "argv", ["monitor.py", *argv])
        return monitor.main()

    return SimpleNamespace(workspace=workspace, invoke=invoke)


@pytest.mark.parametrize("name", ["Upper", "-leading", "has_underscore", "a" * 41, ""])
def test_an_invalid_monitor_name_is_refused(cli, capsys, name):
    with pytest.raises(SystemExit) as stop:
        cli.invoke("--cwd", str(cli.workspace), f"--name={name}")
    assert stop.value.code == 2
    assert "Invalid monitor name" in capsys.readouterr().err


def test_the_longest_allowed_name_is_accepted(cli, monkeypatch):
    served = AsyncMock()
    monkeypatch.setattr(monitor, "serve", served)
    cli.invoke("--cwd", str(cli.workspace), "--name", "a" * 40)
    assert served.await_args.args[0].name == "a" * 40


@pytest.mark.parametrize("timeout", ["0", "-5"])
def test_a_non_positive_turn_timeout_is_refused(cli, capsys, timeout):
    with pytest.raises(SystemExit) as stop:
        cli.invoke("--cwd", str(cli.workspace), "--turn-timeout", timeout)
    assert stop.value.code == 2
    assert "cwd must be a directory and timeout positive" in capsys.readouterr().err


def test_a_workspace_that_is_a_file_is_refused(cli, capsys, tmp_path):
    file = tmp_path / "not-a-directory"
    file.write_text("")
    with pytest.raises(SystemExit) as stop:
        cli.invoke("--cwd", str(file))
    assert stop.value.code == 2
    assert "cwd must be a directory and timeout positive" in capsys.readouterr().err


def test_the_monitor_refuses_to_run_without_sqlite_persistence(
    cli, capsys, monkeypatch
):
    monkeypatch.setenv("INTERAGENTS_SQLITE_ENABLED", "0")
    with pytest.raises(SystemExit) as stop:
        cli.invoke("--cwd", str(cli.workspace))
    assert stop.value.code == 2
    assert "requires Interagents SQLite persistence" in capsys.readouterr().err


def test_status_prints_the_thread_and_the_job_counts(cli, capsys):
    directory = monitor.monitor_dir("codex-test")
    journal = monitor.Journal(directory / "monitor.sqlite3", str(cli.workspace))
    journal.set("thread_id", "thread-9")
    journal.save("a", "done")
    journal.save("b", "done")
    journal.save("c", "reply")
    journal.db.close()

    cli.invoke("--cwd", str(cli.workspace), "--name", "codex-test", "--status")

    lines = capsys.readouterr().out.splitlines()
    assert sorted(lines) == sorted(
        [
            f"cwd={json.dumps(str(cli.workspace.resolve()))}",
            'thread_id="thread-9"',
            "done=2",
            "reply=1",
        ]
    )
    assert directory.stat().st_mode & 0o777 == 0o700, "monitor state stays private"


def test_a_workspace_that_does_not_exist_is_refused_without_a_traceback(
    cli, capsys, tmp_path
):
    with pytest.raises(SystemExit) as stop:
        cli.invoke("--cwd", str(tmp_path / "gone"))
    assert stop.value.code == 2
    assert "cwd does not exist or cannot be resolved" in capsys.readouterr().err


def test_status_closes_the_connection_it_opened(cli, monkeypatch):
    directory = monitor.monitor_dir("codex-test")
    monitor.Journal(directory / "monitor.sqlite3", str(cli.workspace)).db.close()
    opened = []
    real_connect = sqlite3.connect

    def recording(*args, **kwargs):
        opened.append(real_connect(*args, **kwargs))
        return opened[-1]

    monkeypatch.setattr(monitor.sqlite3, "connect", recording)

    cli.invoke("--cwd", str(cli.workspace), "--name", "codex-test", "--status")

    with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
        opened[0].execute("select 1")


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        (b"", "no such table"),
        (b"this is not a database " * 8, "file is not a database"),
    ],
    ids=["no-tables", "not-a-database"],
)
def test_status_of_a_state_file_it_cannot_read_ends_with_a_message(
    cli, content, reason
):
    directory = monitor.monitor_dir("codex-test")
    monitor.shared.secure_dir(directory)
    (directory / "monitor.sqlite3").write_bytes(content)

    with pytest.raises(SystemExit) as stop:
        cli.invoke("--cwd", str(cli.workspace), "--name", "codex-test", "--status")

    assert str(stop.value.code).startswith(f"monitor state unreadable: {reason}")


def test_a_second_monitor_with_the_same_name_is_refused(cli, capsys):
    directory = monitor.monitor_dir("codex-test")
    monitor.shared.secure_dir(directory)
    with (directory / "monitor.lock").open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(SystemExit) as stop:
            cli.invoke("--cwd", str(cli.workspace), "--name", "codex-test")
    assert stop.value.code == 2
    assert "Monitor already running" in capsys.readouterr().err


def test_main_runs_the_service_from_the_workspace_with_its_options(cli, monkeypatch):
    seen = SimpleNamespace()

    async def serve(args, journal):
        seen.args, seen.journal = args, journal
        seen.cwd = os.getcwd()
        seen.override = os.environ["INTERAGENTS_PPID_OVERRIDE"]

    monkeypatch.setattr(monitor, "serve", serve)
    cli.invoke(
        "--cwd",
        str(cli.workspace),
        "--name",
        "codex-test",
        "--port",
        "4321",
        "--codex",
        "my-codex",
        "--allow-peer",
        "milk",
        "--allow-peer",
        "vegeta",
        "--turn-timeout",
        "12.5",
    )

    assert (
        seen.args.name,
        seen.args.cwd,
        seen.args.port,
        seen.args.codex,
        seen.args.allow_peer,
        seen.args.turn_timeout,
    ) == (
        "codex-test",
        str(cli.workspace.resolve()),
        4321,
        "my-codex",
        ["milk", "vegeta"],
        12.5,
    )
    assert Path(seen.cwd).resolve() == cli.workspace.resolve()
    assert seen.override == str(os.getpid())
    with pytest.raises(sqlite3.ProgrammingError):
        seen.journal.db.execute("select 1")


def test_the_port_defaults_to_the_one_the_environment_names(cli, monkeypatch):
    served = AsyncMock()
    monkeypatch.setattr(monitor, "serve", served)
    monkeypatch.setenv("INTERAGENTS_PORT", "5151")
    monkeypatch.delenv("CLAUDE_PLUGIN_OPTION_PORT")
    cli.invoke("--cwd", str(cli.workspace))
    assert served.await_args.args[0].port == 5151


@pytest.mark.parametrize("interruption", [KeyboardInterrupt, asyncio.CancelledError])
def test_an_interrupted_service_exits_quietly_and_closes_the_journal(
    cli, monkeypatch, interruption
):
    seen = SimpleNamespace()

    async def serve(args, journal):
        seen.journal = journal
        raise interruption()

    monkeypatch.setattr(monitor, "serve", serve)
    cli.invoke("--cwd", str(cli.workspace))
    with pytest.raises(sqlite3.ProgrammingError):
        seen.journal.db.execute("select 1")


def test_a_crashing_service_still_closes_the_journal_and_reports_the_error(
    cli, monkeypatch
):
    seen = SimpleNamespace()

    async def serve(args, journal):
        seen.journal = journal
        raise RuntimeError("codex exploded")

    monkeypatch.setattr(monitor, "serve", serve)
    with pytest.raises(RuntimeError, match="^codex exploded$"):
        cli.invoke("--cwd", str(cli.workspace))
    with pytest.raises(sqlite3.ProgrammingError):
        seen.journal.db.execute("select 1")
