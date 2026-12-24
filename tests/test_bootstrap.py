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


@pytest.fixture
def execs(monkeypatch):
    calls = []
    monkeypatch.delenv("INTERAGENTS_NO_REEXEC", raising=False)
    monkeypatch.setattr(os, "execv", lambda path, argv: calls.append((path, argv)))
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
    monkeypatch.delenv("INTERAGENTS_DATA_DIR")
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
        monkeypatch.delenv("INTERAGENTS_DATA_DIR")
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


def test_the_thirteen_entry_points_share_the_one_handover():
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
    ]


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
    env = {
        key: value
        for key, value in os.environ.items()
        if key != "INTERAGENTS_NO_REEXEC"
    }
    env.update(HOME=str(tmp_path / "home"), INTERAGENTS_DATA_DIR=str(data_dir))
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
