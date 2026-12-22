# SPDX-FileCopyrightText: 2026 EsperaLux
# SPDX-License-Identifier: MIT
"""Stale listener-state cleanup: lock handling and the failures around it."""

from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path

import pytest
from bin import discover, shared

STATE = {"session_id": "s1", "nonce": "n1", "listener_pid": 99}


@pytest.fixture
def session_file(tmp_path) -> Path:
    path = tmp_path / "777.session"
    path.write_text(json.dumps(STATE))
    return path


@pytest.fixture
def lock_file(session_file) -> Path:
    lock = session_file.with_name("777.lock")
    lock.write_text("")
    return lock


class CloseFails:
    """`os.close` that refuses one descriptor; the test releases it afterwards."""

    def __init__(self, monkeypatch):
        self.target: int | None = None
        self.refused = 0
        self._real = os.close
        monkeypatch.setattr(os, "close", self._close)

    def _close(self, fd):
        if fd == self.target:
            self.refused += 1
            raise OSError("close refused")
        self._real(fd)

    def release(self):
        self._real(self.target)


def _watch_open(monkeypatch, fail_for_lock=False) -> list[int]:
    """Record every descriptor opened on a lock file (optionally refusing it)."""
    opened: list[int] = []
    real_open = os.open

    def spy(path, *args, **kwargs):
        if str(path).endswith(".lock"):
            if fail_for_lock:
                raise PermissionError("lock unreadable")
            fd = real_open(path, *args, **kwargs)
            opened.append(fd)
            return fd
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", spy)
    return opened


def test_nothing_is_removed_without_a_path_or_an_expected_state(session_file):
    assert discover.unlink_if_matches(None, STATE) is False
    assert discover.unlink_if_matches(session_file, None) is False
    assert session_file.exists()


def test_a_state_file_without_the_session_suffix_is_removed_with_no_lock(tmp_path):
    path = tmp_path / "state.json"
    path.write_text(json.dumps(STATE))

    assert discover.unlink_if_matches(path, STATE) is True
    assert not path.exists()


def test_a_matching_state_is_removed_and_its_lock_is_released(
    session_file, lock_file, monkeypatch
):
    opened = _watch_open(monkeypatch)

    assert discover.unlink_if_matches(session_file, STATE) is True

    assert not session_file.exists()
    assert len(opened) == 1
    with pytest.raises(OSError):
        os.fstat(opened[0])  # the descriptor taking the lock was closed again


def test_a_live_listener_holding_the_lock_keeps_its_state(session_file, lock_file):
    holder = os.open(str(lock_file), os.O_WRONLY)
    fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        assert discover.unlink_if_matches(session_file, STATE) is False
    finally:
        os.close(holder)

    assert session_file.exists()


@pytest.mark.parametrize(
    "current",
    [
        {**STATE, "session_id": "other"},
        {**STATE, "nonce": "fresh"},
        {"listener_pid": 99},
    ],
)
def test_a_state_rewritten_by_a_newer_listener_is_not_removed(session_file, current):
    session_file.write_text(json.dumps(current))

    assert discover.unlink_if_matches(session_file, STATE) is False
    assert json.loads(session_file.read_text()) == current


def test_a_state_that_vanished_or_is_unreadable_reports_nothing_removed(
    session_file,
):
    session_file.write_text("{not json")

    assert discover.unlink_if_matches(session_file, STATE) is False
    assert session_file.read_text() == "{not json"

    session_file.unlink()
    assert discover.unlink_if_matches(session_file, STATE) is False


def test_a_lock_that_cannot_be_opened_does_not_stop_the_cleanup(
    session_file, lock_file, monkeypatch
):
    _watch_open(monkeypatch, fail_for_lock=True)

    assert discover.unlink_if_matches(session_file, STATE) is True
    assert not session_file.exists()


def test_a_file_that_cannot_be_unlinked_is_reported_as_kept(
    session_file, lock_file, monkeypatch
):
    def refuse(self, *args, **kwargs):
        raise PermissionError("read-only directory")

    monkeypatch.setattr(Path, "unlink", refuse)

    assert discover.unlink_if_matches(session_file, STATE) is False
    assert json.loads(session_file.read_text()) == STATE


def test_failing_to_release_the_lock_after_cleanup_is_not_an_error(
    session_file, lock_file, monkeypatch
):
    opened = _watch_open(monkeypatch)
    close = CloseFails(monkeypatch)
    real_flock = fcntl.flock

    def note_fd(fd, how):
        close.target = fd
        return real_flock(fd, how)

    monkeypatch.setattr(fcntl, "flock", note_fd)
    try:
        assert discover.unlink_if_matches(session_file, STATE) is True
    finally:
        close.release()

    assert close.refused == 1
    assert opened and not session_file.exists()


def test_failing_to_close_while_giving_up_the_lock_is_swallowed(
    session_file, lock_file, monkeypatch
):
    """A close error on the abort path is tolerated; both attempts are made."""
    holder = os.open(str(lock_file), os.O_WRONLY)
    fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
    close = CloseFails(monkeypatch)
    real_flock = fcntl.flock

    def note_fd(fd, how):
        if fd != holder:
            close.target = fd
        return real_flock(fd, how)

    monkeypatch.setattr(fcntl, "flock", note_fd)
    try:
        result = discover.unlink_if_matches(session_file, STATE)
    finally:
        close.release()
        os.close(holder)

    assert close.refused == 2, "the abort path and the fallback each try to close"
    assert isinstance(result, bool)


def test_the_session_of_a_process_without_a_key_has_no_listener_state(
    tmp_data_dir, monkeypatch
):
    monkeypatch.setattr(shared, "own_session_key", lambda: None)

    assert discover.find_listener_state_with_path() == (None, None)
    assert discover.find_listener_state() is None


def test_only_the_sessions_own_state_file_is_read(tmp_data_dir, monkeypatch):
    shared.secure_dir(shared.clients_dir())
    mine = shared.client_session_path(555)
    mine.write_text(json.dumps(STATE))
    shared.client_session_path(556).write_text(json.dumps({**STATE, "nonce": "x"}))
    monkeypatch.setattr(shared, "own_session_key", lambda: 555)

    assert discover.find_listener_state_with_path() == (STATE, mine)


def test_a_key_whose_state_file_is_missing_or_corrupt_has_no_listener_state(
    tmp_data_dir, monkeypatch
):
    shared.secure_dir(shared.clients_dir())
    monkeypatch.setattr(shared, "own_session_key", lambda: 555)
    assert discover.find_listener_state_with_path() == (None, None)

    shared.client_session_path(555).write_text("{broken")
    assert discover.find_listener_state_with_path() == (None, None)
