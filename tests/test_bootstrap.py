# SPDX-FileCopyrightText: 2026 EsperaLux
# SPDX-License-Identifier: MIT
"""Which runtime venv an entry-point script hands over to, and when."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from bin import _bootstrap, shared

BIN_DIR = Path(_bootstrap.__file__).resolve().parent
BUNDLE_BIN = (
    BIN_DIR.parents[2]
    / "plugins"
    / "interagents-codex"
    / "skills"
    / "interagents"
    / "bin"
)
MONITOR = BIN_DIR.parents[2] / "adapters" / "codex" / "monitor.py"
ENTRY_POINTS = sorted(
    path.name
    for path in BIN_DIR.glob("*.py")
    if "_bootstrap.reexec_into_runtime_venv()" in path.read_text()
)
HANDED_OVER = "handed over to the runtime venv:"


def install_python(venv: Path, body: str = "") -> Path:
    python = venv / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text(body)
    return python


class Execs(list):
    """What `os.execv` was asked to launch, and the hand-over mark it carried."""

    def __init__(self):
        super().__init__()
        self.marks = []


@pytest.fixture
def execs(monkeypatch):
    calls = Execs()

    def record(path, argv):
        calls.append((path, argv))
        calls.marks.append(os.environ.pop("INTERAGENTS_REEXECED", None))

    monkeypatch.delenv("INTERAGENTS_NO_REEXEC", raising=False)
    monkeypatch.delenv("INTERAGENTS_REEXECED", raising=False)
    monkeypatch.setattr(os, "execv", record)
    monkeypatch.setattr(sys, "argv", ["script.py", "--flag"])
    return calls


def test_the_venv_sits_under_the_data_dir_when_the_variable_is_set(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("INTERAGENTS_DATA_DIR", str(tmp_path / "data"))
    assert _bootstrap.runtime_venv() == tmp_path / "data" / "venv"


def test_the_venv_sits_under_the_default_data_dir_without_the_variable(
    monkeypatch, tmp_path
):
    monkeypatch.delenv("INTERAGENTS_DATA_DIR", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    assert _bootstrap.runtime_venv() == tmp_path / ".esperalux" / "interagents" / "venv"


def test_an_empty_variable_falls_back_to_the_default_data_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("INTERAGENTS_DATA_DIR", "")
    monkeypatch.setenv("HOME", str(tmp_path))
    assert _bootstrap.runtime_venv() == tmp_path / ".esperalux" / "interagents" / "venv"


@pytest.mark.parametrize("variable", [None, "", "custom"])
def test_the_venv_follows_the_same_data_dir_as_the_shared_helpers(
    monkeypatch, tmp_path, variable
):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    if variable is None:
        monkeypatch.delenv("INTERAGENTS_DATA_DIR", raising=False)
    else:
        monkeypatch.setenv(
            "INTERAGENTS_DATA_DIR", str(tmp_path / variable) if variable else ""
        )
    assert _bootstrap.runtime_venv() == shared.data_dir() / "venv"


def test_the_process_is_replaced_by_the_interpreter_of_the_venv(
    execs, monkeypatch, tmp_path
):
    monkeypatch.setenv("INTERAGENTS_DATA_DIR", str(tmp_path))
    python = install_python(tmp_path / "venv")
    _bootstrap.reexec_into_runtime_venv()
    assert execs == [(str(python), [str(python), "script.py", "--flag"])]


def test_nothing_happens_when_the_venv_has_no_interpreter(execs, monkeypatch, tmp_path):
    monkeypatch.setenv("INTERAGENTS_DATA_DIR", str(tmp_path))
    _bootstrap.reexec_into_runtime_venv()
    assert execs == []


def test_a_venv_in_the_default_location_is_ignored_when_the_data_dir_moved(
    execs, monkeypatch, tmp_path
):
    install_python(tmp_path / "home" / ".esperalux" / "interagents" / "venv")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("INTERAGENTS_DATA_DIR", str(tmp_path / "elsewhere"))
    _bootstrap.reexec_into_runtime_venv()
    assert execs == []


def test_no_second_exec_happens_once_inside_the_venv(execs, monkeypatch, tmp_path):
    monkeypatch.setenv("INTERAGENTS_DATA_DIR", str(tmp_path))
    install_python(tmp_path / "venv")
    monkeypatch.setattr(sys, "prefix", str(tmp_path / "venv"))
    _bootstrap.reexec_into_runtime_venv()
    assert execs == []


def test_the_opt_out_variable_keeps_the_process_where_it_is(
    execs, monkeypatch, tmp_path
):
    monkeypatch.setenv("INTERAGENTS_DATA_DIR", str(tmp_path))
    install_python(tmp_path / "venv")
    monkeypatch.setenv("INTERAGENTS_NO_REEXEC", "1")
    _bootstrap.reexec_into_runtime_venv()
    assert execs == []


def test_the_exec_carries_a_mark_with_the_venv_it_goes_to(execs, monkeypatch, tmp_path):
    monkeypatch.setenv("INTERAGENTS_DATA_DIR", str(tmp_path))
    install_python(tmp_path / "venv")
    _bootstrap.reexec_into_runtime_venv()
    assert execs.marks == [str(tmp_path / "venv")]


def test_a_foreign_prefix_gets_one_exec_and_never_a_second(
    execs, monkeypatch, tmp_path, capsys
):
    monkeypatch.setenv("INTERAGENTS_DATA_DIR", str(tmp_path))
    install_python(tmp_path / "venv")
    monkeypatch.setenv("INTERAGENTS_REEXECED", str(tmp_path / "venv"))
    _bootstrap.reexec_into_runtime_venv()
    assert (execs, capsys.readouterr().err.splitlines()) == (
        [],
        [
            f"interagents: already handed over to {tmp_path / 'venv'} but "
            f"sys.prefix is {sys.prefix}; continuing without a second exec"
        ],
    )


def test_the_mark_is_consumed_so_it_never_reaches_children(
    execs, monkeypatch, tmp_path
):
    monkeypatch.setenv("INTERAGENTS_DATA_DIR", str(tmp_path))
    install_python(tmp_path / "venv")
    monkeypatch.setenv("INTERAGENTS_REEXECED", str(tmp_path / "venv"))
    _bootstrap.reexec_into_runtime_venv()
    assert "INTERAGENTS_REEXECED" not in os.environ


@pytest.mark.parametrize("reason", ["opt-out", "no interpreter", "inside the venv"])
def test_the_mark_is_consumed_even_when_nothing_is_to_be_done(
    execs, monkeypatch, tmp_path, reason
):
    monkeypatch.setenv("INTERAGENTS_DATA_DIR", str(tmp_path))
    if reason != "no interpreter":
        install_python(tmp_path / "venv")
    if reason == "opt-out":
        monkeypatch.setenv("INTERAGENTS_NO_REEXEC", "1")
    if reason == "inside the venv":
        monkeypatch.setattr(sys, "prefix", str(tmp_path / "venv"))
    monkeypatch.setenv("INTERAGENTS_REEXECED", str(tmp_path / "venv"))
    _bootstrap.reexec_into_runtime_venv()
    assert ("INTERAGENTS_REEXECED" in os.environ, execs) == (False, [])


def test_a_mark_for_another_venv_does_not_stop_the_hand_over(
    execs, monkeypatch, tmp_path
):
    monkeypatch.setenv("INTERAGENTS_DATA_DIR", str(tmp_path))
    python = install_python(tmp_path / "venv")
    monkeypatch.setenv("INTERAGENTS_REEXECED", str(tmp_path / "old" / "venv"))
    _bootstrap.reexec_into_runtime_venv()
    assert execs == [(str(python), [str(python), "script.py", "--flag"])]


def test_a_failed_exec_leaves_no_mark_behind(monkeypatch, tmp_path):
    def refuse(path, argv):
        raise OSError("not executable")

    monkeypatch.setenv("INTERAGENTS_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("INTERAGENTS_NO_REEXEC", raising=False)
    monkeypatch.delenv("INTERAGENTS_REEXECED", raising=False)
    install_python(tmp_path / "venv")
    monkeypatch.setattr(os, "execv", refuse)
    with pytest.raises(OSError, match="not executable"):
        _bootstrap.reexec_into_runtime_venv()
    assert "INTERAGENTS_REEXECED" not in os.environ


def test_the_fourteen_entry_points_share_the_one_handover():
    assert ENTRY_POINTS == [
        "client.py",
        "decisions.py",
        "disconnect.py",
        "drain.py",
        "events.py",
        "hook.py",
        "list.py",
        "loop.py",
        "mcp_stdio.py",
        "rescues.py",
        "send.py",
        "server.py",
        "state.py",
        "watchdog.py",
    ]


def clean_env(tmp_path, data_dir):
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in ("INTERAGENTS_NO_REEXEC", "INTERAGENTS_REEXECED")
    }
    env.update(HOME=str(tmp_path / "home"), INTERAGENTS_DATA_DIR=str(data_dir))
    return env


@pytest.mark.slow
@pytest.mark.parametrize("script", ENTRY_POINTS)
def test_every_entry_point_hands_over_to_the_venv_of_the_data_dir_from_any_cwd(
    script, tmp_path
):
    data_dir = tmp_path / "data"
    python = install_python(
        data_dir / "venv", f'#!/bin/sh\necho "{HANDED_OVER} $0 $1"\n'
    )
    python.chmod(python.stat().st_mode | stat.S_IXUSR)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    env = clean_env(tmp_path, data_dir)
    script_path = BIN_DIR / script
    done = subprocess.run(
        [sys.executable, str(script_path), "--port", "1"],
        cwd=elsewhere,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.stdout.strip() == f"{HANDED_OVER} {python} {script_path}", done.stderr


@pytest.mark.slow
@pytest.mark.parametrize("script", ENTRY_POINTS)
def test_an_entry_point_launched_through_the_codex_bundle_link_hands_over_too(
    script, tmp_path
):
    data_dir = tmp_path / "data"
    python = install_python(
        data_dir / "venv", f'#!/bin/sh\necho "{HANDED_OVER} $0 $1"\n'
    )
    python.chmod(python.stat().st_mode | stat.S_IXUSR)
    script_path = BUNDLE_BIN / script
    done = subprocess.run(
        [sys.executable, str(script_path), "--port", "1"],
        cwd=tmp_path,
        env=clean_env(tmp_path, data_dir),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.stdout.strip() == f"{HANDED_OVER} {python} {script_path}", done.stderr


CHAIN_ENTRY = """\
import os, subprocess, sys
sys.path.insert(0, {skill_dir!r})
from bin import _bootstrap
_bootstrap.reexec_into_runtime_venv()
child = subprocess.run(
    [sys.executable, "-c", "import os; print(os.environ.get('INTERAGENTS_REEXECED'))"],
    capture_output=True, text=True, check=True,
)
print("ran", os.environ.get("INTERAGENTS_REEXECED"), child.stdout.strip())
"""


@pytest.mark.slow
def test_an_interpreter_whose_prefix_is_not_the_venv_is_handed_over_exactly_once(
    tmp_path,
):
    data_dir = tmp_path / "data"
    counter = tmp_path / "execs"
    install_python(
        data_dir / "venv",
        f'#!/bin/sh\necho x >> "{counter}"\nexec "{sys.executable}" "$@"\n',
    ).chmod(0o700)
    entry = tmp_path / "entry.py"
    entry.write_text(CHAIN_ENTRY.format(skill_dir=str(BIN_DIR.parent)))
    done = subprocess.run(
        [sys.executable, str(entry)],
        cwd=tmp_path,
        env=clean_env(tmp_path, data_dir),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert (
        done.stdout.strip(),
        counter.read_text().splitlines(),
        "continuing without a second exec" in done.stderr,
    ) == ("ran None None", ["x"], True), done.stderr


def fake_venv_python(data_dir):
    python = install_python(
        data_dir / "venv", f'#!/bin/sh\necho "{HANDED_OVER} $0 $1"\n'
    )
    python.chmod(python.stat().st_mode | stat.S_IXUSR)
    return python


@pytest.mark.slow
def test_the_codex_monitor_hands_over_to_the_venv_of_the_data_dir_from_any_cwd(
    tmp_path,
):
    data_dir = tmp_path / "data"
    python = fake_venv_python(data_dir)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    done = subprocess.run(
        [sys.executable, str(MONITOR), "--cwd", str(elsewhere)],
        cwd=elsewhere,
        env=clean_env(tmp_path, data_dir),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.stdout.strip() == f"{HANDED_OVER} {python} {MONITOR}", done.stderr


@pytest.mark.slow
@pytest.mark.parametrize("script_path", [BIN_DIR / "watchdog.py", MONITOR], ids=str)
def test_a_launchd_style_start_hands_over_from_the_default_data_dir(
    script_path, tmp_path
):
    home = tmp_path / "home"
    python = fake_venv_python(home / ".esperalux" / "interagents")
    done = subprocess.run(
        [sys._base_executable, str(script_path), "--port", "1"],
        cwd=tmp_path,
        env={"HOME": str(home), "PATH": "/usr/bin:/bin:/usr/sbin:/sbin"},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.stdout.strip() == f"{HANDED_OVER} {python} {script_path}", done.stderr


@pytest.mark.slow
def test_importing_the_watchdog_leaves_the_process_where_it_is(tmp_path):
    data_dir = tmp_path / "data"
    fake_venv_python(data_dir)
    done = subprocess.run(
        [
            sys.executable,
            "-c",
            f"import sys; sys.path.insert(0, {str(BIN_DIR.parent)!r}); "
            "import bin.watchdog; print('imported')",
        ],
        cwd=tmp_path,
        env=clean_env(tmp_path, data_dir),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert (done.stdout.strip(), done.returncode) == ("imported", 0), done.stderr
