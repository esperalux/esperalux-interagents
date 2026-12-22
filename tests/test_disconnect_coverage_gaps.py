# SPDX-FileCopyrightText: 2026 EsperaLux
# SPDX-License-Identifier: MIT
"""Stopping this session's listener: process checks, signalling and the wait."""

from __future__ import annotations

import json
import signal
import sys
from pathlib import Path

import psutil
import pytest
from bin import disconnect, shared

from tests import script_entry

SCRIPT = Path(disconnect.__file__)
SESSION_KEY = 12345
LISTENER_PID = 4321


class Clock:
    """Time that only passes when the code under test sleeps."""

    def __init__(self):
        self.now = 1000.0
        self.naps: list[float] = []

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.naps.append(seconds)
        self.now += seconds


def _state_file(listener_pid) -> Path:
    shared.secure_dir(shared.clients_dir())
    path = shared.client_session_path(SESSION_KEY)
    path.write_text(
        json.dumps({"session_id": "s1", "nonce": "n", "listener_pid": listener_pid})
    )
    return path


@pytest.fixture
def session(tmp_data_dir, monkeypatch):
    monkeypatch.setenv("INTERAGENTS_PPID_OVERRIDE", str(SESSION_KEY))


@pytest.fixture
def live_listener(session, monkeypatch):
    """A recorded listener that looks like ours; signals are recorded, not sent."""
    sent: list[tuple[int, int]] = []
    monkeypatch.setattr(disconnect, "_looks_like_interagents_client", lambda pid: True)
    monkeypatch.setattr(disconnect.os, "kill", lambda pid, sig: sent.append((pid, sig)))
    return sent, _state_file(LISTENER_PID)


class FakeProcess:
    def __init__(self, cmdline=None, error=None):
        self._cmdline, self._error = cmdline, error

    def __call__(self, pid):
        if self._error is not None:
            raise self._error
        return self

    def cmdline(self):
        return self._cmdline


@pytest.mark.parametrize(
    "cmdline",
    [
        ["python3", "/x/skills/interagents/bin/client.py", "--port", "1"],
        ["python3", "/opt/tools/interagents/run.py"],
        ["python3", "/elsewhere/bin/client.py"],
    ],
)
def test_a_process_running_our_client_is_recognised(monkeypatch, cmdline):
    monkeypatch.setattr(psutil, "Process", FakeProcess(cmdline))

    assert disconnect._looks_like_interagents_client(LISTENER_PID) is True


def test_an_unrelated_process_is_not_taken_for_our_client(monkeypatch):
    monkeypatch.setattr(psutil, "Process", FakeProcess(["vim", "notes.txt"]))

    assert disconnect._looks_like_interagents_client(LISTENER_PID) is False


@pytest.mark.parametrize(
    "error", [psutil.NoSuchProcess(LISTENER_PID), psutil.AccessDenied(LISTENER_PID)]
)
def test_a_process_that_cannot_be_inspected_is_never_signalled(monkeypatch, error):
    monkeypatch.setattr(psutil, "Process", FakeProcess(error=error))

    assert disconnect._looks_like_interagents_client(LISTENER_PID) is False


def test_without_psutil_the_process_is_given_the_benefit_of_the_doubt(monkeypatch):
    monkeypatch.setitem(sys.modules, "psutil", None)

    assert disconnect._looks_like_interagents_client(LISTENER_PID) is True


@pytest.mark.parametrize("recorded", [None, "not-a-pid", 0, -5])
def test_an_unusable_recorded_pid_is_treated_as_stale_and_signals_nothing(
    session, monkeypatch, capsys, recorded
):
    path = _state_file(recorded)
    monkeypatch.setattr(
        disconnect.os, "kill", lambda *a: pytest.fail("must not signal anyone")
    )

    assert disconnect.disconnect() == 0

    assert "not connected (stale state cleaned up)" in capsys.readouterr().out
    assert not path.exists()


def test_a_listener_that_exits_on_sigterm_is_reported_and_its_state_removed(
    live_listener, monkeypatch, capsys
):
    sent, path = live_listener
    monkeypatch.setattr(
        shared, "safe_pid_alive", lambda pid: (pid, signal.SIGTERM) not in sent
    )

    assert disconnect.disconnect(timeout=5) == 0

    assert sent == [(LISTENER_PID, signal.SIGTERM)]
    assert capsys.readouterr().out == f"disconnected listener_pid={LISTENER_PID}\n"
    assert not path.exists()


def test_the_wait_polls_every_tenth_of_a_second_until_the_listener_is_gone(
    live_listener, monkeypatch, capsys
):
    sent, path = live_listener
    clock = Clock()
    monkeypatch.setattr(disconnect, "time", clock)
    checks = iter([True, True, True, False])
    monkeypatch.setattr(shared, "safe_pid_alive", lambda pid: next(checks))

    assert disconnect.disconnect(timeout=3.0) == 0

    assert clock.naps == [0.1, 0.1]
    assert f"disconnected listener_pid={LISTENER_PID}" in capsys.readouterr().out
    assert not path.exists()


def test_a_listener_that_ignores_sigterm_is_only_reported_as_requested(
    live_listener, monkeypatch, capsys
):
    sent, path = live_listener
    clock = Clock()
    monkeypatch.setattr(disconnect, "time", clock)
    monkeypatch.setattr(shared, "safe_pid_alive", lambda pid: True)

    assert disconnect.disconnect(timeout=0.25) == 0

    assert clock.naps == [0.1, 0.1, 0.1]
    assert capsys.readouterr().out == (
        f"disconnect requested for listener_pid={LISTENER_PID}\n"
    )
    assert path.exists(), "the state stays until the listener is really gone"


def test_a_zero_timeout_signals_once_and_does_not_wait(
    live_listener, monkeypatch, capsys
):
    sent, path = live_listener
    clock = Clock()
    monkeypatch.setattr(disconnect, "time", clock)
    monkeypatch.setattr(shared, "safe_pid_alive", lambda pid: True)

    assert disconnect.disconnect(timeout=0.0) == 0

    assert clock.naps == []
    assert len(sent) == 1


def test_a_signal_the_os_refuses_is_a_failure_and_keeps_the_state(
    session, monkeypatch, capsys
):
    path = _state_file(LISTENER_PID)
    monkeypatch.setattr(shared, "safe_pid_alive", lambda pid: True)
    monkeypatch.setattr(disconnect, "_looks_like_interagents_client", lambda pid: True)

    def refuse(pid, sig):
        raise PermissionError("operation not permitted")

    monkeypatch.setattr(disconnect.os, "kill", refuse)

    assert disconnect.disconnect() == 1

    captured = capsys.readouterr()
    assert captured.err == "disconnect failed: operation not permitted\n"
    assert captured.out == ""
    assert path.exists()


def test_run_as_a_script_without_arguments_stops_this_session(
    session, monkeypatch, capsys
):
    monkeypatch.setenv(script_entry.NO_REEXEC, "1")

    code = script_entry.run_script(SCRIPT, [], monkeypatch)

    assert code == 0
    assert capsys.readouterr().out == "not connected\n"


def test_run_as_a_script_with_an_invalid_name_exits_2(session, monkeypatch, capsys):
    monkeypatch.setenv(script_entry.NO_REEXEC, "1")

    code = script_entry.run_script(SCRIPT, ["--name", "bad name!"], monkeypatch)

    assert code == 2
    assert "invalid name: 'bad name!'" in capsys.readouterr().err


def test_the_script_hands_over_to_the_runtime_venv(monkeypatch, tmp_path):
    python = script_entry.arm_reexec(monkeypatch, tmp_path)

    with pytest.raises(script_entry.Exec) as handed:
        script_entry.run_script(SCRIPT, ["--name", "x"], monkeypatch)

    assert handed.value.argv == [str(python), str(SCRIPT), "--name", "x"]


def test_the_script_adds_the_skill_dir_to_sys_path_when_it_is_missing(
    session, monkeypatch
):
    monkeypatch.setenv(script_entry.NO_REEXEC, "1")
    script_entry.without_skill_dir(monkeypatch, SCRIPT.parent.parent)

    script_entry.run_script(SCRIPT, [], monkeypatch)

    assert sys.path[0] == str(SCRIPT.parent.parent)


def test_a_process_that_is_not_ours_is_refused_and_keeps_its_state(
    session, monkeypatch, capsys
):
    path = _state_file(LISTENER_PID)
    monkeypatch.setattr(shared, "safe_pid_alive", lambda pid: True)
    monkeypatch.setattr(disconnect, "_looks_like_interagents_client", lambda pid: False)
    monkeypatch.setattr(
        disconnect.os, "kill", lambda *a: pytest.fail("must not signal anyone")
    )

    assert disconnect.disconnect() == 1

    captured = capsys.readouterr()
    assert captured.err == (
        f"refusing to terminate non-interagents process pid={LISTENER_PID}\n"
    )
    assert captured.out == ""
    assert path.exists()
