"""The 2/day budget must go to the best candidate across BOTH streams.

Queue order used to be `sort_card_records` — trending first, then HLTV rating.
That ranks a fixture by rating alone, so a closed-qualifier match with a
top-20 team outranked every FACEIT pug game (2026-11-18: `susp`, HEROIC vs
PARIVISION closed qualifier, was rendering while FACEIT notables sat held).

`cs2archive.selection.rank` puts the two streams on one scale with a
within-stream z-score, measured on our own channel at 0.586 precision@K pooled
vs 0.483 tournament-only and 0.172 pug-only.
"""
import json
from pathlib import Path


def _reference(root: Path) -> None:
    """Historical scale the daemon loads from .data/selector_reference.json."""
    d = root / ".data"
    d.mkdir(parents=True, exist_ok=True)
    (d / "selector_reference.json").write_text(json.dumps({
        "pug": {"mean": 2.068, "sd": 0.764, "n": 5957},
        "tournament": {"mean": 19778.0, "sd": 62844.7, "n": 10799},
    }), encoding="utf-8")


def _card(root: Path, rel: str, meta: dict) -> str:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(meta), encoding="utf-8")
    return rel


def test_strong_pug_game_outranks_weak_fixture(tmp_path, monkeypatch):
    from cs2archive.listener import daemon

    monkeypatch.setattr(daemon, "ROOT", tmp_path)
    _reference(tmp_path)
    pug = _card(tmp_path, "backlog/faceit/2026-11-18/high/donk-cache-X.json", {
        "player": "donk", "map": "Cache", "is_faceit": True,
        "kills": 40, "deaths": 8, "rating": 2.1,
    })
    weak = _card(tmp_path, "backlog/2400420-x/high/susp-cache-2400420-x.json", {
        "player": "susp", "map": "Cache", "rating": 1.05,
        "teams": ["HEROIC", "PARIVISION"],
    })
    medium = _card(tmp_path, "backlog/2400420-x/high/other-cache-2400420-x.json", {
        "player": "other", "map": "Cache", "rating": 1.4,
        "teams": ["HEROIC", "PARIVISION"],
    })

    order = daemon._rank_queue_unified([weak, medium, pug], {})

    assert order[0] == pug, f"strongest pug game must win the slot, got {order}"
    assert order[-1] == weak


def test_unreadable_cards_keep_their_place_at_the_end(tmp_path, monkeypatch):
    from cs2archive.listener import daemon

    monkeypatch.setattr(daemon, "ROOT", tmp_path)
    good = _card(tmp_path, "backlog/faceit/x/high/a-cache-X.json", {
        "player": "a", "map": "Cache", "is_faceit": True, "kills": 20, "deaths": 10, "rating": 1.5,
    })

    order = daemon._rank_queue_unified([good, "backlog/missing/high/broken.json"], {})

    assert order[0] == good
    assert order[-1] == "backlog/missing/high/broken.json"


def test_single_stream_stays_deterministic(tmp_path, monkeypatch):
    """One stream z-scores to 0 for every candidate, so rating must break the tie."""
    from cs2archive.listener import daemon

    monkeypatch.setattr(daemon, "ROOT", tmp_path)
    hi = _card(tmp_path, "backlog/1-x/high/hi-cache-1.json", {"player": "hi", "map": "Cache", "rating": 1.9})
    lo = _card(tmp_path, "backlog/1-x/high/lo-cache-1.json", {"player": "lo", "map": "Cache", "rating": 1.2})

    order = daemon._rank_queue_unified([lo, hi], {})

    assert order == [hi, lo], order


def test_qualifier_events_are_not_auto_followed(tmp_path, monkeypatch):
    """A closed qualifier must not become the tracked event."""
    from cs2archive.listener import daemon

    assert daemon._is_qualifier_event("PGL Cluj-Napoca 2027 Closed Qualifier")
    assert daemon._is_qualifier_event("ESL Open Qualifier")
    assert not daemon._is_qualifier_event("BLAST Rivals 2026 Season 2")
    assert not daemon._is_qualifier_event("PGL Cluj-Napoca 2027")


def test_faceit_cards_are_eligible_during_an_hltv_window():
    """The unified selector replaces the old FACEIT veto.

    `unified.py`: "pug and tournament POVs earn comparable views (LIM 2348 vs
    2010, EDCS 342 vs 332, imfcnd 15866 vs 11393), so the old rule — a live
    HLTV match vetoes the FACEIT track entirely — is not justified by the data."
    The ranking now decides, so a queued FACEIT card must stay eligible while an
    HLTV fixture is live; holding it spent two days with FACEIT never polling
    (2026-11-16 → 18) whenever a tracked HLTV event had anything scheduled.
    """
    from cs2archive.listener import daemon

    queue = ["backlog/faceit/2026-11-18/high/donk-cache-X.json",
             "backlog/2400420-x/high/susp-cache-2400420-x.json"]

    assert daemon._next_card(queue, hltv_busy=True) == queue[0]


def test_faceit_polling_is_not_vetoed_by_an_hltv_window(tmp_path):
    from datetime import datetime, timedelta

    from cs2archive.listener import daemon

    state = daemon.State.__new__(daemon.State)
    state.data = {
        "daily": {"day": datetime.now().strftime("%Y-%m-%d"), "completed": [],
                  "faceit_last_scrape": (datetime.now() - timedelta(hours=6)).isoformat()},
        "queue": [], "matches": {},
    }
    assert daemon.should_poll_faceit(state, hltv_busy=True) is True
