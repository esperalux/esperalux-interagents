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


def runtime_venv() -> Path:
    """Where the runtime venv lives for the current environment."""
    env = os.environ.get(DATA_DIR_ENV)
    data_dir = Path(env) if env else Path.home() / ".esperalux" / "interagents"
    return data_dir / "venv"


def reexec_into_runtime_venv() -> None:
    """Replace this process with the venv's interpreter, when that is due.

    Does nothing when the opt-out variable is set, when the venv has no
    interpreter, or when this process already runs inside the venv (so the
    re-executed process never loops).
    """
    venv = runtime_venv()
    python = venv / "bin" / "python"
    if (
        not os.environ.get(NO_REEXEC_ENV)
        and python.is_file()
        and Path(sys.prefix).resolve() != venv.resolve()
    ):
        os.execv(str(python), [str(python), *sys.argv])
