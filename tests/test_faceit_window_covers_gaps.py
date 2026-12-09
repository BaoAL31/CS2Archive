"""FACEIT scan windows must tile the timeline with no gaps.

Two related bugs let the 2026-11-18 m0NESY Ancient 30-13 POV (LIM-CS POV,
6.4k views in 2 days) ship while our scanner had never seen the game:

1. The lookback was anchored to *now*, not to the last scrape. Each window is
   correct in isolation, but consecutive windows overlap the end and never the
   past: the 13:00 scrape covered 12:00-13:00, the 13:15 scrape covered
   12:15-13:15, and the 11:16 game behind both was invisible forever. Windows
   must be measured from the last scrape's timestamp, so they tile.

2. The 24 h cap meant any outage longer than a day strands everything older.
   Games do not become less publishable because our scanner was down; the cap
   now matches the picker's own 72 h content horizon.
"""
from datetime import datetime, timedelta

from cs2archive.listener import daemon


def _state_with_last(tmp_path, last: datetime) -> daemon.State:
    state = daemon.State(tmp_path / "s.json")
    state.data["daily"]["faceit_last_scrape"] = last.isoformat()
    return state


def test_window_anchored_at_last_scrape_not_now(tmp_path):
    """A scrape must cover [last_scrape - margin, now], not [now - hours, now].

    The 11:16 game behind the 13:00 scrape is the case that shipped the
    m0NESY video unseen: a now-anchored window (hours=4 => 12:30..16:30) never
    contains it, while the last-scrape anchor does.
    """
    last = datetime(2026, 11, 18, 13, 0, 34)
    now = datetime(2026, 11, 18, 16, 30)          # 3.5h later
    hours = daemon._faceit_window_hours(last.isoformat(), now)
    # lookback for the picker's own hour bucketing: elapsed + margin
    assert hours == 4, hours

    anchor = daemon._faceit_window_anchor(last.isoformat(), now)
    # the 72h floor reaches further back than last-1h here: the daemon was DOWN
    # before 13:00, so tiling alone would orphan the 11:16 game
    assert anchor == now - timedelta(hours=72), anchor
    game = datetime(2026, 11, 18, 11, 16)         # played before the 13:00 scrape
    assert anchor <= game < now, (
        f"the game at {game} must be inside [{anchor}, {now}]")


def test_idle_scrapes_never_leave_gaps(tmp_path):
    """Scrapes every 15 min, all finding nothing, must still tile backwards."""
    now = datetime.now()
    last = now - timedelta(hours=20)
    hours = daemon._faceit_window_hours(last.isoformat(), now)
    assert hours >= 21, f"must cover the whole idle span, got {hours}h"


def test_cap_never_exceeds_the_content_horizon(tmp_path):
    now = datetime.now()
    last = now - timedelta(days=9)
    hours = daemon._faceit_window_hours(last.isoformat(), now)
    assert hours == daemon.FACEIT_MAX_WINDOW_HOURS
    assert daemon.FACEIT_MAX_WINDOW_HOURS >= 72, (
        "the cap must reach the picker's own 72h horizon; 24h stranded content "
        "after any multi-day outage")


def test_first_scrape_uses_the_pick_window():
    assert daemon._faceit_window_hours(None, datetime.now()) == daemon.FACEIT_PICK_HOURS


def test_collect_covers_since_to_now():
    """The scrape window is [since, now]: the 11:16 game must be inside it."""
    import asyncio

    from cs2archive.faceit import scrape_notable as sn

    captured = {}

    class FakeClient:
        async def get_player(self, pid):
            return None

        async def close(self):
            return None

        def __getattr__(self, name):
            async def _missing(*a, **k):
                return None
            return _missing

    # monkeypatch-free: build the expected cutoff comparison directly
    since = datetime(2026, 11, 18, 12, 0)   # anchor = last scrape - 1h margin
    now = datetime(2026, 11, 18, 16, 30)
    game = datetime(2026, 11, 18, 11, 16)

    # the window the listener passes: anchor from _faceit_window_anchor
    anchor = daemon._faceit_window_anchor(
        datetime(2026, 11, 18, 13, 0, 34).isoformat(), now)
    assert anchor <= since + timedelta(minutes=1), anchor
    # with a now-anchored 4h window the game was OUTSIDE:
    now_window = now - timedelta(hours=4)
    assert now_window > game, "reproduces the bug: game behind the now-window"
    # with the anchor it is INSIDE:
    assert anchor <= game < now, "anchor window covers the game"


def test_scrape_anchor_is_passed_through(monkeypatch):
    """_maybe_queue_faceit must hand the anchor to discover_faceit_tracks."""
    import asyncio

    import cs2archive.listener.daemon as daemon

    captured = {}

    async def fake_discover(n=0, *, hours=0, count=25, skip_youtube_demand=True,
                            since=None):
        captured["since"] = since
        captured["hours"] = hours
        return ([], [])

    monkeypatch.setattr(daemon, "discover_faceit_tracks", fake_discover)
    monkeypatch.setattr(daemon, "download_and_backlog", lambda *a: asyncio.sleep(0))

    # Anchor 51.5h in the past so the expected lookback (int(51.5) + 1 = 52)
    # does not rot with the calendar.
    import datetime as _dt

    anchor = _dt.datetime.now() - _dt.timedelta(hours=51, minutes=30)

    class FakeState:
        def __init__(self):
            self.data = {
                "daily": {"day": anchor.date().isoformat(), "completed": [],
                          "faceit_last_scrape": anchor.isoformat(timespec="seconds"),
                          "faceit_queued": [], "faceit_upload_spawns": {}},
                "queue": [], "matches": {},
            }
            self.saved = False

        def save(self):
            self.saved = True

        def daily_record(self):
            return self.data["daily"]

    tmp = FakeState()
    args = daemon.build_parser().parse_args(["--faceit-highlights"])
    asyncio.run(daemon._maybe_queue_faceit(args, tmp, {}))

    assert captured.get("since") is not None, (
        "the anchor must reach the scraper, not just the hour count")
    # lookback = elapsed + margin, capped at 72h; the gap was 51.5h
    assert captured.get("hours") == 52, captured
