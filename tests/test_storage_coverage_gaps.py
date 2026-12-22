# SPDX-FileCopyrightText: 2026 EsperaLux
# SPDX-License-Identifier: MIT
"""Storage edge cases: hardening failures, exports, schema guards and damaged rows."""

from __future__ import annotations

import sqlite3

import pytest
from bin import storage

CONNECTED = "2026-08-07T10:00:00+00:00"
CHECKED = "2026-08-07T10:01:00+00:00"
GRACE_SECONDS = 30


def _open(tmp_data_dir):
    return storage.connect(tmp_data_dir / "interagents.sqlite3")


def _add_session(conn, session_id, pid=999999):
    storage.upsert_session(
        conn,
        session_id=session_id,
        name=session_id,
        label="codex",
        cwd="/work/project",
        pid=pid,
        connected_at=CONNECTED,
        last_seen_at=CONNECTED,
    )


def test_connect_still_returns_a_usable_connection_when_file_hardening_fails(
    tmp_data_dir, monkeypatch
):
    def refuse(_path):
        raise OSError("read-only filesystem")

    monkeypatch.setattr(storage.shared, "secure_file", refuse)
    conn = _open(tmp_data_dir)
    try:
        version = conn.execute("pragma user_version").fetchone()[0]
    finally:
        conn.close()

    assert version == storage.SCHEMA_VERSION


def test_export_rejects_an_unknown_table(tmp_data_dir):
    conn = _open(tmp_data_dir)
    try:
        with pytest.raises(ValueError, match="invalid export table: secrets"):
            storage.export_state(conn, table="secrets")
    finally:
        conn.close()


def test_export_of_deliveries_alone_omits_sessions_and_messages(tmp_data_dir):
    conn = _open(tmp_data_dir)
    try:
        _add_session(conn, "a")
        exported = storage.export_state(conn, table="deliveries")
        everything = storage.export_state(conn, table="all")
    finally:
        conn.close()

    assert exported["deliveries"] == []
    assert "sessions" not in exported
    assert "messages" not in exported
    assert {"sessions", "messages", "deliveries"} <= set(everything)


def test_migrate_refuses_a_database_written_by_a_newer_version():
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute(f"pragma user_version = {storage.SCHEMA_VERSION + 1}")
        with pytest.raises(RuntimeError, match="newer than supported"):
            storage.migrate(conn)
    finally:
        conn.close()


def test_a_session_with_a_non_numeric_pid_is_judged_by_its_last_seen_time(
    tmp_data_dir,
):
    conn = _open(tmp_data_dir)
    try:
        _add_session(conn, "odd")
        conn.execute("update sessions set pid = 'not-a-pid' where id = 'odd'")
        conn.commit()
        count = storage.mark_stale_sessions(
            conn, checked_at=CHECKED, grace_seconds=GRACE_SECONDS
        )
        status = conn.execute(
            "select status from sessions where id = 'odd'"
        ).fetchone()[0]
    finally:
        conn.close()

    assert count == 1
    assert status == "stale"


def test_a_session_with_an_unreadable_last_seen_is_kept_active(tmp_data_dir):
    conn = _open(tmp_data_dir)
    try:
        _add_session(conn, "garbled")
        conn.execute(
            "update sessions set last_seen_at = 'garbage' where id = 'garbled'"
        )
        conn.commit()
        count = storage.mark_stale_sessions(
            conn, checked_at=CHECKED, grace_seconds=GRACE_SECONDS
        )
        status = conn.execute(
            "select status from sessions where id = 'garbled'"
        ).fetchone()[0]
    finally:
        conn.close()

    assert count == 0
    assert status == "active"


def test_mark_disposition_rejects_an_unknown_disposition(tmp_data_dir):
    conn = _open(tmp_data_dir)
    try:
        with pytest.raises(ValueError, match="invalid disposition: ignored"):
            storage.mark_disposition(
                conn,
                message_id="m1",
                session_id="s1",
                disposition="ignored",
                changed_at=CHECKED,
            )
    finally:
        conn.close()


def test_catch_up_broadcasts_is_zero_when_nothing_was_broadcast(tmp_data_dir):
    conn = _open(tmp_data_dir)
    try:
        _add_session(conn, "late")
        queued = storage.catch_up_broadcasts(conn, session_id="late", since=CONNECTED)
    finally:
        conn.close()

    assert queued == 0
