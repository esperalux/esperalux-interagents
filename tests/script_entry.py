# SPDX-FileCopyrightText: 2026 EsperaLux
# SPDX-License-Identifier: MIT
"""Run a CLI script's top level the way `python script.py` does, in this process.

Importing a script as a module skips the three things only its top level does:
the hand-over to the runtime venv, the sys.path bootstrap and `__main__`. Here
they run for real, with the venv location pointed into a throwaway HOME and
`os.execv` replaced by a recorder so nothing is ever replaced or launched.
"""

from __future__ import annotations

import os
import runpy
import sys
from pathlib import Path

NO_REEXEC = "INTERAGENTS_NO_REEXEC"


class Exec(Exception):
    """`os.execv` was reached: what it would have launched."""

    def __init__(self, program: str, argv: list[str]):
        super().__init__(program)
        self.program = program
        self.argv = argv


def run_script(script: Path, argv: list[str], monkeypatch) -> int | None:
    """Exit code of `python <script> <argv>`; raises `Exec` if it would hand over."""
    monkeypatch.setattr(sys, "argv", [str(script), *argv])
    try:
        runpy.run_path(str(script), run_name="__main__")
    except SystemExit as done:
        return done.code


def install_runtime_venv(home: Path) -> Path:
    """A file where the runtime venv's interpreter would be; returns its path."""
    python = home / ".esperalux" / "interagents" / "venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text("")
    return python


def arm_reexec(monkeypatch, home: Path) -> Path:
    """Make the script believe a runtime venv exists and it is not running in it."""
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("INTERAGENTS_DATA_DIR", raising=False)
    monkeypatch.delenv(NO_REEXEC, raising=False)

    def record(program, args):
        raise Exec(program, list(args))

    monkeypatch.setattr(os, "execv", record)
    return install_runtime_venv(home)


def without_skill_dir(monkeypatch, skill_dir: Path) -> None:
    """Drop the skill dir from sys.path so the script's own bootstrap must add it."""
    kept = [p for p in sys.path if Path(p).resolve() != skill_dir.resolve()]
    monkeypatch.setattr(sys, "path", kept)
