"""Cards on disk are NOT evidence that a match was rendered.

``_mark_existing_backlog_done`` used to fire whenever ``_candidate_cards``
returned anything, so a match whose cards were already built (by an earlier
``create_backlog`` run, or by the daemon itself before its pipeline was killed)
was retired with ``skip_reason: "existing backlog"`` and never rendered. The
BLAST Rivals 2026 Season 2 grand final (spirit-vs-furia, 2400208) was lost that
way on 2026-11-16: 12 cards on disk, zero uploads, status "completed".

The only acceptable evidence is a finished upload for the card's own run id.
"""
import json
from pathlib import Path

import pytest


def _write_card(root: Path, name: str, demo_stem: str = "spirit-vs-furia-m2-dust2") -> str:
    card_dir = root / "backlog" / "2400208-spirit-vs-furia-x" / "high"
    card_dir.mkdir(parents=True, exist_ok=True)
    card = card_dir / f"{name}.json"
    card.write_text(json.dumps({
        "player": name.split("-")[0],
        "map": "Dust2",
        "demo_path": f"demos/hltv/2400208-spirit-vs-furia-x/{demo_stem}.dem",
        "hltv_url": "https://www.hltv.org/matches/2400208/spirit-vs-furia-blast-rivals-2026-season-2",
        "rating": 1.4,
    }), encoding="utf-8")
    return str(card.relative_to(root)).replace("\\", "/")


def _write_meta(root: Path, run_id: str, *, status: str, youtube_id: str | None) -> None:
    d = root / "youtube" / f"{run_id}_overlay"
    d.mkdir(parents=True, exist_ok=True)
    (d / "upload_meta.json").write_text(json.dumps({
        "upload_status": status,
        "youtube_id": youtube_id,
    }), encoding="utf-8")


def test_cards_without_uploads_are_not_treated_as_done(tmp_path, monkeypatch):
    from cs2archive.listener import daemon

    monkeypatch.setattr(daemon, "ROOT", tmp_path)
    card = _write_card(tmp_path, "donk-ancient")
    record = {"status": "discovered", "attempts": 0, "last_error": None}

    assert daemon._cards_already_uploaded([card]) is False
    assert record["status"] == "discovered"


def test_completed_upload_marks_the_match_done(tmp_path, monkeypatch):
    from cs2archive.listener import daemon

    monkeypatch.setattr(daemon, "ROOT", tmp_path)
    card = _write_card(tmp_path, "donk-ancient")
    run_id = daemon._youtube_run_id_for_meta(json.loads((tmp_path / card).read_text(encoding="utf-8")))
    assert run_id, "run id must be derivable from the card"
    _write_meta(tmp_path, run_id, status="completed", youtube_id="abc123")

    assert daemon._cards_already_uploaded([card]) is True


def test_pending_upload_is_not_done(tmp_path, monkeypatch):
    """An upload that is merely pending must still be queued/rendered."""
    from cs2archive.listener import daemon

    monkeypatch.setattr(daemon, "ROOT", tmp_path)
    card = _write_card(tmp_path, "donk-ancient")
    run_id = daemon._youtube_run_id_for_meta(json.loads((tmp_path / card).read_text(encoding="utf-8")))
    _write_meta(tmp_path, run_id, status="pending", youtube_id=None)

    assert daemon._cards_already_uploaded([card]) is False


def test_mixed_cards_need_every_upload(tmp_path, monkeypatch):
    from cs2archive.listener import daemon

    monkeypatch.setattr(daemon, "ROOT", tmp_path)
    done = _write_card(tmp_path, "donk-ancient")
    todo = _write_card(tmp_path, "kscerato-mirage")
    run_done = daemon._youtube_run_id_for_meta(json.loads((tmp_path / done).read_text(encoding="utf-8")))
    _write_meta(tmp_path, run_done, status="completed", youtube_id="abc")

    assert daemon._cards_already_uploaded([done, todo]) is False
