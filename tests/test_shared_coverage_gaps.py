# SPDX-FileCopyrightText: 2026 EsperaLux
# SPDX-License-Identifier: MIT
"""Token files, server identity checks and process-tree detection in `shared`."""

from __future__ import annotations

import errno
import json
import os
import stat
import sys
from types import SimpleNamespace

import psutil
import pytest
from bin import shared

# --- labels --------------------------------------------------------------


def test_a_label_is_stored_in_its_composed_unicode_form():
    assert shared.normalize_label("cafe\u0301") == "caf\u00e9"


# --- the token file ------------------------------------------------------


def test_an_existing_token_with_loose_permissions_is_tightened_and_kept(tmp_path):
    path = tmp_path / "token"
    path.write_text("kept-token\n")
    path.chmod(0o644)
    assert shared.ensure_token(path) == "kept-token"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_a_token_path_that_is_a_symlink_is_refused(tmp_path):
    target = tmp_path / "elsewhere"
    target.write_text("leaked")
    path = tmp_path / "token"
    path.symlink_to(target)
    with pytest.raises(RuntimeError, match="is not a regular file"):
        shared.ensure_token(path)


def test_a_token_path_that_is_a_directory_is_refused(tmp_path):
    path = tmp_path / "token"
    path.mkdir()
    with pytest.raises(RuntimeError, match="is not a regular file"):
        shared.ensure_token(path)


def test_a_token_that_cannot_be_tightened_is_still_read(tmp_path, monkeypatch):
    path = tmp_path / "token"
    path.write_text("kept-token")

    def refuse(target, mode):
        raise PermissionError(errno.EPERM, "not yours")

    monkeypatch.setattr(shared.os, "chmod", refuse)
    assert shared.ensure_token(path) == "kept-token"


def test_a_token_still_being_written_is_waited_for(tmp_path, monkeypatch):
    path = tmp_path / "token"
    path.write_text("")
    naps = []

    def nap(seconds):
        naps.append(seconds)
        path.write_text("late-token\n")

    import time

    monkeypatch.setattr(time, "sleep", nap)
    assert shared._read_token_with_retry(path, attempts=3, delay=0.25) == "late-token"
    assert naps == [0.25]


def test_a_token_file_that_stays_empty_is_an_error(tmp_path, monkeypatch):
    path = tmp_path / "token"
    path.write_text("")
    import time

    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    with pytest.raises(RuntimeError, match="is empty after 3 retries"):
        shared._read_token_with_retry(path, attempts=3)


def test_a_token_file_that_never_appears_is_an_error(tmp_path, monkeypatch):
    import time

    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    with pytest.raises(RuntimeError, match="is empty after 2 retries"):
        shared._read_token_with_retry(tmp_path / "missing", attempts=2)


# --- is a pid alive ------------------------------------------------------


@pytest.mark.parametrize(
    "failure,alive",
    [
        (PermissionError(errno.EPERM, "other user"), True),
        (ProcessLookupError(errno.ESRCH, "gone"), False),
        (OSError(errno.EINVAL, "odd"), False),
    ],
)
def test_pid_liveness_follows_the_signal_probe(monkeypatch, failure, alive):
    def probe(pid, signum):
        raise failure

    monkeypatch.setattr(shared.os, "kill", probe)
    assert shared.safe_pid_alive(4242) is alive


@pytest.mark.parametrize("pid", [0, -1])
def test_a_non_positive_pid_is_never_alive(pid):
    assert shared.safe_pid_alive(pid) is False


# --- what a pidfile's metadata must say ----------------------------------


def write_meta(path, content):
    path.write_text(content if isinstance(content, str) else json.dumps(content))
    return path


@pytest.mark.parametrize(
    "meta,host,port,expected",
    [
        pytest.param(None, None, None, True, id="no_endpoint_asked_means_no_check"),
        pytest.param(
            {"pid": 7, "host": "h", "port": 5}, "h", 5, True, id="everything_matches"
        ),
        pytest.param(
            {"pid": 7, "host": "h", "port": 5}, None, 5, True, id="host_not_asked"
        ),
        pytest.param(
            {"pid": 7, "host": "h", "port": 5}, "h", None, True, id="port_not_asked"
        ),
        pytest.param({"pid": 8, "host": "h", "port": 5}, "h", 5, False, id="other_pid"),
        pytest.param(
            {"pid": 7, "host": "h", "port": 6}, "h", 5, False, id="other_port"
        ),
        pytest.param(
            {"pid": 7, "host": "x", "port": 5}, "h", 5, False, id="other_host"
        ),
        pytest.param("not json", "h", 5, False, id="corrupt_json"),
        pytest.param("[7]", "h", 5, False, id="json_that_is_not_an_object"),
    ],
)
def test_pidfile_metadata_must_describe_the_endpoint_asked_about(
    tmp_path, meta, host, port, expected
):
    path = tmp_path / "pid.meta"
    if meta is not None:
        write_meta(path, meta)
    assert shared._pidfile_meta_matches(7, host, port, path) is expected


def test_missing_pidfile_metadata_cannot_vouch_for_an_endpoint(tmp_path):
    assert shared._pidfile_meta_matches(7, "h", 5, tmp_path / "absent") is False


# --- what a server command line must say ---------------------------------


@pytest.mark.parametrize(
    "cmdline,port,expected",
    [
        pytest.param(["server.py"], None, True, id="no_port_asked"),
        pytest.param(["server.py", "--port", "1234"], 1234, True, id="separate"),
        pytest.param(["server.py", "--port", "1234"], 4321, False, id="other_port"),
        pytest.param(["server.py", "--port=1234"], 1234, True, id="joined"),
        pytest.param(["server.py", "--port=1234"], 4321, False, id="joined_other"),
        pytest.param(["server.py", "--port", "abc"], 1234, False, id="not_a_number"),
        pytest.param(["server.py", "--port=abc"], 1234, False, id="joined_not_number"),
        pytest.param(
            ["server.py"], shared.DEFAULT_PORT, True, id="default_port_when_absent"
        ),
        pytest.param(["server.py"], 1234, False, id="other_port_when_absent"),
        pytest.param(
            ["server.py", "--port"], shared.DEFAULT_PORT, True, id="dangling_flag"
        ),
    ],
)
def test_the_port_a_server_was_started_with(cmdline, port, expected):
    assert shared._cmdline_port_matches(cmdline, port) is expected


@pytest.mark.parametrize(
    "cmdline,host,expected",
    [
        pytest.param(["server.py"], None, True, id="no_host_asked"),
        pytest.param(["server.py", "--host", "::1"], "::1", True, id="separate"),
        pytest.param(["server.py", "--host", "::1"], "0.0.0.0", False, id="other"),
        pytest.param(["server.py", "--host=::1"], "::1", True, id="joined"),
        pytest.param(["server.py", "--host=::1"], "0.0.0.0", False, id="joined_other"),
        pytest.param(["server.py"], "127.0.0.1", True, id="default_host_when_absent"),
        pytest.param(["server.py"], "::1", False, id="other_host_when_absent"),
    ],
)
def test_the_host_a_server_was_started_with(cmdline, host, expected):
    assert shared._cmdline_host_matches(cmdline, host) is expected


# --- identity checks without a process inspector -------------------------


@pytest.fixture
def own_server(tmp_data_dir):
    """A pidfile and metadata for this very process, as a server would write."""
    shared.secure_dir(tmp_data_dir)
    shared.write_server_identity(os.getpid(), "127.0.0.1", 5151)


def test_without_psutil_matching_metadata_is_trusted(own_server, monkeypatch):
    monkeypatch.setitem(sys.modules, "psutil", None)
    assert shared.verify_server_identity("127.0.0.1", 5151) is True


def test_without_psutil_and_without_metadata_an_endpoint_is_not_trusted(
    own_server, monkeypatch
):
    shared.pidfile_meta_path(5151).unlink()
    monkeypatch.setitem(sys.modules, "psutil", None)
    assert shared.verify_server_identity("127.0.0.1", 5151) is False


def test_without_psutil_an_unqualified_check_trusts_a_live_pidfile(
    tmp_data_dir, monkeypatch
):
    shared.secure_dir(tmp_data_dir)
    shared.pidfile_path().write_text(str(os.getpid()))
    monkeypatch.setitem(sys.modules, "psutil", None)
    assert shared.verify_server_identity() is True


@pytest.mark.parametrize(
    "failure",
    [psutil.NoSuchProcess(1), psutil.AccessDenied(1)],
    ids=lambda e: type(e).__name__,
)
def test_a_process_that_cannot_be_inspected_falls_back_to_the_metadata(
    own_server, monkeypatch, failure
):
    def process(pid):
        raise failure

    monkeypatch.setattr(psutil, "Process", process)
    assert shared.verify_server_identity("127.0.0.1", 5151) is True
    shared.pidfile_meta_path(5151).unlink()
    assert shared.verify_server_identity("127.0.0.1", 5151) is False


# --- naming a listener after its directory -------------------------------


@pytest.mark.parametrize(
    "cwd,expected",
    [
        ("/work/My Project", "my-project"),
        ("/work/___", ""),
        ("/", ""),
        ("/work/日本語", ""),
        ("/work/" + "a" * 50, "a" * 40),
    ],
)
def test_the_name_derived_from_a_directory(cwd, expected):
    assert shared.auto_name_from_cwd(cwd) == expected


# --- file helpers --------------------------------------------------------


def test_a_directory_that_cannot_be_created_is_reported_not_raised(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("")
    assert shared.secure_dir(blocker / "child") is False


def test_a_file_that_cannot_be_tightened_is_reported_not_raised(tmp_path):
    assert shared.secure_file(tmp_path / "absent") is False


# --- process tree --------------------------------------------------------


def fake_psutil(monkeypatch, tree, ppid):
    """`tree` maps pid -> (cmdline, parent pid); a cmdline or parent that is an
    exception instance is raised when asked for."""
    monkeypatch.setattr(shared.os, "getppid", lambda: ppid)

    class Process:
        def __init__(self, pid):
            self.pid = pid
            if pid not in tree:
                raise psutil.NoSuchProcess(pid)

        def cmdline(self):
            value = tree[self.pid][0]
            if isinstance(value, Exception):
                raise value
            return value

        def ppid(self):
            value = tree[self.pid][1]
            if isinstance(value, Exception):
                raise value
            return value

        def name(self):
            return tree[self.pid][2]

    fake = SimpleNamespace(
        Process=Process,
        NoSuchProcess=psutil.NoSuchProcess,
        AccessDenied=psutil.AccessDenied,
    )
    monkeypatch.setitem(sys.modules, "psutil", fake)


def test_the_tree_walk_stops_at_the_closest_agent(monkeypatch):
    fake_psutil(
        monkeypatch,
        {
            10: (["/bin/zsh"], 20),
            20: (["/usr/local/bin/claude"], 30),
            30: (["/usr/local/bin/codex"], 1),
        },
        ppid=10,
    )
    assert shared.find_agent_ancestor_pid() == 20


def test_an_ancestor_whose_command_cannot_be_read_is_walked_through(monkeypatch):
    fake_psutil(
        monkeypatch,
        {
            10: (psutil.AccessDenied(10), 20),
            20: ([], 30),
            30: (["/usr/local/bin/claude"], 1),
        },
        ppid=10,
    )
    assert shared.find_agent_ancestor_pid() == 30


def test_a_vanished_ancestor_ends_the_walk_without_an_agent(monkeypatch):
    fake_psutil(monkeypatch, {10: (["/bin/zsh"], 99)}, ppid=10)
    assert shared.find_agent_ancestor_pid() == -1


def test_an_ancestor_whose_parent_cannot_be_read_ends_the_walk(monkeypatch):
    fake_psutil(monkeypatch, {10: (["/bin/zsh"], psutil.AccessDenied(10))}, ppid=10)
    assert shared.find_agent_ancestor_pid() == -1


def test_the_walk_ends_at_init(monkeypatch):
    fake_psutil(
        monkeypatch, {10: (["/bin/zsh"], 1), 1: (["/sbin/launchd"], 0)}, ppid=10
    )
    assert shared.find_agent_ancestor_pid() == -1


def test_a_process_tree_that_loops_does_not_hang_the_walk(monkeypatch):
    fake_psutil(monkeypatch, {10: (["/bin/zsh"], 20), 20: (["/bin/sh"], 10)}, ppid=10)
    assert shared.find_agent_ancestor_pid() == -1


def test_without_psutil_there_is_no_agent_ancestor_and_no_tree_to_see(monkeypatch):
    monkeypatch.setitem(sys.modules, "psutil", None)
    assert shared.find_agent_ancestor_pid() == -1
    assert shared.can_see_process_tree() is False


def test_with_psutil_the_process_tree_can_be_seen():
    assert shared.can_see_process_tree() is True


@pytest.mark.parametrize(
    "cmd,expected",
    [
        pytest.param(["/usr/local/bin/claude", "--resume"], True, id="claude"),
        pytest.param(["/opt/codex-cli"], True, id="prefixed_name"),
        pytest.param(["/Users/me/.local/share/claude/versions/2/bin"], True, id="vers"),
        pytest.param(["/usr/bin/node", "/home/me/.claude/cli.js"], True, id="node_cc"),
        pytest.param(["/usr/bin/node", "/srv/kiro-cli/run.js"], True, id="node_kiro"),
        pytest.param(
            ["/usr/bin/node.exe", "/x/agent-code/run.js"], True, id="node_exe"
        ),
        pytest.param(
            ["/usr/bin/node", "/srv/webapp/server.js"], False, id="plain_node"
        ),
        pytest.param(["/usr/bin/python3", "/x/claude.py"], False, id="python"),
        pytest.param([], False, id="empty"),
    ],
)
def test_which_processes_look_like_an_agent(cmd, expected):
    exe = os.path.basename(cmd[0]).lower() if cmd else ""
    assert shared._looks_like_agent_process(exe, cmd) is expected


# --- the terminal around a listener --------------------------------------

UNKNOWN_CONTAINER = {
    "container_pid": None,
    "container_kind": "unknown",
    "container_title": "",
}


def test_the_terminal_holding_a_listener_is_found_up_the_tree(monkeypatch):
    fake_psutil(
        monkeypatch,
        {10: (["-zsh"], 20, "zsh"), 20: (["/Applications/iTerm2"], 1, "iTerm2")},
        ppid=10,
    )
    assert shared.detect_container_process(10) == {
        "container_pid": 20,
        "container_kind": "iterm",
        "container_title": "",
    }


def test_a_tree_without_a_known_container_has_none(monkeypatch):
    fake_psutil(
        monkeypatch,
        {10: (["-zsh"], 20, "zsh"), 20: (["/sbin/init"], 1, "init")},
        ppid=10,
    )
    assert shared.detect_container_process(10) == UNKNOWN_CONTAINER


def test_an_unreadable_process_ends_the_container_search(monkeypatch):
    fake_psutil(monkeypatch, {10: (["-zsh"], 99, "zsh")}, ppid=10)
    assert shared.detect_container_process(10) == UNKNOWN_CONTAINER


def test_a_looping_tree_ends_the_container_search(monkeypatch):
    fake_psutil(monkeypatch, {10: (["a"], 20, "a"), 20: (["b"], 10, "b")}, ppid=10)
    assert shared.detect_container_process(10) == UNKNOWN_CONTAINER


def test_without_psutil_the_container_is_unknown(monkeypatch):
    monkeypatch.setitem(sys.modules, "psutil", None)
    assert shared.detect_container_process(10) == UNKNOWN_CONTAINER


@pytest.mark.parametrize(
    "name,cmdline,kind",
    [
        ("iterm2", "", "iterm"),
        ("gnome-terminal-server", "", "terminal"),
        ("wezterm-gui", "", "terminal"),
        ("cursor helper", "", "cursor"),
        ("windsurf", "", "windsurf"),
        ("electron", "/applications/visual studio code", "vscode"),
        ("kiro", "", "kiro"),
        ("zsh", "-zsh", "unknown"),
    ],
)
def test_container_kinds(name, cmdline, kind):
    assert shared._container_kind(name, cmdline) == kind


# --- the key a listener is filed under -----------------------------------


@pytest.mark.parametrize(
    "override,expected",
    [("5150", 5150), ("not-a-number", 777), ("", 777)],
)
def test_the_listener_key_override_is_used_only_when_it_is_a_number(
    monkeypatch, override, expected
):
    monkeypatch.setenv("INTERAGENTS_PPID_OVERRIDE", override)
    monkeypatch.setattr(shared, "find_agent_ancestor_pid", lambda: -1)
    monkeypatch.setattr(shared.os, "getppid", lambda: 777)
    assert shared.resolve_listener_key() == expected


def test_an_agent_ancestor_is_the_key_when_there_is_no_override(monkeypatch):
    monkeypatch.delenv("INTERAGENTS_PPID_OVERRIDE", raising=False)
    monkeypatch.setattr(shared, "find_agent_ancestor_pid", lambda: 321)
    assert shared.resolve_listener_key() == 321


@pytest.mark.parametrize("key,expected", [("5150", 5150), ("1", None), ("0", None)])
def test_an_identity_is_read_only_from_a_key_that_is_nobodys_init(
    monkeypatch, key, expected
):
    monkeypatch.setenv("INTERAGENTS_PPID_OVERRIDE", key)
    assert shared.own_session_key() == expected


# --- log rotation --------------------------------------------------------


def test_rotating_a_log_that_does_not_exist_does_nothing(tmp_path):
    shared.rotate_log_if_needed(tmp_path / "messages.log", max_bytes=1, backups=2)
    assert list(tmp_path.iterdir()) == []


def test_a_log_exactly_at_the_limit_is_not_rotated(tmp_path):
    log = tmp_path / "messages.log"
    log.write_text("12345")
    shared.rotate_log_if_needed(log, max_bytes=5, backups=2)
    assert [p.name for p in tmp_path.iterdir()] == ["messages.log"]


def test_a_log_over_the_limit_moves_to_the_first_backup(tmp_path):
    log = tmp_path / "messages.log"
    log.write_text("123456")
    shared.rotate_log_if_needed(log, max_bytes=5, backups=2)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["messages.log.1"]
    assert (tmp_path / "messages.log.1").read_text() == "123456"
