# SPDX-FileCopyrightText: 2026 EsperaLux
# SPDX-License-Identifier: MIT
"""Hand an entry-point script over to the runtime venv.

Standard library only: it runs before any runtime dependency can be imported.
The venv lives at ``<data dir>/venv``, where the data dir follows the same rule
as ``shared.data_dir``: ``INTERAGENTS_DATA_DIR`` when set and not empty,
``~/.esperalux/interagents`` otherwise.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

DATA_DIR_ENV = "INTERAGENTS_DATA_DIR"
NO_REEXEC_ENV = "INTERAGENTS_NO_REEXEC"
# Set to the venv path just before the hand-over and consumed by the process
# that receives it, so it never reaches that process's children. Unlike the
# opt-out variable it is not inherited: a child launched with another
# interpreter still gets to move into the venv.
REEXECED_ENV = "INTERAGENTS_REEXECED"


def runtime_venv() -> Path:
    """Where the runtime venv lives for the current environment."""
    env = os.environ.get(DATA_DIR_ENV)
    data_dir = Path(env) if env else Path.home() / ".esperalux" / "interagents"
    return data_dir / "venv"


def reexec_into_runtime_venv() -> None:
    """Replace this process with the venv's interpreter, when that is due.

    Does nothing when the opt-out variable is set, when the venv has no
    interpreter, or when this process already runs inside the venv. The inside
    check reads ``sys.prefix``; if the venv's interpreter reports a different
    prefix, the hand-over mark left by the previous exec stops a second one
    (one stderr line says so) instead of looping forever.
    """
    venv = runtime_venv()
    python = venv / "bin" / "python"
    marked = os.environ.pop(REEXECED_ENV, None) == str(venv)
    if (
        os.environ.get(NO_REEXEC_ENV)
        or not python.is_file()
        or Path(sys.prefix).resolve() == venv.resolve()
    ):
        return
    if marked:
        print(
            f"interagents: already handed over to {venv} but sys.prefix is "
            f"{sys.prefix}; continuing without a second exec",
            file=sys.stderr,
        )
        return
    os.environ[REEXECED_ENV] = str(venv)
    try:
        os.execv(str(python), [str(python), *sys.argv])
    except OSError:
        os.environ.pop(REEXECED_ENV, None)
        raise
