# SPDX-FileCopyrightText: 2026 EsperaLux
# SPDX-License-Identifier: MIT
"""Draining the message log: matching, expiry, cursor and the stale-listener exit."""

from __future__ import annotations

import json
import stat
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from bin import drain, shared, storage

from tests import script_entry

SCRIPT = Path(drain.__file__)
ME = {"session_id": "luffy-new", "name": "luffy", "listener_pid": 0}
T0 = "2026-11-02T10:00:00+00:00"


@pytest.fixture
def listener(monkeypatch, tmp_data_dir):
    shared.secure_dir(shared.data_dir())
    monkeypatch.setattr(
        drain.discover, "find_listener_state_with_path", lambda: (ME, None)
    )
    return ME


def _log(*records) -> Path:
    path = shared.messages_log_path()
    lines = [r if isinstance(r, str) else json.dumps(r) for r in records]
    path.write_text("".join(f"{line}\n" for line in lines))
    return path


def _msg(msg_id, text="hi", **fields):
    return {
        "msg_id": msg_id,
        "from": "milk-1",
        "from_name": "milk",
        "from_label": "claude",
        "text": text,
        "kind": "direct",
        "to": "luffy",
        **fields,
    }


def _printed(capsys) -> list[str]:
    return capsys.readouterr().out.splitlines()


def _cursor() -> int:
    return int(drain._cursor_path(ME).read_text())


# -- who a log record is for -------------------------------------------------


@pytest.mark.parametrize(
    ("record", "expected"),
    [
        ({"from": "luffy-new", "kind": "broadcast"}, False),
        ({"from": "luffy-new", "to": "luffy"}, False),
        ({"to_session_id": "luffy-new", "to": "zoro"}, True),
        ({"to_session_id": "someone-else", "to": "luffy"}, False),
        ({"to_session_id": "someone-else", "kind": "broadcast"}, False),
        ({"kind": "broadcast"}, True),
        ({"kind": "direct", "to": "luffy"}, True),
        ({"kind": "direct", "to": "zoro"}, False),
        ({"kind": "direct"}, False),
    ],
)
def test_a_record_is_for_this_session_by_id_by_broadcast_or_by_name(record, expected):
    assert drain._message_matches_self(record, ME) is expected


def test_a_nameless_session_never_matches_a_record_with_no_recipient_name():
    nameless = {"session_id": "s", "name": ""}

    assert drain._message_matches_self({"kind": "direct", "to": ""}, nameless) is False
    assert drain._message_matches_self({"kind": "direct"}, nameless) is False


def test_a_direct_lapses_by_age_but_a_broadcast_never_does():
    cutoff = "2026-11-02T10:00:00+00:00"

    assert drain._lapsed({"kind": "direct", "ts": "2026-11-02T09:59:59+00:00"}, cutoff)
    assert not drain._lapsed({"kind": "direct", "ts": cutoff}, cutoff)
    assert not drain._lapsed(
        {"kind": "direct", "ts": "2026-11-02T10:00:01+00:00"}, cutoff
    )
    assert not drain._lapsed({"kind": "direct"}, cutoff), "no timestamp never lapses"
    assert not drain._lapsed({"kind": "direct", "ts": ""}, cutoff)
    assert not drain._lapsed(
        {"kind": "broadcast", "ts": "2000-01-01T00:00:00+00:00"}, cutoff
    )


# -- how a record is shown ----------------------------------------------------


def test_a_record_becomes_a_message_with_empty_defaults():
    assert drain._payload_from_record({}) == {
        "op": "msg",
        "msg_id": "",
        "from": "",
        "from_name": "",
        "from_label": "",
        "text": "",
    }


def test_a_sqlite_row_without_an_agent_has_an_empty_label():
    row = {
        "id": "m9",
        "from_session_id": "milk-1",
        "from_name": "milk",
        "from_agent": None,
        "text": "hello",
    }

    assert drain._payload_from_sqlite_row(row) == {
        "op": "msg",
        "msg_id": "m9",
        "from": "milk-1",
        "from_name": "milk",
        "from_label": "",
        "text": "hello",
    }


def test_a_line_names_the_sender_by_name_then_by_short_id_then_a_question_mark():
    base = {"msg_id": "m1", "text": "t"}

    named = drain._format_msg({**base, "from_name": "milk", "from": "abcdefghijkl"})
    by_id = drain._format_msg({**base, "from": "abcdefghijkl"})
    unknown = drain._format_msg(base)

    assert named == '[interagents msg=m1 from="milk"] t'
    assert by_id == '[interagents msg=m1 from="abcdefgh"] t'
    assert unknown == '[interagents msg=m1 from="?"] t'


def test_a_long_line_is_cut_and_announces_its_full_length():
    text = "x" * (shared.STDOUT_CAP + 100)
    msg = {"msg_id": "m1", "from_name": "milk", "from_label": "claude", "text": text}

    line = drain._format_msg(msg)

    assert line == (
        f'[interagents msg=m1 from="milk" "claude" truncated={len(text)}] '
        + "x" * shared.STDOUT_CAP
    )


def test_control_characters_never_reach_the_output():
    line = drain._format_msg(
        {"msg_id": "m1", "from_name": "milk", "text": "a\x1b[31mb\x07c"}
    )

    assert line == '[interagents msg=m1 from="milk"] abc'


# -- the cursor ---------------------------------------------------------------


def test_the_cursor_file_is_named_after_a_sanitised_session_id(tmp_data_dir):
    odd = {"session_id": "../a b/ü-1" + "z" * 100}

    path = drain._cursor_path(odd)

    assert path.parent == shared.clients_dir()
    assert path.name == "abü-1" + "z" * 59 + ".cursor"
    assert len(path.stem) == 64


def test_a_state_without_a_session_id_uses_the_unknown_cursor(tmp_data_dir):
    assert drain._cursor_path({}).name == "unknown.cursor"


@pytest.mark.parametrize(
    ("content", "expected"),
    [("42\n", 42), ("  7 ", 7), ("-5", 0), ("abc", 0), ("", 0), ("1.5", 0)],
)
def test_a_cursor_reads_as_a_non_negative_offset(tmp_path, content, expected):
    path = tmp_path / "x.cursor"
    path.write_text(content)

    assert drain._read_cursor(path) == expected


def test_a_missing_cursor_reads_as_zero(tmp_path):
    assert drain._read_cursor(tmp_path / "absent.cursor") == 0


def test_writing_a_cursor_creates_its_private_dir_and_leaves_no_temp(tmp_path):
    path = tmp_path / "clients" / "s.cursor"

    drain._write_cursor(path, 123)

    assert path.read_text() == "123\n"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert [p.name for p in path.parent.iterdir()] == ["s.cursor"]


# -- draining the log ---------------------------------------------------------


def test_only_records_for_this_session_are_printed_in_log_order(listener, capsys):
    _log(
        _msg("m1", "first"),
        _msg("m2", "for zoro", to="zoro"),
        _msg("m3", "mine", from_name="luffy", **{"from": "luffy-new"}),
        _msg("m4", "all hands", kind="broadcast", to=None),
        _msg("m5", "by id", to="zoro", to_session_id="luffy-new"),
    )

    assert drain.drain(limit=10) == 0

    assert _printed(capsys) == [
        '[interagents msg=m1 from="milk" "claude"] first',
        '[interagents msg=m4 from="milk" "claude"] all hands',
        '[interagents msg=m5 from="milk" "claude"] by id',
    ]


def test_without_a_log_nothing_is_printed_and_no_cursor_is_made(listener, capsys):
    assert drain.drain(limit=10) == 0

    assert capsys.readouterr().out == ""
    assert not drain._cursor_path(ME).exists()


def test_damaged_and_foreign_lines_are_skipped_not_fatal(listener, capsys):
    _log("{not json", "[1, 2]", "42", '"text"', _msg("m1", "survives"))

    assert drain.drain(limit=10) == 0

    assert _printed(capsys) == ['[interagents msg=m1 from="milk" "claude"] survives']


def test_a_second_drain_continues_after_the_first_ones_cursor(listener, capsys):
    path = _log(_msg("m1"), _msg("m2"))
    drain.drain(limit=10)
    capsys.readouterr()
    assert _cursor() == path.stat().st_size

    with open(path, "a") as f:
        f.write(json.dumps(_msg("m3")) + "\n")
    drain.drain(limit=10)

    assert _printed(capsys) == [
        '[interagents msg=m3 from="milk" "claude"] text'.replace("text", "hi")
    ]


def test_the_limit_stops_after_that_many_messages_and_the_cursor_stays_behind(
    listener, capsys
):
    path = _log(_msg("m1"), _msg("m2"), _msg("m3"))
    first_two = len(json.dumps(_msg("m1"))) + len(json.dumps(_msg("m2"))) + 2

    drain.drain(limit=2)

    assert [line.split()[1] for line in _printed(capsys)] == ["msg=m1", "msg=m2"]
    assert _cursor() == first_two
    assert first_two < path.stat().st_size
    drain.drain(limit=2)
    assert [line.split()[1] for line in _printed(capsys)] == ["msg=m3"]


def test_a_cursor_past_the_end_of_a_rotated_log_restarts_from_the_top(listener, capsys):
    path = _log(_msg("m1"))
    drain._write_cursor(drain._cursor_path(ME), path.stat().st_size + 500)

    drain.drain(limit=10)

    assert _printed(capsys) == ['[interagents msg=m1 from="milk" "claude"] hi']
    assert _cursor() == path.stat().st_size


def test_peeking_prints_without_moving_the_cursor(listener, capsys):
    _log(_msg("m1"))

    drain.drain(limit=10, mark_read=False)
    first = _printed(capsys)
    drain.drain(limit=10, mark_read=False)
    second = _printed(capsys)

    assert first == second == ['[interagents msg=m1 from="milk" "claude"] hi']
    assert not drain._cursor_path(ME).exists()


def test_a_direct_older_than_the_ttl_is_skipped_but_a_broadcast_is_not(
    listener, capsys, monkeypatch
):
    monkeypatch.setenv(shared.DIRECT_TTL_ENV, "60")
    now = datetime.now(tz=timezone.utc)
    stale = (now - timedelta(hours=2)).isoformat()
    fresh = (now - timedelta(seconds=5)).isoformat()
    _log(
        _msg("old", ts=stale),
        _msg("new", ts=fresh),
        _msg("bcast", kind="broadcast", to=None, ts=stale),
    )

    drain.drain(limit=10)

    assert [line.split()[1] for line in _printed(capsys)] == ["msg=new", "msg=bcast"]


# -- the listener itself ------------------------------------------------------


def test_without_a_listener_it_says_to_connect_first(monkeypatch, capsys):
    monkeypatch.setattr(
        drain.discover, "find_listener_state_with_path", lambda: (None, None)
    )

    assert drain.drain(limit=1) == 1

    captured = capsys.readouterr()
    assert captured.err == "not connected; run interagents connect first\n"
    assert captured.out == ""


def test_a_dead_listener_pid_cleans_up_its_state_and_reports_it(
    tmp_data_dir, monkeypatch, capsys
):
    shared.secure_dir(shared.clients_dir())
    path = shared.client_session_path(321)
    state = {"session_id": "s1", "nonce": "n1", "listener_pid": 4242}
    path.write_text(json.dumps(state))
    monkeypatch.setattr(
        drain.discover, "find_listener_state_with_path", lambda: (state, path)
    )
    seen = []
    monkeypatch.setattr(shared, "safe_pid_alive", lambda pid: seen.append(pid) or False)
    _log(_msg("m1"))

    assert drain.drain(limit=10) == 1

    captured = capsys.readouterr()
    assert captured.err == "not connected (stale state cleaned up)\n"
    assert captured.out == ""
    assert seen == [4242]
    assert not path.exists()


def test_a_live_listener_pid_is_drained_normally(listener, monkeypatch, capsys):
    state = {**ME, "listener_pid": 4242}
    monkeypatch.setattr(
        drain.discover, "find_listener_state_with_path", lambda: (state, None)
    )
    monkeypatch.setattr(shared, "safe_pid_alive", lambda pid: pid == 4242)
    _log(_msg("m1"))

    assert drain.drain(limit=10) == 0

    assert _printed(capsys) == ['[interagents msg=m1 from="milk" "claude"] hi']


# -- the database wins over the log ------------------------------------------


@pytest.fixture
def db(tmp_data_dir):
    store = storage.SqliteMessageStore.open()
    store.upsert_session(
        session_id="luffy-new",
        name="luffy",
        label="claude",
        cwd="/tmp",
        pid=1,
        connected_at=T0,
        last_seen_at=T0,
    )
    yield store
    store.close()


def _file_in_db(store, message_id):
    store.store_message(
        message_id=message_id,
        kind="direct",
        from_session_id="milk-1",
        from_name="milk",
        from_agent="claude",
        text=f"db {message_id}",
        created_at=datetime.now(tz=timezone.utc).isoformat(),
        recipients=["luffy-new"],
        to_session_id="luffy-new",
        to_name="luffy",
    )


def test_database_messages_move_the_log_cursor_to_the_end_so_the_log_does_not_repeat_them(
    listener, db, capsys
):
    path = _log(_msg("m1", "log copy"))
    _file_in_db(db, "d1")

    assert drain.drain(limit=10) == 0

    assert _printed(capsys) == ['[interagents msg=d1 from="milk" "claude"] db d1']
    assert _cursor() == path.stat().st_size
    drain.drain(limit=10)
    assert capsys.readouterr().out == ""


def test_database_messages_without_a_log_set_no_cursor(listener, db, capsys):
    _file_in_db(db, "d1")

    assert drain.drain(limit=10) == 0

    assert _printed(capsys) == ['[interagents msg=d1 from="milk" "claude"] db d1']
    assert not drain._cursor_path(ME).exists()


def test_peeking_database_messages_does_not_touch_the_cursor(listener, db, capsys):
    _log(_msg("m1"))
    _file_in_db(db, "d1")

    drain.drain(limit=10, mark_read=False)

    assert _printed(capsys) == ['[interagents msg=d1 from="milk" "claude"] db d1']
    assert not drain._cursor_path(ME).exists()


# -- the command line ---------------------------------------------------------


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        ([], (50, True)),
        (["--limit", "7"], (7, True)),
        (["--limit", "0"], (1, True)),
        (["--limit", "-3", "--peek"], (1, False)),
        (["--peek"], (50, False)),
    ],
)
def test_the_command_line_sets_the_limit_and_whether_to_advance(
    monkeypatch, argv, expected
):
    seen = []
    monkeypatch.setattr(sys, "argv", ["drain", *argv])
    monkeypatch.setattr(
        drain, "drain", lambda limit, mark_read: seen.append((limit, mark_read)) or 5
    )

    assert drain.main() == 5
    assert seen == [expected]


def test_run_as_a_script_exits_with_the_drain_code(listener, monkeypatch, capsys):
    monkeypatch.setenv(script_entry.NO_REEXEC, "1")
    _log(_msg("m1"))

    code = script_entry.run_script(SCRIPT, ["--peek"], monkeypatch)

    assert code == 0
    assert _printed(capsys) == ['[interagents msg=m1 from="milk" "claude"] hi']


def test_the_script_hands_over_to_the_runtime_venv(monkeypatch, tmp_path):
    python = script_entry.arm_reexec(monkeypatch, tmp_path)

    with pytest.raises(script_entry.Exec) as handed:
        script_entry.run_script(SCRIPT, ["--limit", "3"], monkeypatch)

    assert handed.value.argv == [str(python), str(SCRIPT), "--limit", "3"]


def test_the_script_adds_the_skill_dir_to_sys_path_when_it_is_missing(
    listener, monkeypatch
):
    monkeypatch.setenv(script_entry.NO_REEXEC, "1")
    script_entry.without_skill_dir(monkeypatch, SCRIPT.parent.parent)

    script_entry.run_script(SCRIPT, ["--peek"], monkeypatch)

    assert sys.path[0] == str(SCRIPT.parent.parent)


# -- the store, seen only through its port -------------------------------------


class FakeStore:
    def __init__(self, expired=0, rows=()):
        self.expired = expired
        self.rows = list(rows)
        self.calls: list[tuple[str, dict]] = []
        self.closed = False

    def expired_unnotified(self, **kw):
        self.calls.append(("expired_unnotified", kw))
        return self.expired

    def mark_expired_notified(self, **kw):
        self.calls.append(("mark_expired_notified", kw))

    def pending_inbox(self, **kw):
        self.calls.append(("pending_inbox", kw))
        return self.rows

    def mark_delivered(self, **kw):
        self.calls.append(("mark_delivered", kw))

    def close(self):
        self.closed = True


def _store(monkeypatch, store):
    monkeypatch.setattr(drain.bootstrap, "open_existing_store", lambda: store)
    return store


def test_an_unreachable_store_falls_back_to_the_log_and_says_why(
    listener, monkeypatch, capsys
):
    def broken():
        raise OSError("db locked")

    monkeypatch.setattr(drain.bootstrap, "open_existing_store", broken)
    _log(_msg("m1"))

    assert drain.drain(limit=10) == 0

    captured = capsys.readouterr()
    assert captured.err == (
        "interagents: message store unavailable, using the log: db locked\n"
    )
    assert captured.out == '[interagents msg=m1 from="milk" "claude"] hi\n'


def test_no_store_at_all_means_nothing_from_the_database(monkeypatch):
    _store(monkeypatch, None)

    assert drain._drain_sqlite(ME, 10, True) == 0


def test_expired_messages_are_announced_once_and_marked_as_told(monkeypatch, capsys):
    store = _store(monkeypatch, FakeStore(expired=3))

    assert drain._drain_sqlite(ME, 10, True) == 0

    assert capsys.readouterr().out == shared.expired_notice(3, "luffy") + "\n"
    [(_, asked), (marked, told), (pending, filter_)] = store.calls
    assert marked == "mark_expired_notified"
    assert told == {"name": "luffy", "now": asked["now"]}
    assert asked["name"] == "luffy"
    assert pending == "pending_inbox"
    assert filter_ == {
        "session_id": "luffy-new",
        "name": "luffy",
        "now": asked["now"],
        "limit": 10,
    }
    assert store.closed


def test_peeking_announces_expired_messages_without_marking_them(monkeypatch, capsys):
    store = _store(monkeypatch, FakeStore(expired=1))

    drain._drain_sqlite(ME, 10, False)

    assert shared.expired_notice(1, "luffy") in capsys.readouterr().out
    assert [name for name, _ in store.calls] == ["expired_unnotified", "pending_inbox"]


def test_a_nameless_session_does_not_ask_for_expired_messages(monkeypatch, capsys):
    store = _store(monkeypatch, FakeStore(expired=5))

    drain._drain_sqlite({"session_id": "s", "name": ""}, 10, True)

    assert capsys.readouterr().out == ""
    assert [name for name, _ in store.calls] == ["pending_inbox"]


def test_each_printed_row_is_marked_delivered_only_when_reading(monkeypatch, capsys):
    row = {
        "id": "d1",
        "from_session_id": "milk-1",
        "from_name": "milk",
        "from_agent": "claude",
        "text": "db one",
    }
    store = _store(monkeypatch, FakeStore(rows=[row]))

    assert drain._drain_sqlite(ME, 10, True) == 1

    assert (
        capsys.readouterr().out == '[interagents msg=d1 from="milk" "claude"] db one\n'
    )
    marked = [kw for name, kw in store.calls if name == "mark_delivered"]
    assert [(m["message_id"], m["session_id"]) for m in marked] == [("d1", "luffy-new")]
    assert drain._drain_sqlite(ME, 10, False) == 1
    assert len([c for c in store.calls if c[0] == "mark_delivered"]) == 1


def test_the_store_is_closed_even_when_reading_it_fails(monkeypatch):
    class Failing(FakeStore):
        def pending_inbox(self, **kw):
            raise RuntimeError("corrupt page")

    store = _store(monkeypatch, Failing())

    with pytest.raises(RuntimeError, match="corrupt page"):
        drain._drain_sqlite(ME, 10, True)

    assert store.closed
