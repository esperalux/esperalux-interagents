# SPDX-FileCopyrightText: 2026 EsperaLux
# SPDX-License-Identifier: MIT
"""Server election: what is waited for, what is never spawned, what fails loudly."""

from __future__ import annotations

import errno
import os
import socket
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from bin import shared, spawn

HOST = "127.0.0.1"
CLOSED_FD = -1


class Clock:
    """Time that only passes when the code under test sleeps."""

    def __init__(self):
        self.now = 500.0
        self.naps: list[float] = []

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.naps.append(seconds)
        self.now += seconds


class FakeSocket:
    """Stands in for the election socket; `bind` fails with the given errno."""

    def __init__(self, bind_errno=None):
        self.bind_errno = bind_errno
        self.closed = False
        self.options: list[tuple] = []
        self.bound: tuple | None = None

    def setsockopt(self, level, option, value):
        self.options.append((level, option, value))

    def bind(self, address):
        if self.bind_errno is not None:
            raise OSError(self.bind_errno, os.strerror(self.bind_errno))
        self.bound = address

    def fileno(self):
        return 3

    def close(self):
        self.closed = True


@pytest.fixture
def down(monkeypatch):
    """No server is listening and no supervisor owns the endpoint."""
    monkeypatch.setattr(spawn, "is_server_up", lambda host, port, timeout=0.3: False)


def _forbid_spawning(monkeypatch):
    monkeypatch.setattr(
        spawn.subprocess,
        "Popen",
        lambda *a, **k: pytest.fail("a server must not be spawned"),
    )


# -- probing and waiting -------------------------------------------------------


def test_a_listening_port_is_reported_up_and_a_closed_one_down(free_port):
    assert spawn.is_server_up(HOST, free_port) is False

    with socket.socket() as listener:
        listener.bind((HOST, free_port))
        listener.listen()
        assert spawn.is_server_up(HOST, free_port) is True


def test_waiting_gives_up_after_the_timeout_polling_every_50ms(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(spawn, "time", clock)
    monkeypatch.setattr(spawn, "is_server_up", lambda host, port: False)

    assert spawn.wait_for_server(HOST, 1234, timeout=0.2) is False

    assert clock.naps == [0.05] * 4


def test_waiting_ends_as_soon_as_the_server_answers(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(spawn, "time", clock)
    answers = iter([False, False, True])
    seen = []
    monkeypatch.setattr(
        spawn,
        "is_server_up",
        lambda host, port: seen.append((host, port)) or next(answers),
    )

    assert spawn.wait_for_server("10.1.1.1", 77, timeout=5.0) is True

    assert seen == [("10.1.1.1", 77)] * 3
    assert clock.naps == [0.05, 0.05]


def test_a_zero_timeout_never_looks(monkeypatch):
    monkeypatch.setattr(spawn, "is_server_up", lambda *a: pytest.fail("must not probe"))

    assert spawn.wait_for_server(HOST, 1234, timeout=0) is False


# -- election -----------------------------------------------------------------


def test_a_server_already_up_is_left_alone(monkeypatch):
    monkeypatch.setattr(spawn, "is_server_up", lambda host, port, timeout=0.3: True)
    monkeypatch.setattr(
        spawn, "supervisor_owns", lambda *a: pytest.fail("must not ask the supervisor")
    )
    _forbid_spawning(monkeypatch)

    assert spawn.ensure_server_running(port=1234) is True


@pytest.mark.parametrize("comes_up", [True, False])
def test_when_the_supervisor_owns_the_endpoint_it_waits_and_never_spawns(
    down, monkeypatch, comes_up
):
    asked, waited = [], []
    monkeypatch.setattr(spawn, "supervisor_owns", lambda *a: asked.append(a) or True)
    monkeypatch.setattr(
        spawn,
        "wait_for_server",
        lambda host, port, timeout: waited.append((host, port, timeout)) or comes_up,
    )
    _forbid_spawning(monkeypatch)

    assert spawn.ensure_server_running(port=4321, host="10.0.0.9") is comes_up

    assert asked == [("10.0.0.9", 4321, shared.DEFAULT_PORT)]
    assert waited == [("10.0.0.9", 4321, 2.0)]


@pytest.mark.parametrize("code", [errno.EADDRINUSE, errno.EACCES])
@pytest.mark.parametrize("comes_up", [True, False])
def test_losing_the_bind_race_means_waiting_for_the_winners_server(
    down, monkeypatch, code, comes_up
):
    sock = FakeSocket(bind_errno=code)
    monkeypatch.setattr(spawn.socket, "socket", lambda *a: sock)
    waited = []
    monkeypatch.setattr(
        spawn,
        "wait_for_server",
        lambda host, port, timeout: waited.append((host, port, timeout)) or comes_up,
    )
    _forbid_spawning(monkeypatch)

    assert spawn.ensure_server_running(port=4321) is comes_up

    assert waited == [(HOST, 4321, 2.0)]
    assert sock.closed


@pytest.mark.parametrize("code", [errno.EADDRNOTAVAIL, errno.EPERM, errno.EINVAL])
def test_any_other_bind_failure_is_raised_not_papered_over(down, monkeypatch, code):
    sock = FakeSocket(bind_errno=code)
    monkeypatch.setattr(spawn.socket, "socket", lambda *a: sock)
    monkeypatch.setattr(
        spawn, "wait_for_server", lambda *a, **k: pytest.fail("must not wait")
    )
    _forbid_spawning(monkeypatch)

    with pytest.raises(OSError) as raised:
        spawn.ensure_server_running(port=4321)

    assert raised.value.errno == code
    assert sock.closed


def test_a_real_unassignable_address_is_raised(down, monkeypatch, free_port):
    _forbid_spawning(monkeypatch)

    with pytest.raises(OSError) as raised:
        spawn.ensure_server_running(port=free_port, host="203.0.113.77")

    assert raised.value.errno == errno.EADDRNOTAVAIL


def test_the_winner_spawns_the_server_on_the_socket_it_bound(
    down, tmp_data_dir, free_port, monkeypatch
):
    launched = {}
    closed_fds = []
    real_close = os.close

    def fake_popen(argv, **kwargs):
        launched.update(argv=argv, **kwargs)
        return SimpleNamespace(pid=4242)

    def record_close(fd):
        if launched:
            closed_fds.append(fd)
        real_close(fd)

    waited = []
    monkeypatch.setattr(spawn.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(spawn.os, "close", record_close)
    monkeypatch.setattr(
        spawn,
        "wait_for_server",
        lambda host, port, timeout: waited.append((host, port, timeout)) or True,
    )

    ready = spawn.ensure_server_running(
        port=free_port,
        idle_shutdown_minutes=3,
        server_path=Path("/srv/server.py"),
        python="/usr/bin/pyx",
    )

    assert ready is True
    (inherited,) = launched["pass_fds"]
    assert launched["argv"] == [
        "/usr/bin/pyx",
        "/srv/server.py",
        "--fd",
        str(inherited),
        "--host",
        HOST,
        "--port",
        str(free_port),
        "--idle-shutdown-minutes",
        "3",
    ]
    assert launched["stdin"] is spawn.subprocess.DEVNULL
    assert launched["stdout"] == launched["stderr"]
    assert launched["start_new_session"] is True
    assert launched["close_fds"] is True
    assert closed_fds == [launched["stdout"]], "the parent drops its log descriptor"
    assert waited == [(HOST, free_port, 5.0)]
    assert shared.token_path().exists()
    assert shared.server_log_path().exists()
    assert oct(shared.server_log_path().stat().st_mode & 0o777) == "0o600"


def test_the_listening_socket_is_closed_once_the_server_holds_it(
    down, tmp_data_dir, free_port, monkeypatch
):
    sock = FakeSocket()
    monkeypatch.setattr(spawn.socket, "socket", lambda *a: sock)
    monkeypatch.setattr(spawn.os, "set_inheritable", lambda fd, flag: None)
    monkeypatch.setattr(
        spawn.subprocess, "Popen", lambda *a, **k: SimpleNamespace(pid=1)
    )
    monkeypatch.setattr(spawn, "wait_for_server", lambda *a, **k: False)

    assert spawn.ensure_server_running(port=free_port) is False

    assert sock.bound == (HOST, free_port)
    assert (socket.SOL_SOCKET, socket.SO_REUSEADDR, 1) in sock.options
    assert sock.closed


def test_a_spawn_that_fails_still_releases_the_log_descriptor_and_raises(
    down, tmp_data_dir, free_port, monkeypatch
):
    seen = {}
    closed_fds = []
    real_close = os.close

    def failing_popen(argv, **kwargs):
        seen["log_fd"] = kwargs["stdout"]
        raise FileNotFoundError("no such interpreter")

    def record_close(fd):
        if seen:
            closed_fds.append(fd)
        real_close(fd)

    monkeypatch.setattr(spawn.subprocess, "Popen", failing_popen)
    monkeypatch.setattr(spawn.os, "close", record_close)

    with pytest.raises(FileNotFoundError, match="no such interpreter"):
        spawn.ensure_server_running(port=free_port, python="/nope")

    assert closed_fds == [seen["log_fd"]]


def _raising(error):
    def boom(*args, **kwargs):
        raise error

    return boom


def _break_data_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(spawn.shared, "secure_dir", _raising(PermissionError("dir")))


def _break_token(monkeypatch, tmp_path):
    monkeypatch.setattr(spawn.shared, "ensure_token", _raising(PermissionError("tok")))


def _break_log_file(monkeypatch, tmp_path):
    missing = tmp_path / "missing" / "server.log"
    monkeypatch.setattr(spawn.shared, "server_log_path", lambda: missing)


def _break_popen(monkeypatch, tmp_path):
    monkeypatch.setattr(spawn.subprocess, "Popen", _raising(OSError("no exec")))


@pytest.mark.parametrize(
    "break_it",
    [_break_data_dir, _break_token, _break_log_file, _break_popen],
    ids=["data-dir", "token", "log-file", "popen"],
)
def test_a_spawn_that_fails_leaves_the_port_free_to_take_again(
    down, tmp_data_dir, tmp_path, free_port, monkeypatch, break_it
):
    created = []
    real_socket = socket.socket

    def recording(*args):
        created.append(real_socket(*args))
        return created[-1]

    monkeypatch.setattr(spawn.socket, "socket", recording)
    break_it(monkeypatch, tmp_path)

    with pytest.raises(OSError):
        spawn.ensure_server_running(port=free_port)

    retaken = real_socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        retaken.bind((HOST, free_port))
    finally:
        retaken.close()
    assert [sock.fileno() for sock in created] == [CLOSED_FD]


def test_the_default_server_is_the_one_next_to_this_module():
    assert spawn._SERVER_PATH == Path(spawn.__file__).parent / "server.py"
    assert spawn._SERVER_PATH.is_file()
    assert sys.executable
