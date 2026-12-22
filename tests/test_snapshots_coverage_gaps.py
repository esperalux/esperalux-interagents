# SPDX-FileCopyrightText: 2026 EsperaLux
# SPDX-License-Identifier: MIT
"""A snapshot copes with a live database that lacks one of its companion files."""

from __future__ import annotations

import pytest
from bin import snapshots as snapshots_mod
from bin import storage

from tests.test_snapshots import live, store  # noqa: F401  (fixtures)


@pytest.mark.parametrize("absent", ["-wal", "-shm"])
def test_snapshot_is_published_when_one_companion_file_is_missing(
    live,
    store,
    monkeypatch,
    absent,
):
    present = "-shm" if absent == "-wal" else "-wal"
    monkeypatch.setattr(snapshots_mod, "_LIVE_COMPANIONS", (present, f"-no{absent}"))

    name = store.take("partial-companions")

    published = sorted(p.name for p in store.directory.iterdir())
    assert name in published
    assert f"{name}-no{absent}" not in published
    assert storage.db_path().is_file()
