# SPDX-FileCopyrightText: 2026 EsperaLux
# SPDX-License-Identifier: MIT
"""Auto-start toggle: lookup fallbacks, malformed manifests and failed writes."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

import pytest
from bin import auto_start

from tests import script_entry

SCRIPT = Path(auto_start.__file__)
ENTRY = {"name": "interagents-client", "when": auto_start.LAZY, "command": "run"}


def _plugin(root: Path, monitors) -> Path:
    path = root / "monitors" / "monitors.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(monitors))
    return path


@pytest.fixture
def plugin_root(tmp_path, monkeypatch):
    root = tmp_path / "plugin"
    _plugin(root, [dict(ENTRY)])
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(root))
    return root


def test_the_env_root_is_used_when_it_holds_the_manifest(plugin_root):
    assert auto_start._resolve_monitors_path() == plugin_root / "monitors/monitors.json"


def test_an_env_root_without_a_manifest_falls_back_to_the_script_location(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(tmp_path / "empty"))
    sibling = tmp_path / "install"
    manifest = _plugin(sibling, [dict(ENTRY)])
    fake_script = sibling / "skills" / "interagents" / "bin" / "auto_start.py"
    monkeypatch.setattr(auto_start, "__file__", str(fake_script))

    assert auto_start._resolve_monitors_path() == manifest


def test_no_manifest_anywhere_exits_2_naming_every_place_searched(
    tmp_path, monkeypatch, capsys
):
    env_root = tmp_path / "env-root"
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(env_root))
    fake_script = tmp_path / "a" / "b" / "c" / "d" / "auto_start.py"
    monkeypatch.setattr(auto_start, "__file__", str(fake_script))

    with pytest.raises(SystemExit) as exited:
        auto_start._resolve_monitors_path()

    err = capsys.readouterr().err
    assert exited.value.code == 2
    assert str(env_root / "monitors" / "monitors.json") in err
    assert str(tmp_path / "a" / "monitors" / "monitors.json") in err


def test_without_an_env_root_only_the_script_location_is_searched(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    fake_script = tmp_path / "a" / "b" / "c" / "d" / "auto_start.py"
    monkeypatch.setattr(auto_start, "__file__", str(fake_script))

    with pytest.raises(SystemExit):
        auto_start._resolve_monitors_path()

    searched = capsys.readouterr().err
    assert searched.endswith(
        f"Searched: {[str(tmp_path / 'a' / 'monitors' / 'monitors.json')]}\n"
    )


@pytest.mark.parametrize("payload", [{"name": "interagents-client"}, "text", 7, None])
def test_a_manifest_that_is_not_a_list_is_rejected(tmp_path, capsys, payload):
    path = tmp_path / "monitors.json"
    path.write_text(json.dumps(payload))

    with pytest.raises(SystemExit) as exited:
        auto_start._load(path)

    assert exited.value.code == 2
    assert "must be a JSON list" in capsys.readouterr().err


def test_a_list_manifest_is_returned_as_is(tmp_path):
    path = tmp_path / "monitors.json"
    path.write_text(json.dumps([{"name": "x"}]))

    assert auto_start._load(path) == [{"name": "x"}]


def test_the_entry_is_found_past_entries_that_are_not_ours_or_not_objects():
    ours = {"name": "interagents-client", "when": "always"}
    monitors = ["stray", 3, None, {"name": "other"}, {"no": "name"}, ours]

    assert auto_start._find_entry(monitors) is ours


def test_a_manifest_without_our_monitor_exits_2_naming_it(capsys):
    with pytest.raises(SystemExit) as exited:
        auto_start._find_entry(["stray", {"name": "other"}])

    assert exited.value.code == 2
    assert "'interagents-client'" in capsys.readouterr().err


def test_an_atomic_write_replaces_the_file_and_leaves_no_temp_behind(tmp_path):
    path = tmp_path / "monitors.json"
    path.write_text("old")

    auto_start._atomic_write(path, "new")

    assert path.read_text() == "new"
    assert [p.name for p in tmp_path.iterdir()] == ["monitors.json"]


def test_a_failed_replace_keeps_the_old_file_removes_the_temp_and_raises(
    tmp_path, monkeypatch
):
    path = tmp_path / "monitors.json"
    path.write_text("old")

    def refuse(src, dst):
        raise PermissionError("replace refused")

    monkeypatch.setattr(os, "replace", refuse)

    with pytest.raises(PermissionError, match="replace refused"):
        auto_start._atomic_write(path, "new")

    assert path.read_text() == "old"
    assert [p.name for p in tmp_path.iterdir()] == ["monitors.json"]


def test_a_temp_that_cannot_be_removed_does_not_hide_the_write_failure(
    tmp_path, monkeypatch
):
    path = tmp_path / "monitors.json"
    path.write_text("old")

    def refuse_replace(src, dst):
        raise PermissionError("replace refused")

    def refuse_unlink(target):
        raise FileNotFoundError("already gone")

    monkeypatch.setattr(os, "replace", refuse_replace)
    monkeypatch.setattr(os, "unlink", refuse_unlink)

    with pytest.raises(PermissionError, match="replace refused"):
        auto_start._atomic_write(path, "new")

    assert path.read_text() == "old"


@pytest.mark.parametrize(
    ("when", "label"),
    [
        ("always", "ON  (auto-start at every session)"),
        (auto_start.LAZY, "OFF (lazy: starts on first /interagents invocation)"),
        ("on-skill-invoke:other", "CUSTOM (on-skill-invoke:other)"),
    ],
)
def test_status_labels_the_current_mode(plugin_root, capsys, when, label):
    _plugin_entry(plugin_root, when)

    assert auto_start.cmd_status() == 0

    out = capsys.readouterr().out.splitlines()
    assert out == [
        f"auto-start: {label}",
        f"  when: {when}",
        f"  file: {plugin_root / 'monitors' / 'monitors.json'}",
    ]


def test_status_without_a_when_field_reports_the_default_always(plugin_root, capsys):
    path = plugin_root / "monitors" / "monitors.json"
    path.write_text(json.dumps([{"name": "interagents-client"}]))

    auto_start.cmd_status()

    assert "  when: always" in capsys.readouterr().out


def _plugin_entry(root: Path, when: str) -> None:
    path = root / "monitors" / "monitors.json"
    path.write_text(json.dumps([{**ENTRY, "when": when}]))


def test_set_changes_only_the_when_field_and_says_how_to_reload(plugin_root, capsys):
    other = {"name": "unrelated", "when": "always"}
    path = plugin_root / "monitors" / "monitors.json"
    path.write_text(json.dumps([other, dict(ENTRY)]))

    assert auto_start.cmd_set(auto_start.ALWAYS) == 0

    assert json.loads(path.read_text()) == [other, {**ENTRY, "when": "always"}]
    assert path.read_text().endswith("]\n")
    out = capsys.readouterr().out
    assert f"auto-start: {auto_start.LAZY!r} -> 'always'" in out
    assert "/reload-plugins" in out


def test_set_to_the_current_value_writes_nothing(plugin_root, monkeypatch, capsys):
    monkeypatch.setattr(
        auto_start, "_atomic_write", lambda *a: pytest.fail("must not write")
    )

    assert auto_start.cmd_set(auto_start.LAZY) == 0

    assert "already 'on-skill-invoke:interagents'; no change" in capsys.readouterr().out


def test_set_treats_a_missing_when_as_always(plugin_root, capsys):
    path = plugin_root / "monitors" / "monitors.json"
    path.write_text(json.dumps([{"name": "interagents-client"}]))

    auto_start.cmd_set(auto_start.ALWAYS)

    assert "already 'always'" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("flag", "stored", "start"),
    [
        ("--on", "always", auto_start.LAZY),
        ("--off", auto_start.LAZY, "always"),
    ],
)
def test_main_flags_select_the_mode_to_store(plugin_root, flag, stored, start):
    _plugin_entry(plugin_root, start)

    assert auto_start.main([flag]) == 0

    path = plugin_root / "monitors" / "monitors.json"
    assert json.loads(path.read_text())[0]["when"] == stored


def test_main_status_prints_and_succeeds(plugin_root, capsys):
    assert auto_start.main(["--status"]) == 0
    assert capsys.readouterr().out.startswith("auto-start: OFF")


@pytest.mark.parametrize("argv", [[], ["--on", "--off"], ["--status", "--on"]])
def test_main_rejects_missing_or_conflicting_flags(plugin_root, argv):
    with pytest.raises(SystemExit) as exited:
        auto_start.main(argv)

    assert exited.value.code == 2


def test_run_as_a_script_exits_with_the_command_result(plugin_root, monkeypatch):
    code = script_entry.run_script(SCRIPT, ["--on"], monkeypatch)

    assert code == 0
    path = plugin_root / "monitors" / "monitors.json"
    assert json.loads(path.read_text())[0]["when"] == "always"


def test_main_refuses_with_2_when_the_parser_selects_no_mode(plugin_root, monkeypatch):
    """Defensive fallback: argparse's required group normally rules this out."""
    nothing = argparse.Namespace(status=False, on=False, off=False)
    monkeypatch.setattr(
        argparse.ArgumentParser, "parse_args", lambda self, argv=None: nothing
    )

    assert auto_start.main([]) == 2
    path = plugin_root / "monitors" / "monitors.json"
    assert json.loads(path.read_text()) == [ENTRY], "nothing may be rewritten"
