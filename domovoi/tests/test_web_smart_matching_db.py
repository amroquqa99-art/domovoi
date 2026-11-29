"""GET /api/music/library/matching against the database: what the Music
page's "Smart matching" tab says song recognition is doing. Counts only
(matched, disagreed, not recognized, named by hand, waiting, waiting in
Needs review), the switch (``library_enricher_enabled``) that shows the
tab, and when song recognition last answered for a song (a person's edit
or review is not a run). The tab itself: test_web_song_names.py.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from domovoi.config import settings
from domovoi.tests.conftest import requires_db


async def _run(sql: str, params: dict | None = None):
    from web.backend.db import session_scope

    async with session_scope() as s:
        res = await s.execute(text(sql), params or {})
        try:
            rows = res.all()
        except Exception:  # noqa: BLE001 — not a SELECT
            rows = None
        await s.commit()
        return rows


def run(sql: str, params: dict | None = None):
    return asyncio.run(_run(sql, params))


def _track(n: int, outcome: str | None, at: datetime | None) -> int:
    return int(run(
        "INSERT INTO library_tracks (file_path, title, artist, duration_sec, added_via, "
        "enrich_outcome, enriched_at) VALUES (:p, :t, 'Hearth Ensemble', 200, 'manual', :o, :at) "
        "RETURNING id",
        {"p": f"/music/song_{n}.mp3", "t": f"Song {n}", "o": outcome, "at": at})[0][0])


@pytest.fixture
def web():
    from web.backend.main import app

    run("TRUNCATE library_tracks RESTART IDENTITY CASCADE")
    with TestClient(app) as c:
        yield c
    run("TRUNCATE library_tracks RESTART IDENTITY CASCADE")


@requires_db
def test_the_summary_counts_each_outcome_and_the_last_run(web, monkeypatch) -> None:
    monkeypatch.setattr(settings, "library_enricher_enabled", True)
    early = datetime(2026, 11, 28, 9, 0, tzinfo=timezone.utc)
    late = datetime(2026, 11, 29, 7, 0, tzinfo=timezone.utc)
    by_hand_later = datetime(2026, 11, 29, 9, 0, tzinfo=timezone.utc)
    _track(1, "matched", early)
    _track(2, "matched", late)
    d = _track(3, "disagreed", early)
    _track(4, "no_match", early)
    _track(5, "manual", by_hand_later)                 # a person's edit: not a run
    r = _track(6, "reviewed", by_hand_later)
    _track(7, None, None)                              # still waiting
    cands = json.dumps([{"title": "Stone Soup", "artist": "Hearth Ensemble"}])
    run("INSERT INTO library_match_candidates (track_id, reason, candidates, decided) VALUES "
        "(:d, 'disagreed', CAST(:c AS jsonb), NULL), (:r, 'disagreed', CAST(:c AS jsonb), 'applied')",
        {"d": d, "r": r, "c": cands})

    resp = web.get("/api/music/library/matching")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["enabled"] is True
    assert isinstance(body["internet_allowed"], bool)
    assert {k: body[k] for k in ("total", "matched", "disagreed", "no_match", "by_hand",
                                 "waiting", "needs_review")} == {
        "total": 7, "matched": 2, "disagreed": 1, "no_match": 1, "by_hand": 2,
        "waiting": 1, "needs_review": 1}
    assert datetime.fromisoformat(body["last_run_at"]) == late


@requires_db
def test_switched_off_the_tab_is_told_so_and_an_empty_library_reads_zero(web, monkeypatch) -> None:
    monkeypatch.setattr(settings, "library_enricher_enabled", False)
    body = web.get("/api/music/library/matching").json()
    assert body["enabled"] is False
    assert body["total"] == 0 and body["needs_review"] == 0
    assert body["last_run_at"] is None
