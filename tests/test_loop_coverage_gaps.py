# SPDX-FileCopyrightText: 2026 EsperaLux
# SPDX-License-Identifier: MIT
"""Behaviour of the periodic drain loop that the happy path does not reach."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from bin import loop

from tests import script_entry

SCRIPT = Path(loop.__file__)
SKILL_DIR = SCRIPT.parent.parent


def _drain_returning(codes, calls):
    outcomes = iter(codes)

    def fake_drain(*, limit, mark_read):
        calls.append((limit, mark_read))
        return next(outcomes)

    return fake_drain


def test_a_clean_cycle_sleeps_the_interval_and_drains_again(monkeypatch):
    calls, naps = [], []
    monkeypatch.setattr(loop.drain, "drain", _drain_returning([0, 0, 7], calls))
    monkeypatch.setattr(loop, "time", SimpleNamespace(sleep=naps.append))

    code = loop.run_loop(interval_seconds=42.5, limit=9)

    assert code == 7, "the loop must hand back the failing cycle's code"
    assert calls == [(9, True)] * 3, "every cycle drains with the same limit"
    assert naps == [42.5, 42.5], "it sleeps between cycles, not after the last"


def test_a_failing_first_cycle_stops_without_sleeping(monkeypatch):
    calls, naps = [], []
    monkeypatch.setattr(loop.drain, "drain", _drain_returning([3], calls))
    monkeypatch.setattr(loop, "time", SimpleNamespace(sleep=naps.append))

    code = loop.run_loop(interval_seconds=5, limit=1)

    assert code == 3
    assert naps == []


def test_a_clean_once_cycle_returns_without_sleeping(monkeypatch):
    calls, naps = [], []
    monkeypatch.setattr(loop.drain, "drain", _drain_returning([0], calls))
    monkeypatch.setattr(loop, "time", SimpleNamespace(sleep=naps.append))

    assert loop.run_loop(interval_seconds=5, limit=1, once=True) == 0
    assert naps == []


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        ([], (120, 50, False)),
        (["--once"], (120, 50, True)),
        (["--interval-seconds", "30", "--limit", "7"], (30, 7, False)),
        (["--interval-seconds", "0", "--limit", "0"], (1, 1, False)),
        (["--interval-seconds", "-9", "--limit", "-4"], (1, 1, False)),
    ],
)
def test_the_command_line_sets_interval_limit_and_once(monkeypatch, argv, expected):
    seen = []
    monkeypatch.setattr(sys, "argv", ["loop", *argv])
    monkeypatch.setattr(
        loop,
        "run_loop",
        lambda *, interval_seconds, limit, once: (
            seen.append((interval_seconds, limit, once)) or 0
        ),
    )

    assert loop.main() == 0
    assert seen == [expected]


def test_run_as_a_script_exits_with_the_drain_code(monkeypatch):
    monkeypatch.setenv(script_entry.NO_REEXEC, "1")
    calls = []
    monkeypatch.setattr(loop.drain, "drain", _drain_returning([4], calls))

    code = script_entry.run_script(SCRIPT, ["--limit", "11"], monkeypatch)

    assert code == 4
    assert calls == [(11, True)]


def test_the_script_hands_over_to_the_runtime_venv(monkeypatch, tmp_path):
    python = script_entry.arm_reexec(monkeypatch, tmp_path)

    with pytest.raises(script_entry.Exec) as handed:
        script_entry.run_script(SCRIPT, ["--once"], monkeypatch)

    assert handed.value.program == str(python)
    assert handed.value.argv == [str(python), str(SCRIPT), "--once"]


def test_the_script_adds_the_skill_dir_to_sys_path_when_it_is_missing(monkeypatch):
    monkeypatch.setenv(script_entry.NO_REEXEC, "1")
    monkeypatch.setattr(loop.drain, "drain", _drain_returning([0], []))
    script_entry.without_skill_dir(monkeypatch, SKILL_DIR)

    script_entry.run_script(SCRIPT, ["--once"], monkeypatch)

    assert sys.path[0] == str(SKILL_DIR)
