# SPDX-FileCopyrightText: 2026 EsperaLux
# SPDX-License-Identifier: MIT
"""State CLI: who the caller is, what each command asks of the store, how it fails."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from bin import state

from tests import script_entry

SCRIPT = Path(state.__file__)
NOW = "2026-06-01T12:00:00+00:00"


class Store:
    """Records what a command asks of the store; `outcome` is what it answers."""

    def __init__(self, **outcomes):
        self.outcomes = outcomes
        self.calls: list[tuple[str, dict]] = []
        self.closed = False

    def _call(self, name, kwargs):
        self.calls.append((name, kwargs))
        outcome = self.outcomes.get(name)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def get_message(self, **kw):
        return self._call("get_message", kw)

    def export_state(self, **kw):
        return self._call("export_state", kw)

    def inbox_for_name(self, **kw):
        return self._call("inbox_for_name", kw)

    def mark_read(self, **kw):
        return self._call("mark_read", kw)

    def mark_disposition(self, **kw):
        return self._call("mark_disposition", kw)

    def close(self):
        self.closed = True


@pytest.fixture
def clock(monkeypatch):
    monkeypatch.setattr(state, "_now", lambda: NOW)


@pytest.fixture
def listener(monkeypatch):
    monkeypatch.setattr(
        state.discover,
        "find_listener_state",
        lambda: {"session_id": "sess-9", "name": "nami"},
    )


def _open(monkeypatch, store, seen=None):
    def fake_open(**kwargs):
        if seen is not None:
            seen.append(kwargs)
        return store

    monkeypatch.setattr(state.bootstrap, "open_store", fake_open)
    return store


# -- who is asking ------------------------------------------------------------


def test_the_live_listener_is_who_is_asking(monkeypatch):
    monkeypatch.setattr(
        state.discover, "find_listener_state", lambda: {"session_id": "live"}
    )
    monkeypatch.setattr(
        state.identity, "current", lambda: pytest.fail("must not fall back")
    )

    assert state._listener_or_identity() == {"session_id": "live"}


def test_without_a_listener_the_remembered_identity_is_who_is_asking(monkeypatch):
    monkeypatch.setattr(state.discover, "find_listener_state", lambda: None)
    monkeypatch.setattr(
        state.identity,
        "current",
        lambda: SimpleNamespace(name="zoro", session_id="old-sess", label="x"),
    )

    assert state._listener_or_identity() == {"name": "zoro", "session_id": "old-sess"}


def test_with_neither_listener_nor_identity_nobody_is_asking(monkeypatch):
    monkeypatch.setattr(state.discover, "find_listener_state", lambda: None)
    monkeypatch.setattr(state.identity, "current", lambda: None)

    assert state._listener_or_identity() is None


def test_the_session_id_comes_from_the_listener(listener):
    assert state._session_id() == "sess-9"


def test_a_caller_that_is_not_connected_cannot_name_a_session(monkeypatch):
    monkeypatch.setattr(state, "_listener_or_identity", lambda: None)

    with pytest.raises(RuntimeError, match="not connected; run interagents connect"):
        state._session_id()


@pytest.mark.parametrize(
    "bad", [{}, {"session_id": ""}, {"session_id": 7}, {"session_id": None}]
)
def test_a_listener_state_without_a_usable_session_id_is_refused(monkeypatch, bad):
    monkeypatch.setattr(state, "_listener_or_identity", lambda: bad)

    with pytest.raises(RuntimeError, match="has no session_id"):
        state._session_id()


# -- the inbox name -----------------------------------------------------------


def test_an_explicit_name_wins_over_the_listeners(listener):
    assert state._inbox_name(SimpleNamespace(name="zoro")) == "zoro"


def test_without_a_name_the_listeners_is_used(listener):
    assert state._inbox_name(SimpleNamespace(name=None)) == "nami"


@pytest.mark.parametrize("who", [None, {}, {"name": ""}])
def test_no_name_anywhere_is_an_error_that_says_what_to_do(monkeypatch, who):
    monkeypatch.setattr(state, "_listener_or_identity", lambda: who)

    with pytest.raises(RuntimeError, match="no name: pass --name or connect first"):
        state._inbox_name(SimpleNamespace(name=""))


# -- commands -----------------------------------------------------------------


def test_a_message_is_printed_with_the_untrusted_banner_on_its_text(
    monkeypatch, capsys
):
    store = _open(
        monkeypatch, Store(get_message={"id": "m1", "text": "hola", "to": "é"})
    )

    assert state.main_from_args(["get-message", "m1"]) == 0

    printed = json.loads(capsys.readouterr().out)
    assert printed == {
        "id": "m1",
        "text": f"{state.UNTRUSTED_PREFIX}\n\nhola",
        "to": "é",
    }
    assert store.calls == [("get_message", {"message_id": "m1"})]
    assert store.closed


def test_a_message_is_printed_with_sorted_keys_and_real_unicode(monkeypatch, capsys):
    _open(monkeypatch, Store(get_message={"z": 1, "text": "ñ", "a": 2}))

    state.main_from_args(["get-message", "m1"])

    out = capsys.readouterr().out
    assert out.index('"a"') < out.index('"text"') < out.index('"z"')
    assert "ñ" in out


def test_an_unknown_message_fails_naming_it_and_still_closes_the_store(
    monkeypatch, capsys
):
    store = _open(monkeypatch, Store(get_message=None))

    assert state.main_from_args(["get-message", "nope"]) == 1

    captured = capsys.readouterr()
    assert captured.err == "message not found: nope\n"
    assert captured.out == ""
    assert store.closed


def test_export_passes_the_table_limit_and_text_choice_and_opens_even_when_off(
    monkeypatch, capsys
):
    opened = []
    store = _open(monkeypatch, Store(export_state={"b": 1, "a": [2]}), opened)

    code = state.main_from_args(
        ["export", "--table", "deliveries", "--limit", "5", "--include-text"]
    )

    assert code == 0
    assert opened == [{"force": True}]
    assert store.calls == [
        ("export_state", {"table": "deliveries", "limit": 5, "include_text": True})
    ]
    assert json.loads(capsys.readouterr().out) == {"a": [2], "b": 1}
    assert store.closed


def test_export_defaults_to_everything_redacted_up_to_a_thousand_rows(monkeypatch):
    store = _open(monkeypatch, Store(export_state={}))

    state.main_from_args(["export"])

    assert store.calls == [
        ("export_state", {"table": "all", "limit": 1000, "include_text": False})
    ]


def test_export_rejects_a_table_that_does_not_exist(capsys):
    with pytest.raises(SystemExit) as exited:
        state.main_from_args(["export", "--table", "secrets"])

    assert exited.value.code == 2
    assert "invalid choice: 'secrets'" in capsys.readouterr().err


def test_a_failing_export_still_closes_the_store(monkeypatch):
    store = _open(monkeypatch, Store(export_state=ValueError("disk")))

    with pytest.raises(ValueError, match="disk"):
        state.main_from_args(["export"])

    assert store.closed


def test_the_inbox_lists_rows_for_the_named_agent_as_json(monkeypatch, clock, capsys):
    rows = [{"id": "m1", "state": "accepted"}, {"id": "m2", "state": "read"}]
    store = _open(monkeypatch, Store(inbox_for_name=rows))

    assert state.main_from_args(["inbox", "--name", "zoro", "--limit", "7"]) == 0

    assert store.calls == [("inbox_for_name", {"name": "zoro", "now": NOW, "limit": 7})]
    assert json.loads(capsys.readouterr().out) == rows
    assert store.closed


def test_the_inbox_defaults_to_this_listeners_name_and_a_hundred_rows(
    monkeypatch, clock, listener, capsys
):
    store = _open(monkeypatch, Store(inbox_for_name=[]))

    assert state.main_from_args(["inbox"]) == 0

    assert store.calls == [
        ("inbox_for_name", {"name": "nami", "now": NOW, "limit": 100})
    ]
    assert capsys.readouterr().out == "[]\n"


def test_an_inbox_without_any_name_fails_before_touching_the_store(monkeypatch, capsys):
    monkeypatch.setattr(state, "_listener_or_identity", lambda: None)
    monkeypatch.setattr(
        state.bootstrap, "open_store", lambda **k: pytest.fail("must not open")
    )

    assert state.main_from_args(["inbox"]) == 1

    assert capsys.readouterr().err == "no name: pass --name or connect first\n"


def test_mark_read_records_the_session_and_time_and_confirms(
    monkeypatch, clock, listener, capsys
):
    store = _open(monkeypatch, Store(mark_read=True))

    assert state.main_from_args(["mark-read", "m1"]) == 0

    assert store.calls == [
        ("mark_read", {"message_id": "m1", "session_id": "sess-9", "read_at": NOW})
    ]
    assert capsys.readouterr().out == "marked read\n"
    assert store.closed


def test_mark_read_of_a_delivery_that_is_not_there_fails(
    monkeypatch, clock, listener, capsys
):
    store = _open(monkeypatch, Store(mark_read=False))

    assert state.main_from_args(["mark-read", "m1"]) == 1

    captured = capsys.readouterr()
    assert captured.err == "message delivery not found\n"
    assert captured.out == ""
    assert store.closed


def test_mark_read_while_disconnected_fails_and_closes_the_store(monkeypatch, capsys):
    monkeypatch.setattr(state, "_listener_or_identity", lambda: None)
    store = _open(monkeypatch, Store(mark_read=True))

    assert state.main_from_args(["mark-read", "m1"]) == 1

    assert capsys.readouterr().err == "not connected; run interagents connect first\n"
    assert store.calls == []
    assert store.closed


@pytest.mark.parametrize(
    ("argv", "disposition", "reply_id", "reason"),
    [
        (["mark-replied", "m1"], "replied", None, None),
        (["mark-replied", "m1", "--reply-message-id", "r9"], "replied", "r9", None),
        (["mark-skipped", "m1"], "skipped", None, None),
        (["mark-skipped", "m1", "--reason", "noise"], "skipped", None, "noise"),
        (["mark-failed", "m1"], "failed", None, None),
        (["mark-failed", "m1", "--reason", "boom"], "failed", None, "boom"),
    ],
)
def test_each_disposition_is_recorded_with_its_own_extras(
    monkeypatch, clock, listener, capsys, argv, disposition, reply_id, reason
):
    store = _open(monkeypatch, Store(mark_disposition=True))

    assert state.main_from_args(argv) == 0

    assert store.calls == [
        (
            "mark_disposition",
            {
                "message_id": "m1",
                "session_id": "sess-9",
                "disposition": disposition,
                "changed_at": NOW,
                "reply_message_id": reply_id,
                "failure_reason": reason,
            },
        )
    ]
    assert capsys.readouterr().out == f"marked {disposition}\n"
    assert store.closed


def test_a_disposition_on_a_delivery_that_is_not_there_fails(
    monkeypatch, clock, listener, capsys
):
    store = _open(monkeypatch, Store(mark_disposition=False))

    assert state.main_from_args(["mark-skipped", "m1"]) == 1

    captured = capsys.readouterr()
    assert captured.err == "message delivery not found\n"
    assert captured.out == ""
    assert store.closed


def test_a_command_that_fails_with_a_runtime_error_reports_it_and_exits_1(
    monkeypatch, capsys
):
    def refuse(**kwargs):
        raise RuntimeError("persistence disabled")

    monkeypatch.setattr(state.bootstrap, "open_store", refuse)

    assert state.main_from_args(["get-message", "m1"]) == 1

    assert capsys.readouterr().err == "persistence disabled\n"


def test_a_missing_subcommand_is_a_usage_error():
    with pytest.raises(SystemExit) as exited:
        state.main_from_args([])

    assert exited.value.code == 2


def test_a_subcommand_the_dispatcher_does_not_know_exits_2(monkeypatch):
    """Defensive fallback: argparse's required subparsers normally rule this out."""
    monkeypatch.setattr(
        argparse.ArgumentParser,
        "parse_args",
        lambda self, argv=None: argparse.Namespace(cmd="surprise"),
    )

    assert state.main_from_args([]) == 2


def test_main_reads_the_process_arguments(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["state", "inbox", "--name", "zoro"])
    _open(monkeypatch, Store(inbox_for_name=[]))

    assert state.main() == 0
    assert capsys.readouterr().out == "[]\n"


# -- entry points -------------------------------------------------------------


def test_run_as_a_script_exits_with_the_command_result(monkeypatch, capsys):
    monkeypatch.setenv(script_entry.NO_REEXEC, "1")
    _open(monkeypatch, Store(get_message=None))

    code = script_entry.run_script(SCRIPT, ["get-message", "zz"], monkeypatch)

    assert code == 1
    assert capsys.readouterr().err == "message not found: zz\n"


def test_the_script_hands_over_to_the_runtime_venv(monkeypatch, tmp_path):
    python = script_entry.arm_reexec(monkeypatch, tmp_path)

    with pytest.raises(script_entry.Exec) as handed:
        script_entry.run_script(SCRIPT, ["inbox"], monkeypatch)

    assert handed.value.argv == [str(python), str(SCRIPT), "inbox"]


def test_the_script_adds_the_skill_dir_to_sys_path_when_it_is_missing(monkeypatch):
    monkeypatch.setenv(script_entry.NO_REEXEC, "1")
    _open(monkeypatch, Store(get_message=None))
    script_entry.without_skill_dir(monkeypatch, SCRIPT.parent.parent)

    script_entry.run_script(SCRIPT, ["get-message", "zz"], monkeypatch)

    assert sys.path[0] == str(SCRIPT.parent.parent)
