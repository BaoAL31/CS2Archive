"""Unified match listener: poll HLTV results + FACEIT notables, render top POVs.

HLTV cards are gated like FACEIT POVs: the fixture must have a top-20 team,
and the POV player must clear the demand gate (star >= 1.40 with sample
evidence, a breakout, or a fresh early trend). Selection is one card per match (the highest rating
across the series' maps), so a two-map series cannot spend both daily slots
on itself. Actionable matches are actioned best-fixture-first by demand chips
rather than in /results page order. Render priority puts currently trending
players first, then raw rating, and updates each poll as evidence changes.

FACEIT is polled every cycle via ``daily_notable.discover_faceit_tracks``,
which splits one scrape into two tracks. Solo POVs (demand-index star
>= 1.40 with sample evidence, any line) queue into the pipeline. Stacked-pro lobbies (combined org-rank bonus) are
recorded to ``backlog/faceit-highlights/`` for the highlight path instead:
demo download + lobby record only, no render and no daily-slot charge.
The scrape lookback stretches from 1h up to 24h to cover time
blocked inside pipeline renders. Both sources
share one queue and the daily upload cap below.

Cap is 2 uploads per local calendar day (the YouTube long-form slots).
HLTV and FACEIT are equal sources: each poll cycle checks HLTV results
first, then FACEIT notables, and queues whatever is watchable up to the
remaining daily slots. There is no FACEIT-specific per-day cap: the
star/quality gate decides how many POVs qualify (roughly one per day,
more when several standouts appear, zero when none do). Repeats are
suppressed by the persisted ``used`` performance ids, not by a day
guard.

The listener is intentionally a single process and a single pipeline worker.
It persists state in ``.listener/hltv.json`` so a restart does not repeat
downloads or renders. When a POV is youtube-ready, upload starts in a new
console via ``cs2archive/upload/upload_pending.py --dir <overlay> --limit 1``
so leftover pending metas under ``youtube/`` are not picked up.
The listener then pops the queue and renders the next card.

Examples:
    python -m cs2archive.listener.daemon --once --dry-run
    python -m cs2archive.listener.daemon --event-url https://www.hltv.org/events/8249/blast-open-porto-2026
    python -m cs2archive.listener.daemon --no-refresh-teams --once

Launcher / ops scripts live beside this module: ``run_listener.ps1`` (console +
restart loop), ``stop_listener.ps1`` (single-owner guard),
``install_listener_task.ps1`` (logon task). The module was
``cs2archive/hltv/match_listener.py`` before the FACEIT track made that
package name a lie; the old path is a deprecated shim.

The top-20 team list (the notable-team gate) is refreshed automatically when the
cached copy is older than ``TEAMS_MAX_AGE`` (24h); ``--no-refresh-teams`` pins
the cached list.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urljoin

from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parents[2]
os.chdir(ROOT)

from cs2archive.config import settings  # noqa: E402
from scrapers.hltv_acquire import (  # noqa: E402
    fetch_hltv_page_html,
    match_id_from_url,
    match_slug_from_url,
)
from cs2archive.faceit.daily_notable import (  # noqa: E402
    HIGHLIGHT_PER_SCRAPE,
    discover_faceit_tracks,
    download_and_backlog,
    download_faceit_demo,
    record_highlight_lobby,
    rel_card_for_pick,
    remember_highlight_lobbies,
    remember_picks,
)
from cs2archive.hltv.score_cards import (  # noqa: E402
    match_highlight_bonus,
    team_demand_points,
)

DEFAULT_EVENT_URL = "https://www.hltv.org/events/8249/blast-open-porto-2026"
ALLSTAR_EVENTS_PATH = ROOT / ".data" / "allstar_hltv_events.json"
# Retry policy: 3 attempts, then fail loudly. Nothing in this repo retries
# forever — an unbounded retry (or restart) loop turns a loud failure into a
# silent one, because the only alert channel reports terminal state.
MAX_CONSECUTIVE_POLL_FAILURES = 3
DEFAULT_STATE = ROOT / ".listener" / "hltv.json"
DEFAULT_RANKINGS_URL = "https://www.hltv.org/ranking/teams"
MIN_RATING = 1.5
DAILY_UPLOAD_LIMIT = 2
FACEIT_HORIZON = timedelta(hours=12)
FACEIT_SCRAPE_INTERVAL = timedelta(minutes=15)
FACEIT_PICK_HOURS = 1
# The picker's own content horizon is 72h (daily_notable DEFAULT_HOURS=24 for
# its day buckets, but the used-id suppression keeps older games eligible), so
# a multi-day outage must not strand games behind a shorter scanner window.
FACEIT_MAX_WINDOW_HOURS = 72
# Re-scrape the HLTV top-20 team list once the cached copy is this old. The list
# is the "notable team" gate for completed matches, so a stale copy silently
# drops matches of teams that have since entered the top 20. 24h keeps it
# current without hammering the rankings page on every 300s poll.
TEAMS_MAX_AGE = timedelta(hours=24)
# A spawned upload console older than this is dead (uploads take 5-15 min
# plus retries); re-spawning sooner would race a live console and
# double-upload the same video.
UPLOAD_REDEAD_SECONDS = 30 * 60
# Total upload spawn attempts per card per local day (1 at pipeline
# completion + up to 2 guard respawns).
FACEIT_UPLOAD_SPAWN_CAP = 3


@dataclass
class Match:
    match_id: str
    url: str
    slug: str
    team1: str
    team2: str
    event: str = ""


@dataclass
class ScheduledMatch:
    match_id: str
    unix_ms: int | None = None
    live: bool = False
    slug: str = ""


def _slug_teams(slug: str) -> tuple[str, str]:
    parts = slug.lower().split("-vs-", 1)
    if len(parts) != 2:
        return slug.replace("-", " "), ""
    return tuple(part.replace("-", " ") for part in parts)  # type: ignore[return-value]


def _canonical_match(href: str) -> tuple[str, str] | None:
    match = re.search(r"/matches/(\d+)/([^/?#]+)", href)
    if not match:
        return None
    return match.group(1), match.group(2)


_ORDINAL = re.compile(r"(\d+)(?:st|nd|rd|th)", re.I)


def parse_results_headline_date(text: str) -> date | None:
    """Parse HLTV result group titles like 'Results for August 31st 2026'."""
    raw = re.sub(r"^results for\s+", "", (text or "").strip(), flags=re.I)
    raw = _ORDINAL.sub(r"\1", raw)
    try:
        return datetime.strptime(raw, "%B %d %Y").date()
    except ValueError:
        return None


def _team_names_from_con(node) -> tuple[str, str] | None:
    """Team display names straight off the result block's team cells.

    The match slug carries the event suffix — ``/matches/2398753/
    falcons-vs-spirit-esl-pro-league-season-24`` — so splitting it on
    ``-vs-`` glues the event name onto team2 ("spirit esl pro league
    season 24"). That value can never match the notable-team gate, so every
    match whose notable team sits in slot 2 was silently dropped.
    """
    cells = node.select("td.team-cell .line-align .team")
    if len(cells) < 2:
        return None
    team1 = cells[0].get_text(" ", strip=True)
    team2 = cells[1].get_text(" ", strip=True)
    if not team1 or not team2:
        return None
    return team1, team2


def _match_from_result_con(node, base_url: str) -> Match | None:
    link = node.select_one('a[href*="/matches/"]')
    if link is None:
        return None
    parsed = _canonical_match(link.get("href", ""))
    if not parsed:
        return None
    match_id, slug = parsed
    event_node = node.select_one(".event-name")
    team1, team2 = _team_names_from_con(node) or _slug_teams(slug)
    return Match(
        match_id=match_id,
        url=urljoin(base_url, link["href"]),
        slug=slug,
        team1=team1,
        team2=team2,
        event=event_node.get_text(" ", strip=True) if event_node else "",
    )


def parse_match_links(
    html: str,
    base_url: str = settings.hltv_base_url,
    *,
    on_dates: set[date] | None = None,
) -> list[Match]:
    """Parse unique completed-match links from a results page.

    HLTV ignores ``?date=`` on ``/results`` (the SPA always returns the
    latest-results dump). Date filtering uses on-page ``.standard-headline``
    groups such as ``Results for August 31st 2026``.
    """
    soup = BeautifulSoup(html, "lxml")
    holder = soup.select_one(".results-holder")
    found: list[Match] = []
    seen: set[str] = set()
    if holder is not None:
        headline_date: date | None = None
        for node in holder.descendants:
            if not getattr(node, "name", None):
                continue
            classes = node.get("class") or []
            if "standard-headline" in classes:
                headline_date = parse_results_headline_date(
                    node.get_text(" ", strip=True))
                continue
            if node.name != "div" or "result-con" not in classes:
                continue
            # Featured results (and any block with no parseable date) are the
            # live dump's latest completed matches. Only dated headlines
            # outside on_dates are skipped.
            if (
                on_dates is not None
                and headline_date is not None
                and headline_date not in on_dates
            ):
                continue
            match = _match_from_result_con(node, base_url)
            if match is None or match.match_id in seen:
                continue
            seen.add(match.match_id)
            found.append(match)
        return found
    for link in soup.select('a[href*="/matches/"]'):
        parsed = _canonical_match(link.get("href", ""))
        if not parsed:
            continue
        match_id, slug = parsed
        if match_id in seen:
            continue
        seen.add(match_id)
        team1, team2 = _slug_teams(slug)
        result = link.find_parent(class_="result-con")
        event = ""
        if result:
            event_node = result.select_one(".event-name")
            event = event_node.get_text(" ", strip=True) if event_node else ""
        found.append(Match(
            match_id=match_id,
            url=urljoin(base_url, link["href"]),
            slug=slug,
            team1=team1,
            team2=team2,
            event=event,
        ))
    return found


def parse_event_match_ids(html: str) -> set[str]:
    """Return match ids linked by an HLTV event page."""
    return {m.match_id for m in parse_match_links(html)}


def parse_top_teams(html: str, limit: int = 20) -> list[str]:
    """Extract the ordered team names from the current HLTV rankings page."""
    soup = BeautifulSoup(html, "lxml")
    selectors = (
        ".ranked-team .teamLine .name",
        ".ranking-item .ranking-item-team-name",
        ".ranking-item-team-name",
        ".ranked-team .teamName",
    )
    names: list[str] = []
    for selector in selectors:
        for node in soup.select(selector):
            name = node.get_text(" ", strip=True)
            if name and name.casefold() not in {n.casefold() for n in names}:
                names.append(name)
        if names:
            break
    return names[:limit]


def select_matches(matches: list[Match], event_ids: set[str],
                   notable_teams: list[str], event_name: str = "") -> list[Match]:
    """Keep completed event matches involving at least one notable team."""
    teams = {team.casefold() for team in notable_teams}
    selected = []
    for match in matches:
        event_match = match.match_id in event_ids
        if event_name and match.event:
            event_match = match.event.casefold() == event_name.casefold()
        if not event_match:
            continue
        if match.team1.casefold() in teams or match.team2.casefold() in teams:
            selected.append(match)
    return selected


def event_matches_url(event_url: str, base_url: str = settings.hltv_base_url) -> str:
    """HLTV event matches tab (upcoming + live + results for this event)."""
    match = re.search(r"/events/(\d+)", event_url)
    if not match:
        return event_url
    return f"{base_url.rstrip('/')}/events/{match.group(1)}/matches"


def _event_slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.casefold()).strip("-")


def _cached_event_index() -> dict[str, dict]:
    """{event slug: cached HLTV events-entry} from the events scrape.

    The scraper caches HLTV's events list with each event's canonical URL and
    HLTV's own "Live" marker in the name. A missing or stale file only costs
    URL enrichment (and the live preference) — never a hard failure.
    """
    try:
        data = json.loads(ALLSTAR_EVENTS_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    index: dict[str, dict] = {}
    for event in data.get("events") or []:
        slug = (event.get("slug") or "").casefold()
        if slug:
            index[slug] = event
    return index


def auto_event(notable: list[Match]) -> tuple[str, str | None]:
    """Pick the event to follow from today/yesterday's notable results.

    Returns ``(display name, event url | None)``, or ``("", None)`` when no
    notable result carries an event label. Ties go to the event appearing
    first (HLTV lists newest first); an event HLTV currently marks live wins
    outright. This exists because a pinned ``DEFAULT_EVENT_URL`` once stayed
    in place for five weeks after its event ended, which made a live season
    invisible while the daemon quietly fell through to the FACEIT track.
    """
    counts: dict[str, int] = {}
    order: dict[str, int] = {}
    display: dict[str, str] = {}
    for i, match in enumerate(notable):
        name = (match.event or "").strip()
        if _is_qualifier_event(name):
            # A qualifier is not the event worth a daily slot: following one
            # filled the queue with qualifier fixtures on 2026-11-18 (HEROIC vs
            # PARIVISION, closed qualifier) and vetoed the FACEIT track for as
            # long as any of them was live or within 12h.
            continue
        slug = _event_slug(name)
        if not slug:
            continue
        counts[slug] = counts.get(slug, 0) + 1
        order.setdefault(slug, i)
        display.setdefault(slug, name)
    if not counts:
        return "", None
    cached = _cached_event_index()
    live = {slug for slug, entry in cached.items()
            if "live" in (entry.get("name") or "").casefold()}
    best = min(counts, key=lambda s: (s not in live, -counts[s], order[s]))
    return display[best], (cached.get(best) or {}).get("url")


def _as_unix_ms(raw: int) -> int:
    return raw * 1000 if raw < 10_000_000_000 else raw


def _unix_from_node(node) -> int | None:
    for attr in ("data-zonedgrouping-entry-unix", "data-unix"):
        raw = node.get(attr) if hasattr(node, "get") else None
        if not raw:
            continue
        try:
            return _as_unix_ms(int(raw))
        except (TypeError, ValueError):
            continue
    child = node.select_one("[data-unix], [data-zonedgrouping-entry-unix]")
    if child is not None and child is not node:
        return _unix_from_node(child)
    return None


def _is_live(node) -> bool:
    """True when HLTV marks the fixture live.

    The matches tab reuses class ``matchLive`` on star-rating chips, so that
    class is not a live signal. Prefer the ``live`` attribute on
    ``.match-wrapper``; fall back to the older live-container / live-time
    markup.
    """
    wrapper = node if node.get("live") is not None else node.select_one("[live]")
    if wrapper is not None and wrapper.get("live") is not None:
        return str(wrapper.get("live")).strip().lower() in {"true", "1", "yes"}
    classes = " ".join(node.get("class") or [])
    if "liveMatch" in classes or "live-match" in classes:
        return True
    return bool(node.select_one(".matchTime.matchLive"))


def parse_scheduled_matches(html: str) -> list[ScheduledMatch]:
    """Parse live/upcoming matches (with start timestamps) from an event page."""
    soup = BeautifulSoup(html, "lxml")
    nodes = soup.select(
        ".upcomingMatch, .liveMatch-container, a.upcoming-match, .live-match"
    )
    if not nodes:
        nodes = soup.select("[data-zonedgrouping-entry-unix]")
    found: list[ScheduledMatch] = []
    seen: set[str] = set()
    for node in nodes:
        unix_ms = _unix_from_node(node)
        parsed = _canonical_match(node.get("href") or "")
        if not parsed:
            for link in node.select('a[href*="/matches/"]'):
                parsed = _canonical_match(link.get("href", ""))
                if parsed:
                    break
        if not parsed:
            continue
        match_id, slug = parsed
        if match_id in seen:
            continue
        seen.add(match_id)
        found.append(ScheduledMatch(
            match_id=match_id, unix_ms=unix_ms, live=_is_live(node), slug=slug))
    return found


def _scheduled_when(item: ScheduledMatch) -> datetime | None:
    if item.unix_ms is None:
        return None
    try:
        return datetime.fromtimestamp(item.unix_ms / 1000)
    except (OSError, OverflowError, ValueError):
        return None


def upcoming_within(
    scheduled: list[ScheduledMatch],
    now: datetime | None = None,
    horizon: timedelta = FACEIT_HORIZON,
) -> list[ScheduledMatch]:
    """Live matches, plus timed fixtures at or before ``now + horizon``."""
    now = now or datetime.now()
    until = now + horizon
    found: list[ScheduledMatch] = []
    for item in scheduled:
        if item.live:
            found.append(item)
            continue
        when = _scheduled_when(item)
        if when is not None and now <= when <= until:
            found.append(item)
    return found


def event_busy(
    scheduled: list[ScheduledMatch],
    now: datetime | None = None,
) -> bool:
    """True when the event is live or a match starts within 12h."""
    return bool(upcoming_within(scheduled, now=now))


def format_scheduled(
    scheduled: list[ScheduledMatch],
    now: datetime | None = None,
    limit: int = 6,
) -> str:
    """Human-readable upcoming/live fixtures for the poll log."""
    now = now or datetime.now()
    rows: list[tuple[datetime, str]] = []
    undated: list[str] = []
    for item in scheduled:
        label = item.slug or item.match_id
        if item.live:
            rows.append((now, f"{label} LIVE"))
            continue
        when = _scheduled_when(item)
        if when is None:
            undated.append(label)
            continue
        hours = (when - now).total_seconds() / 3600
        rows.append((when, f"{label} {when:%Y-%m-%d %H:%M} ({hours:+.1f}h)"))
    rows.sort(key=lambda row: row[0])
    parts = [text for _when, text in rows[:limit]]
    if undated:
        parts.append(f"{len(undated)} undated")
    return "; ".join(parts) if parts else "none"


def _default_state() -> dict:
    return {
        "version": 1,
        "created_at": _now(),
        "updated_at": _now(),
        "event_url": DEFAULT_EVENT_URL,
        "teams": [],
        "teams_updated_at": None,
        "matches": {},
        "queue": [],
        "daily": {"day": None, "completed": []},
    }


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def teams_stale(
    state: State,
    *,
    max_age: timedelta = TEAMS_MAX_AGE,
    now: datetime | None = None,
) -> bool:
    """True when the cached top-20 list is missing or older than *max_age*."""
    if not state.data.get("teams"):
        return True
    raw = state.data.get("teams_updated_at")
    if not raw:
        return True
    try:
        updated = datetime.fromisoformat(str(raw))
    except ValueError:
        return True
    if updated.tzinfo is None:
        updated = updated.replace(tzinfo=timezone.utc)
    if now is None:
        now = datetime.now(timezone.utc)
    elif now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now - updated >= max_age


class State:
    def __init__(self, path: Path):
        self.path = path
        self.data = self._load()
        self.data["queue"] = _sort_queue(_prune_queue(self.data.get("queue", [])))

    def _load(self) -> dict:
        if not self.path.exists():
            return _default_state()
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return {**_default_state(), **data}
        except (OSError, json.JSONDecodeError):
            backup = self.path.with_suffix(".corrupt.json")
            try:
                self.path.replace(backup)
            except OSError:
                pass
            return _default_state()

    def save(self) -> None:
        self.data["updated_at"] = _now()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_suffix(".tmp")
        temp.write_text(json.dumps(self.data, indent=2), encoding="utf-8")
        temp.replace(self.path)


class SingleInstance:
    """Best-effort process lock using an exclusive lock file.

    Windows uses ``msvcrt``; POSIX uses ``fcntl.flock``. Both are advisory, so
    a second listener on the same state file fails loudly instead of racing.
    """

    def __init__(self, path: Path):
        self.path = path
        self.handle = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.handle = open(self.path, "a+", encoding="ascii")
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self.handle.close()
            self.handle = None
            raise RuntimeError("another match listener is already running") from exc
        return self

    def __exit__(self, *_):
        if self.handle is None:
            return
        try:
            if os.name == "nt":
                import msvcrt
                self.handle.seek(0)
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            self.handle.close()
            self.handle = None


def _cards_already_uploaded(cards: list[str], *, root: Path | None = None) -> bool:
    """True when every card has a finished upload for its own run id.

    Cards on disk are NOT evidence that a match was rendered. Treating their
    mere existence as "already processed" retired the BLAST Rivals 2026 Season 2
    grand final (spirit-vs-furia, 2400208) with twelve cards on disk and zero
    uploads on 2026-11-16: the cards had been built by an earlier
    ``create_backlog`` run, and the match was then marked completed before any
    pipeline ran. Only a completed upload (``upload_status: completed`` plus a
    ``youtube_id``) is proof, so an interrupted render still gets queued.
    """
    root = ROOT if root is None else root
    if not cards:
        return False
    for card in cards:
        try:
            meta = json.loads((root / card).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return False
        if not _own_run_completed(meta):
            return False
    return True


def _mark_existing_backlog_done(record: dict, cards: list[str]) -> None:
    """Every card already has a completed upload. Do not re-render.

    Caller must have checked ``_cards_already_uploaded`` first.
    """
    record["status"] = "completed"
    record["cards"] = cards
    done = list(record.get("completed_cards") or [])
    for card in cards:
        if card not in done:
            done.append(card)
    record["completed_cards"] = done
    record["skip_reason"] = "existing backlog"
    record["last_error"] = None


def _rating(meta: dict) -> float:
    """HLTV Rating 3.0 as float (missing/invalid -> 0.0)."""
    try:
        return float(meta.get("rating") or 0)
    except (TypeError, ValueError):
        return 0.0


def _demand_star(meta: dict) -> float:
    """Demand index for the card's player; neutral 1.0 when unrated."""
    from cs2archive import scoring

    _, _, index, _, _ = scoring.demand_eligibility(
        str(meta.get("player") or "").strip())
    return float(index) if index is not None else 1.0


def _card_rank(meta: dict) -> tuple[float, float]:
    """HLTV rating first, then the demand star as a tiebreak.

    Rating is the only ordering with held-out support on our own channel:
    within-fixture pairwise 0.577 over 80 pairs, against 0.474 for a model
    fitted on our own data (expanding-window CV) and 0.483 for the LIM model
    — both at or below coin flip. The star is a per-player constant with no
    player-level predictive power (``eval_stars``: spearman +0.04, p=0.89),
    so it breaks ties only.
    """
    return (_rating(meta), _demand_star(meta))


def _rating_rank(meta: dict) -> tuple[float]:
    """Legacy ordering: HLTV rating only (``--no-star-gate``)."""
    return (_rating(meta),)


def _map_group(meta: dict, path: str) -> str:
    """Group key: one pick per map/demo."""
    demo = str(meta.get("demo_path") or "").strip()
    if demo:
        return demo
    return str(meta.get("map") or path).strip().lower()


def _match_card_pool(match: Match) -> list[tuple[str, dict]]:
    """Every high/medium card on disk for a match — the selection pool."""
    match_slug = match_slug_from_url(match.url)
    root = ROOT / "backlog" / match_slug
    cards: list[tuple[str, dict]] = []
    for bucket in ("high", "medium"):
        folder = root / bucket
        if not folder.is_dir():
            continue
        for path in sorted(folder.glob("*.json")):
            try:
                meta = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            cards.append((str(path.relative_to(ROOT)).replace("\\", "/"), meta))
    return cards


def _candidate_cards(match: Match, indexes: dict | None = None,
                     pool: list[tuple[str, dict]] | None = None,
                     rank=_card_rank) -> list[str]:
    """The single best card for a match — one upload slot per series.

    One card per *map* let a two-map series eat the whole 2/day upload
    budget (9z vs NAVI took both slots on 2026-10-06 while spirit vs mouz and
    vitality vs falcons waited), so the cap is per match: the best-predicted
    POV of the series across its maps wins the slot.

    ``pool`` lets the caller narrow the candidates BEFORE this pick, so a
    rejected top card cannot take the whole match down with it.
    """
    cards = _match_card_pool(match) if pool is None else pool
    selected = select_best_card(cards, rank)
    for path, meta in selected:
        print(
            f"[pick] {meta.get('player')} {meta.get('map')} "
            f"rating={meta.get('rating')} rank={rank(meta)} ({path})",
            flush=True,
        )
    return [path for path, _ in selected]


def select_best_per_map(
    cards: list[tuple[str, dict]],
    rank=_card_rank,
) -> list[tuple[str, dict]]:
    """Best card per map/demo by ``rank`` (ties: smaller path wins)."""
    best: dict[str, tuple[str, dict]] = {}
    for path, meta in cards:
        if not str(meta.get("map", "")).strip():
            continue
        key = _map_group(meta, path)
        cur = best.get(key)
        if cur is None:
            best[key] = (path, meta)
            continue
        score, cur_score = rank(meta), rank(cur[1])
        if score > cur_score or (score == cur_score and path < cur[0]):
            best[key] = (path, meta)
    return [best[key] for key in sorted(best)]


def select_best_card(
    cards: list[tuple[str, dict]],
    rank=_card_rank,
) -> list[tuple[str, dict]]:
    """Single best card across maps (compat wrapper)."""
    per_map = select_best_per_map(cards, rank)
    if not per_map:
        return []
    # callers expecting one card per group get the best across maps
    per_map.sort(key=lambda item: tuple(-v for v in rank(item[1])) + (item[0],))
    return [per_map[0]]


def _star_eligible(nick: str) -> tuple[bool, str]:
    """FACEIT-style POV gate: demand star >= 1.40 with sample evidence.

    Same rule as the FACEIT notable picker (``is_good_faceit_pov``): star OR
    breakout OR a fresh early POV trend. Fail-closed — absent/stale evidence
    does not qualify, so a
    dead star refresh narrows the gate instead of letting every rating >= 1.0
    POV through.
    """
    from cs2archive import scoring
    from cs2archive.faceit.scrape_notable import FACEIT_STAR_FLOOR

    # HLTV ratings cells carry padding (``' donk '``), which would miss the
    # index key and silently drop an eligible POV as "no demand index".
    nick = str(nick or "").strip(" \t\r\n\u00a0\u200b")
    star, spike, index, supported, _pi = scoring.demand_eligibility(
        nick, star_floor=FACEIT_STAR_FLOOR)
    if star or spike or scoring.early_pov_trend(nick):
        return True, ""
    if index is None:
        return False, "no demand index"
    return False, f"star {float(index):.2f}" + (
        "" if supported else " (no sample evidence)")


def _log_pool(match: Match, pool: list[tuple[str, dict]]) -> None:
    """Report what the retired star gate would have dropped (visibility only).

    The gate used to *filter* on this predicate and discarded 90% of the card
    pool (219 of 2260 cards, 8 of 143 players) on a signal with no
    player-level predictive power. It now only ranks (``_card_rank``), so the
    pool is logged rather than narrowed.
    """
    if not pool:
        return
    dropped: list[str] = []
    for path, meta in pool:
        nick = str(meta.get("player") or "").strip()
        ok, why = _star_eligible(nick)
        if not ok:
            dropped.append(f"{nick or path} ({why})")
    if dropped:
        print(
            f"[pool] {match.match_id}: {len(dropped)}/{len(pool)} POV(s) below the "
            "old star gate — ranked, not dropped: " + "; ".join(dropped),
            flush=True,
        )


def _load_score_indexes() -> dict:
    """Star/demand indexes used for HLTV ordering (lazy import: keeps --status fast)."""
    from cs2archive.hltv.score_cards import load_indexes

    return load_indexes()


def _resolve_indexed_team(name: str, index: dict[str, float]) -> str:
    """Index key for a slug team name, tolerating HLTV's glued-on event words.

    ``_slug_teams`` leaves the event on team 2 ("tyloo esl pro league season
    24"), which no index key matches; fall back to the longest index key
    contained in the name. Resolved here rather than left to
    ``team_demand_points`` so the raw and the highlight lookups agree on one
    canonical name.
    """
    text = str(name or "").casefold()
    if not text or not index:
        return name
    keys = {str(key).casefold(): str(key) for key in index if str(key).strip()}
    if text in keys:
        return keys[text]
    best = ""
    for key_text, key in keys.items():
        if key_text in text and len(key_text) > len(best):
            best = key
    return best or name


def _match_demand_points(match: Match, indexes: dict | None = None) -> int:
    """Fixture demand chip — both teams' demand plus recent highlight views.

    Ordering happens *before* ``create_backlog`` runs, so only what the team
    and highlight indexes know about the fixture is available here.
    """
    indexes = indexes if indexes is not None else _load_score_indexes()
    team_demand = indexes.get("team_demand") or {}
    left = _resolve_indexed_team(match.team1, team_demand)
    right = _resolve_indexed_team(match.team2, team_demand)
    points = team_demand_points(left, team_demand)
    points += team_demand_points(right, team_demand)
    points += match_highlight_bonus(left, right, indexes.get("fixtures") or [])
    return points


def order_matches_by_demand(
    matches: list[Match], indexes: dict | None = None,
) -> list[Match]:
    """Best fixture first, so the day's slots go to the biggest draw."""
    if not matches:
        return []
    indexes = indexes if indexes is not None else _load_score_indexes()
    ranked = sorted(
        matches,
        key=lambda item: (-_match_demand_points(item, indexes), item.match_id),
    )
    top = ranked[0]
    print(
        f"[order] {len(ranked)} match(es) by demand chips — top: {top.match_id} "
        f"{top.team1} vs {top.team2} ({_match_demand_points(top, indexes)})",
        flush=True,
    )
    return ranked


def _prune_queue(cards: list[str], indexes: dict | None = None) -> list[str]:
    groups: dict[str, list[tuple[str, dict]]] = {}
    passthrough: list[str] = []
    for path in cards:
        full = ROOT / path
        try:
            meta = json.loads(full.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            passthrough.append(path)
            continue
        if _is_faceit_card(path, meta):
            group = str(meta.get("faceit_match_id") or "").strip() or path
        else:
            group = _map_group(meta, path)
            base = (
                str(meta.get("hltv_url") or "").strip()
                or str(full.parent.parent)
            )
            group = f"{base}#{group}"
        groups.setdefault(group, []).append((path, meta))
    selected = [
        path
        for group in groups.values()
        for path, _ in select_best_card(group)
    ]
    return passthrough + selected


def sort_card_records(cards: list[tuple[str, dict]], *,
                      trending_players: set[str] | None = None) -> list[str]:
    """Fresh trending players first, then rating desc and deterministic path."""
    trending_players = trending_players or set()
    def key(record: tuple[str, dict]) -> tuple:
        path, meta = record
        return (str(meta.get("player") or "").strip().casefold() not in trending_players,
                -_rating(meta), path)

    return [path for path, _ in sorted(cards, key=key)]


def _rank_queue_unified(cards: list[str], indexes: dict | None = None) -> list[str]:
    """Order the day's queue with the shared cross-stream selector.

    Rating alone ranked a closed-qualifier fixture above every FACEIT pug game
    (2026-11-18: `susp` in HEROIC vs PARIVISION was rendering while FACEIT
    notables sat held), because the two streams have incomparable raw scales.
    ``cs2archive.selection.rank`` z-scores each stream against its own peers in
    this pool and orders the result: measured on our own channel at 0.586
    precision@K pooled, against 0.483 tournament-only and 0.172 pug-only.

    Stream scores are the shipped, already-validated scorers — the pug
    ``_pattern_score`` (0.722) and the fixture team-demand points — so this
    function only decides *cross-stream order*, never a stream's own ranking.
    """
    from cs2archive.faceit.create_pug_backlog import _pattern_score, PugCandidate
    from cs2archive.selection import Candidate, rank

    indexes = indexes if indexes is not None else {}
    team_demand = indexes.get("team_demand") or {}
    reference = _selector_reference()

    candidates: list[Candidate] = []
    passthrough: list[str] = []
    tiebreak: dict[str, tuple[float, str]] = {}

    for path in cards:
        try:
            meta = json.loads((ROOT / path).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            passthrough.append(path)
            continue

        tiebreak[path] = (-_rating(meta), path)
        if _is_faceit_card(path, meta):
            cand = PugCandidate(
                player=str(meta.get("player") or ""),
                faceit_nick=str(meta.get("faceit_nickname") or meta.get("player") or ""),
                player_id=str(meta.get("faceit_id") or ""),
                match_id=str(meta.get("faceit_match_id") or ""),
                map=str(meta.get("map") or ""),
                kills=_int(meta.get("kills")),
                deaths=_int(meta.get("deaths")),
                rating=_rating(meta),
                score=str(meta.get("score") or ""),
            )
            candidates.append(Candidate(stream="pug", score=_pattern_score(cand),
                                        payload=path, key=path))
            continue

        teams = meta.get("teams") or []
        if not teams:
            # HLTV cards do not store teams; the fixture is in the card slug.
            teams = _teams_from_card_path(path)
        points = 0
        for team in teams:
            points += team_demand_points(_resolve_indexed_team(team, team_demand), team_demand)
        if not points:
            # No team-demand evidence. Fall back to the stream's historical mean
            # (z = 0, a neutral fixture) rather than the card's rating: the raw
            # units would be rating-vs-demand-points, which after z-scoring
            # against the demand reference flattens every unindexed fixture to
            # the same value instead of ranking it.
            points = reference.get("tournament", (0.0, 1.0))[0]
        candidates.append(Candidate(stream="tournament", score=float(points),
                                    payload=path, key=path))

    # rank() orders by z only, so equal z (a single-stream pool, or two equal
    # scores) would come back in insertion order. Group by z and break ties the
    # old way - rating desc, then path - so ordering stays deterministic.
    groups: dict[float, list[str]] = {}
    for cand in rank(candidates, reference=reference):
        groups.setdefault(round(cand.rank, 9), []).append(cand.payload)
    ordered: list[str] = []
    for z in sorted(groups, reverse=True):
        ordered.extend(sorted(groups[z], key=lambda p: tiebreak.get(p, (0.0, p))))
    return ordered + passthrough


def _selector_reference() -> dict[str, tuple[float, float]]:
    """Historical ``(mean, sd)`` per stream, for pools with a single candidate.

    Written by the selector benchmark/refresh from local history:
    ``pug`` over every roster FACEIT game's pattern score, ``tournament`` over
    the HLTV match universe's fixture team-demand points. Without it a lone
    FACEIT game z-scores to 0 and can never outrank a multi-fixture HLTV pool.
    Missing file = empty reference, which keeps the old pool-only behaviour.
    """
    path = ROOT / ".data" / "selector_reference.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    out: dict[str, tuple[float, float]] = {}
    for stream, stats in (data or {}).items():
        try:
            mean = float(stats["mean"])
            sd = float(stats["sd"]) or 1.0
        except (TypeError, KeyError, ValueError):
            continue
        out[str(stream)] = (mean, sd)
    return out


def _int(value) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0


def _teams_from_card_path(path: str) -> list[str]:
    """(team1, team2) out of ``<player>-<map>-<id>-<team1>-vs-<team2>-<slug>.json``."""
    stem = Path(path).stem
    parts = stem.split("-")
    for i, part in enumerate(parts):
        if part == "vs" and i > 0 and i + 1 < len(parts):
            return [parts[i - 1], parts[i + 1]]
    return []


def _is_qualifier_event(event_name: str) -> bool:
    """True for open/closed qualifier events, which must not be auto-followed.

    The listener follows "today/yesterday's notable results" and switched to
    ``PGL Cluj-Napoca 2027 Closed Qualifier`` on 2026-11-18, which then filled
    the queue with qualifier fixtures and vetoed the FACEIT track for as long
    as any of them was live. A qualifier is not the event worth a daily slot.
    """
    text = (event_name or "").casefold()
    return "qualifier" in text or "qualifiers" in text


def _sort_queue(cards: list[str], indexes: dict | None = None) -> list[str]:
    from cs2archive import scoring
    from cs2archive.faceit.pov_trends import read_early_trend
    payload = scoring.load_demand_payload()
    now = datetime.now(timezone.utc)
    records: list[tuple[str, dict]] = []
    passthrough: list[str] = []
    for path in cards:
        try:
            meta = json.loads((ROOT / path).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            passthrough.append(path)
            continue
        records.append((path, meta))
    trending = {str(meta.get("player") or "").strip().casefold() for _, meta in records
                if read_early_trend(payload, str(meta.get("player") or ""), now)}
    ranked = _rank_queue_unified([path for path, _ in records], indexes)
    ranked += passthrough
    # Fresh early-trend players jump the queue (the one signal the model has no
    # feature for), then the unified cross-stream order decides the rest.
    meta_by_path = dict(records)
    def _is_trending(card: str) -> bool:
        meta = meta_by_path.get(card) or {}
        return str(meta.get("player") or "").strip().casefold() in trending

    return [c for c in ranked if _is_trending(c)] +            [c for c in ranked if not _is_trending(c)]


def _child_env() -> dict[str, str]:
    """Give direct script launches the same import path as the repo launcher.

    The repo root is enough: cs2archive is installed (editable), so children launched as
    ``python cs2archive/<bucket>/<script>.py`` inherit the package without a scripts/ entry.
    """
    env = os.environ.copy()
    paths = [str(ROOT)]
    existing = env.get("PYTHONPATH")
    if existing:
        paths.append(existing)
    env["PYTHONPATH"] = os.pathsep.join(paths)
    return env


def _enqueue(state: State, cards: list[str], indexes: dict | None = None) -> None:
    queued = set(state.data["queue"])
    for card in cards:
        if card not in queued:
            state.data["queue"].append(card)
            queued.add(card)
    state.data["queue"] = _sort_queue(state.data["queue"], indexes=indexes)


def _local_day() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def _daily(state: State) -> dict:
    day = _local_day()
    daily = state.data.setdefault("daily", {"day": None, "completed": []})
    if daily.get("day") != day:
        daily["day"] = day
        daily["completed"] = []
        daily["faceit_queued"] = []
        daily["faceit_attempted"] = False
    return daily


def _slots_left(state: State) -> int:
    return max(0, DAILY_UPLOAD_LIMIT - len(_daily(state).get("completed") or []))


def _queue_room(state: State) -> int:
    return max(0, _slots_left(state) - len(state.data.get("queue") or []))


def _is_faceit_card(path: str, meta: dict | None = None) -> bool:
    if meta and (meta.get("is_faceit") or meta.get("faceit_match_id")):
        return True
    norm = path.replace("\\", "/")
    return norm.startswith("backlog/faceit/") or norm.startswith("faceit/")


def _pipeline_lock_held() -> bool:
    """True while another pipeline holds ``.pipeline/pipeline.lock``.

    A restarted listener used to spawn a second pipeline while the first was
    still rendering — an orphaned pipeline child outlives a killed daemon —
    and got back ``PIPELINE_ALREADY_RUNNING``. The drain loop treated that as a
    HARD FAIL, so three restarts later the wrapper's retry cap gave up and the
    listener stopped dead while a perfectly healthy render held the lock
    (2026-10-13 00:53: a MaiL09 FACEIT render was in step 4). A held lock is
    "another render is in flight", not a bug to fix: hold the queue and wait.
    """
    path = ROOT / ".pipeline" / "pipeline.lock"
    try:
        fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o644)
    except OSError:
        return False
    try:
        if os.name == "nt":
            import msvcrt
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            except OSError:
                return True
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            # POSIX: same nonblocking probe as the Windows byte-range lock.
            import fcntl
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return True
            fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    except (ImportError, OSError):
        return False
    finally:
        os.close(fd)


def _next_card(queue: list[str], hltv_busy: bool) -> str | None:
    """Next card to render. The unified cross-stream ranking decides order.

    This used to hold every FACEIT card while an HLTV fixture was live or within
    ``FACEIT_HORIZON``, on the theory that a pug game must not preempt a
    tournament fixture (2026-10-11: the second slot went to a FACEIT POV at 03:56
    while two ESL Pro League semifinal cards waited). ``cs2archive.selection``
    measured that premise and rejected it — pug and tournament POVs earn
    comparable views (LIM 2348 vs 2010, EDCS 342 vs 332, imfcnd 15866 vs 11393) —
    so the queue order (z-scored across both streams) decides instead of the
    calendar. Keeping the hold meant FACEIT never ran at all from 2026-11-16 to
    18 whenever the tracked HLTV event had anything scheduled.

    ``hltv_busy`` is kept in the signature: callers still compute it, and
    ``_next_card`` is the one place a future policy would re-impose a hold.
    """
    del hltv_busy          # ordering, not the fixture calendar, decides
    return queue[0] if queue else None


def should_poll_faceit(state: State, now: datetime | None = None,
                       *, hltv_busy: bool = False) -> bool:
    """FACEIT polls whenever slots remain and the scrape interval has passed.

    The HLTV-window veto is gone: the unified selector ranks both streams on one
    scale, and the measured view parity (see ``_next_card``) does not justify
    suppressing a whole stream for a calendar window.
    """
    del hltv_busy          # kept for callers; ordering decides, not the calendar
    if _slots_left(state) <= 0:
        return False
    now = now or datetime.now()
    last = _daily(state).get("faceit_last_scrape")
    if last:
        try:
            when = datetime.fromisoformat(last)
        except ValueError:
            when = None
        else:
            if now - when < FACEIT_SCRAPE_INTERVAL:
                return False
    return True


def _faceit_window_hours(last_raw: str | None, now: datetime) -> int:
    """Lookback hours for this FACEIT scrape, anchored at the LAST scrape.

    Two bugs hid the 2026-11-18 m0NESY Ancient 30-13 POV while LIM-CS POV
    published it:

    1. The lookback used to be anchored at ``now``. Each window was correct in
       isolation, but consecutive windows only overlap at the END, never the
       past - the 13:00 scrape covered 12:00-13:00, the 13:15 scrape
       12:15-13:15, and the 11:16 game behind both was invisible forever.
       Anchoring at the last scrape makes the windows tile with no gaps.
    2. The 24h cap stranded anything older than a day after an outage; games
       do not become less publishable because our scanner was down. The cap
       now matches the picker's 72h content horizon.

    The +1h margin covers the previous scrape's own runtime.
    """
    if not last_raw:
        return FACEIT_PICK_HOURS
    try:
        last = datetime.fromisoformat(last_raw)
    except ValueError:
        return FACEIT_PICK_HOURS
    elapsed = (now - last).total_seconds() / 3600
    # The +1 margin covers the previous scrape's own runtime, but the lookback
    # alone is not what tiles the timeline: discover_faceit_tracks must anchor
    # its "hours" window AT `last`, not at now. That is enforced by
    # _faceit_window_anchor() below; keeping both in one module so they cannot
    # drift apart.
    return min(FACEIT_MAX_WINDOW_HOURS, max(FACEIT_PICK_HOURS, int(elapsed) + 1))


def _faceit_window_anchor(last_raw: str | None, now: datetime) -> datetime:
    """The timestamp a FACEIT scrape must scan FROM (inclusive).

    Windows tile only if each scrape covers [last_scrape, now] - measured from
    the last scrape, not from now. With the old now-anchoring, the 13:00 scrape
    on 2026-11-18 covered 12:00-13:00, the 13:15 scrape covered 12:15-13:15,
    and m0NESY's 11:16 game behind both was never seen by any scrape.
    """
    floor = now - timedelta(hours=FACEIT_MAX_WINDOW_HOURS)
    if not last_raw:
        return floor
    try:
        last = datetime.fromisoformat(last_raw)
    except ValueError:
        return floor
    # Coverage = whichever reaches FURTHER back:
    # - last scrape minus its runtime margin: tiles the timeline when scrapes
    #   run normally (a game finishing during a scrape is not lost);
    # - the max-window floor: covers the daemon being DOWN before this scrape.
    #   The m0NESY Ancient 30-13 game at 11:16 sat 1h44 before the 13:00 first
    #   scrape after the outage; a last-anchored window alone orphans it.
    margin = last - timedelta(hours=1)
    return margin if margin <= floor else floor


async def _maybe_queue_faceit(args, state: State, indexes: dict | None) -> None:
    room = _queue_room(state)
    if room <= 0:
        return
    daily = _daily(state)
    now = datetime.now()
    last_raw = daily.get("faceit_last_scrape")
    hours = _faceit_window_hours(last_raw, now)
    anchor = _faceit_window_anchor(last_raw, now)
    if args.dry_run:
        # Never persist the scrape timestamp from a dry run (it advances
        # the 15-min cooldown and suppresses the next real scrape).
        print("[faceit-notable] would scrape FACEIT for watchable POVs "
              f"(up to {room})",
              flush=True)
        state.save()
        return
    daily["faceit_last_scrape"] = now.isoformat()
    # Upload-respawn ledger: a pipeline-completed card is never re-run (a
    # second run double-appends completed and burns a slot). Re-spawn its
    # upload console only when the last spawn is old enough to be dead — a
    # live console racing this one would double-upload the same video
    # (upload_pending.py has no single-instance lock).
    done_today = set(daily.get("completed") or [])
    spawns = dict(daily.get("faceit_upload_spawns") or {})
    for card in list(daily.get("faceit_queued") or []):
        if card not in done_today:
            continue
        rec = spawns.get(card) or {}
        at = rec.get("at")
        if at:
            try:
                age = (now - datetime.fromisoformat(at)).total_seconds()
            except ValueError:
                at = None
            if at is not None and (
                    age < UPLOAD_REDEAD_SECONDS
                    or int(rec.get("count") or 0) >= FACEIT_UPLOAD_SPAWN_CAP):
                continue
        _start_upload_after_pipeline(card, args.dry_run)
        spawns[card] = {
            "at": now.isoformat(),
            "count": int(rec.get("count") or 0) + 1,
        }
    daily["faceit_upload_spawns"] = spawns
    # No day guard: every scrape may queue whatever the quality gate
    # passes, up to the remaining daily room. Repeats are suppressed by
    # the persisted used ids inside discover_faceit_tracks, and room
    # shrinks as the queue fills, so this cannot append unbounded picks.
    print(
        f"[faceit-notable] scraping last {hours}h for watchable POVs "
        f"(up to {room})",
        flush=True,
    )
    picks, hl_lobbies = await discover_faceit_tracks(
        n=room,
        hours=hours,
        since=anchor,
        skip_youtube_demand=True,
    )
    if not getattr(args, "faceit_highlights", False):
        print("[faceit-highlight] disabled (pass --faceit-highlights to enable), "
              "skipping",
              flush=True)
    for lob in hl_lobbies[:HIGHLIGHT_PER_SCRAPE]:
        if not getattr(args, "faceit_highlights", False):
            break
        demo = await asyncio.to_thread(
            download_faceit_demo, lob["match_id"], lob.get("map") or "")
        if demo is None:
            print(
                f"[faceit-highlight] no demo yet for {lob['match_id']}, "
                f"retrying next scrape",
                flush=True,
            )
            continue
        record_highlight_lobby(lob, demo)
        remember_highlight_lobbies([lob])
        print(
            f"[faceit-highlight] recorded {lob['match_id']} "
            f"({','.join(lob.get('pros', []))} "
            f"{lob.get('map')} {lob.get('score')})",
            flush=True,
        )
    if not picks:
        print("[faceit-notable] no watchable FACEIT POVs this scrape",
              flush=True)
        state.save()
        return
    for pick in picks:
        print(
            f"[faceit-notable] pick {pick.get('player')} "
            f"{pick.get('kills')}/{pick.get('deaths')} "
            f"K/D {pick.get('kd')} ADR {pick.get('adr')} "
            f"{pick.get('map')} [{pick.get('match_id')}]",
            flush=True,
        )
    missing = [pick for pick in picks if rel_card_for_pick(pick) is None]
    if missing:
        await asyncio.to_thread(download_and_backlog, missing)
    done = _completed_faceit_keys()
    cards: list[str] = []
    queued_picks: list[dict] = []
    for pick in picks:
        card = rel_card_for_pick(pick)
        if not card:
            print(
                f"[faceit-notable] no backlog card for {pick.get('player')} "
                f"{pick.get('match_id')}",
                flush=True,
            )
            continue
        if done and _faceit_dup_of_completed(card, done):
            print(
                f"[faceit-notable] already uploaded "
                f"{pick.get('player')} {pick.get('match_id')}",
                flush=True,
            )
            _delete_dup_card(card)
            continue
        cards.append(card)
        queued_picks.append(pick)
        if len(cards) >= room:
            break
    remember_picks(queued_picks)
    queued = list(daily.get("faceit_queued") or [])
    for card in cards:
        if card not in queued:
            queued.append(card)
    daily["faceit_queued"] = queued
    if cards:
        _enqueue(state, cards, indexes)
        print(f"[faceit-notable] queued {len(cards)} watchable card(s)",
              flush=True)
    else:
        print("[faceit-notable] no FACEIT cards to queue", flush=True)
    state.save()


def _run_backlog(match: Match, dry_run: bool, retries: int = 3) -> bool:
    cmd = [sys.executable, str(ROOT / "cs2archive/pov/create_backlog.py"), match.url]
    if dry_run:
        print(f"[backlog] {' '.join(cmd)}", flush=True)
        return True
    for attempt in range(1, retries + 1):
        print(f"[backlog] attempt {attempt}/{retries}: {' '.join(cmd)}",
              flush=True)
        if subprocess.run(cmd, cwd=ROOT, env=_child_env()).returncode == 0:
            return True
        if attempt < retries:
            delay = 30 * attempt
            print(f"[backlog] failed; retrying in {delay}s", flush=True)
            time.sleep(delay)
    return False


def _run_pipeline(card: str, dry_run: bool, tune: list[str] | None = None) -> bool:
    """Run one card's pipeline. *tune* is extra CLI for it (render knobs).

    The pipeline has always accepted --batches / --hook-timeout / --hook-retries
    and forwarded them to render_pov.py, but the listener used to spawn it bare,
    leaving the 2-attempt default as the only option. The vanilla-viewer flake
    ("Game error") regularly eats the first launch, and on 2026-10-25 it ate
    both attempts on two cards in a row: the listener hard-failed three times
    and gave up on a machine where the very next retry rendered fine.
    """
    cmd = [sys.executable, str(ROOT / "cs2archive/pov/pipeline.py"),
           "--backlog", str(ROOT / card),
           # The listener owns the upload spawn (daily-slot ledger + spawn
           # bookkeeping), so the pipeline must not spawn its own.
           "--no-upload"]
    cmd += list(tune or [])
    print(f"[pipeline] {' '.join(cmd)}", flush=True)
    if dry_run:
        return True
    return subprocess.run(cmd, cwd=ROOT, env=_child_env()).returncode == 0


def _finish_card(state: State, card: str, *, dry_run: bool) -> None:
    """Report the upload spawn and, unless *dry_run*, consume the card.

    A dry run must change NOTHING. This bookkeeping used to run regardless of
    ``dry_run``: a ``--dry-run`` cycle printed ``[upload] would spawn …`` and
    then drained the queue, marked never-rendered POVs completed and spent the
    day's upload slots — two POVs were silently lost that way on 2026-10-20
    (kyousuke Anubis, molodoy Cache, neither of which had been rendered).
    """
    _start_upload_after_pipeline(card, dry_run)
    if dry_run:
        return
    state.data["queue"].remove(card)
    daily = _daily(state)
    daily.setdefault("completed", []).append(card)
    if _is_faceit_card(card):
        # Record the spawn so the upload-respawn ledger knows the first spawn
        # time (a live console racing a respawn would double-upload the same
        # video).
        spawns = daily.setdefault("faceit_upload_spawns", {})
        prev = spawns.get(card) or {}
        spawns[card] = {
            "at": datetime.now().isoformat(),
            "count": int(prev.get("count") or 0) + 1,
        }
    for record in state.data["matches"].values():
        if card in record.get("cards", []):
            record.setdefault("completed_cards", []).append(card)
            record["status"] = "completed"
    state.save()


def _render_tune(args) -> list[str]:
    """Render knobs the operator set on the listener, as pipeline CLI.

    Only non-None flags are forwarded, so an unconfigured listener keeps the
    pipeline's own defaults (this is how --hook-retries 4 gets through).
    """
    tune: list[str] = []
    for flag, value in (("--batches", getattr(args, "batches", None)),
                        ("--hook-timeout", getattr(args, "hook_timeout", None)),
                        ("--hook-retries", getattr(args, "hook_retries", None))):
        if value is not None:
            tune += [flag, str(value)]
    return tune


def _run_id_from_name(name: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]", "_", name)[:80].strip("_")


def _youtube_run_id_for_meta(meta: dict) -> str | None:
    """Same ``run_id`` pipeline.py uses for ``youtube/{run_id}_overlay/``."""
    player = (meta.get("player") or "").strip()
    map_name = (meta.get("map") or "").strip()
    if not player or not map_name:
        return None
    demo_path = Path(meta.get("demo_path") or "")
    is_faceit = bool(meta.get("is_faceit")) or bool(meta.get("faceit_match_id"))
    if is_faceit:
        match_id = meta.get("faceit_match_id") or (
            demo_path.stem.split(" - ")[0] if demo_path.name else "faceit"
        )
        slug = match_id
    else:
        hltv_url = meta.get("hltv_url") or ""
        match_id = match_id_from_url(hltv_url)
        if not match_id:
            return None
        slug = hltv_url.rstrip("/").split("/")[-1]
    dem_stem = demo_path.stem if demo_path.name else slug
    return _run_id_from_name(f"{match_id}_{dem_stem}_{player}_{map_name}")


def _is_youtube_pending(meta: dict) -> bool:
    return not (meta.get("upload_status") == "completed" and meta.get("youtube_id"))


def _pending_upload_metas(card: str, *, root: Path = ROOT) -> list[Path]:
    """Overlay meta for this card, else raw. Never scans ``youtube/``."""
    try:
        meta = json.loads((root / card).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    run_id = _youtube_run_id_for_meta(meta)
    if not run_id:
        return []
    overlay = root / "youtube" / f"{run_id}_overlay" / "upload_meta.json"
    raw = root / "youtube" / run_id / "upload_meta.json"
    chosen = overlay if overlay.exists() else raw
    if not chosen.exists():
        return []
    try:
        data = json.loads(chosen.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    video = data.get("video_path")
    if not _is_youtube_pending(data):
        return []
    if not video or not Path(video).exists():
        return []
    return [chosen]


def _upload_cmd(meta_path: Path) -> list[str] | None:
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    video = data.get("video_path")
    if not video or not Path(video).exists():
        return None
    cmd = [
        sys.executable, "-u",
        str(ROOT / "cs2archive/upload/upload_pending.py"),
        "--dir", str(meta_path.parent),
        "--limit", "1",
    ]
    return cmd


def _spawn_upload_terminal(cmd: list[str], dry_run: bool) -> None:
    """Fire-and-forget: new console, listener does not wait."""
    from cs2archive.upload.spawn_upload import spawn_upload_terminal

    spawn_upload_terminal(cmd, dry_run=dry_run)


def _start_upload_after_pipeline(card: str, dry_run: bool) -> None:
    if dry_run:
        print(f"[upload] would spawn upload_pending.py for {card}", flush=True)
        return
    metas = _pending_upload_metas(card)
    if not metas:
        print(f"[upload] no pending meta for {card}", flush=True)
        return
    for meta_path in metas:
        cmd = _upload_cmd(meta_path)
        if not cmd:
            print(f"[upload] skip (no video): {meta_path}", flush=True)
            continue
        _spawn_upload_terminal(cmd, dry_run=False)


def _completed_faceit_keys() -> set[tuple]:
    """(player, demo stem, kills, deaths) for FACEIT cards with a completed upload.

    FACEIT rooms can re-appear under a new room id for the same game (or a
    failed download can fall back to an already-used demo). Those dup cards
    get a new ``faceit_match_id`` so the run-id lookup misses — match them
    by player + demo file + scoreline instead."""
    keys: set[tuple] = set()
    for base in (ROOT / "backlog" / "faceit",):
        if not base.is_dir():
            continue
        for path in base.rglob("*.json"):
            try:
                meta = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not (meta.get("is_faceit") or meta.get("faceit_match_id")):
                continue
            run_id = _youtube_run_id_for_meta(meta)
            if not run_id:
                continue
            for sub in (f"{run_id}_overlay", run_id):
                try:
                    data = json.loads(
                        (ROOT / "youtube" / sub / "upload_meta.json")
                        .read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                if (data.get("upload_status") == "completed"
                        and data.get("youtube_id")):
                    keys.add(_faceit_dup_key(meta))
    return keys


def _faceit_dup_key(meta: dict) -> tuple:
    return (
        str(meta.get("player") or "").casefold(),
        str(Path(meta.get("demo_path") or "").stem).casefold(),
        str(meta.get("kills") or ""),
        str(meta.get("deaths") or ""),
    )


def _faceit_dup_of_completed(card: str, keys: set[tuple]) -> bool:
    try:
        meta = json.loads((ROOT / card).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    if not _is_faceit_card(card, meta):
        return False
    return _faceit_dup_key(meta) in keys


def _own_run_completed(meta: dict) -> bool:
    """This card's own run id already has a completed upload."""
    run_id = _youtube_run_id_for_meta(meta)
    if not run_id:
        return False
    for sub in (f"{run_id}_overlay", run_id):
        try:
            data = json.loads(
                (ROOT / "youtube" / sub / "upload_meta.json")
                .read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if (data.get("upload_status") == "completed"
                and data.get("youtube_id")):
            return True
    return False


def _delete_dup_card(card: str) -> None:
    """Remove a dup-of-uploaded card plus its stale render state.

    Keeps the file when the card itself is the source of the completed
    upload (caller still drops it from the queue) — only true dups
    (new room id, no own upload) lose their file."""
    try:
        meta = json.loads((ROOT / card).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        meta = {}
    if meta and _own_run_completed(meta):
        print(f"[queue-clean] already uploaded, leaving source card: {card}",
              flush=True)
        return
    print(f"[queue-clean] already uploaded, deleting dup: {card}", flush=True)
    try:
        (ROOT / card).unlink()
    except OSError:
        pass
    player = str(meta.get("player") or "").strip()
    dem_stem = str(Path(meta.get("demo_path") or "").stem)
    if player and dem_stem:
        from cs2archive.paths import pov_dir, purge_pov_dir
        renders = pov_dir(dem_stem, player)
        if renders.is_dir():
            purge_pov_dir(renders)
    run_id = _youtube_run_id_for_meta(meta) if meta else None
    if run_id:
        pipe = ROOT / ".pipeline"
        if pipe.is_dir():
            for path in pipe.glob(f"{run_id}*"):
                try:
                    path.unlink()
                except OSError:
                    pass


def _clean_queue_on_start(state: State) -> None:
    """Startup sweep: drop missing cards and dups of completed uploads.

    Runs on every launch so a restart never re-renders an already-uploaded
    POV (e.g. same FACEIT game re-scraped under a new room id)."""
    queue = list(state.data.get("queue") or [])
    if not queue:
        return
    done = _completed_faceit_keys()
    kept: list[str] = []
    for card in queue:
        if not (ROOT / card).exists():
            print(f"[queue-clean] missing card, dropping: {card}", flush=True)
            continue
        if done and _faceit_dup_of_completed(card, done):
            _delete_dup_card(card)
            continue
        kept.append(card)
    if len(kept) != len(queue):
        state.data["queue"] = kept
        state.save()


def _retry_ready(record: dict) -> bool:
    retry_at = record.get("next_retry_at")
    if not retry_at:
        return True
    try:
        return datetime.now(timezone.utc).timestamp() >= datetime.fromisoformat(
            retry_at).timestamp()
    except ValueError:
        return True


def _schedule_retry(record: dict, error: str) -> None:
    attempt = int(record.get("attempts", 1))
    delay = min(3600, 60 * (2 ** min(attempt - 1, 5)))
    record["status"] = "retry"
    record["last_error"] = error
    record["next_retry_at"] = datetime.fromtimestamp(
        time.time() + delay, timezone.utc).isoformat()


def initialize_result_baseline(state: State, matches: list[Match]) -> None:
    """Mark everything currently visible as historical and non-actionable."""
    current_ids = (
        {match.match_id for match in matches}
        | set(state.data["matches"].keys())
    )
    for record in state.data["matches"].values():
        record["status"] = "completed"
        record["last_error"] = None
    for match in matches:
        record = state.data["matches"].setdefault(match.match_id, {
            "match": asdict(match), "status": "completed",
            "attempts": 0, "last_error": None,
        })
        record["match"] = asdict(match)
        record["status"] = "completed"
    state.data["result_baseline_initialized"] = True
    state.data["result_baseline_ids"] = sorted(current_ids)
    state.data["queue"] = []
    state.data["baseline_at"] = _now()


def _actionable_matches(state: State, matches: list[Match]) -> list[Match]:
    """Return only newly appeared results or records that need retrying."""
    known = set(state.data.get("result_baseline_ids", []))
    demand_stamp = _demand_refresh_stamp()
    return [
        match for match in matches
        if match.match_id not in known
        or state.data["matches"].get(match.match_id, {}).get("status")
        in {"retry", "discovered"}
        or (demand_stamp and state.data["matches"].get(match.match_id, {}).get("status") == "completed"
            and state.data["matches"].get(match.match_id, {}).get("skip_reason") == "star gate"
            and state.data["matches"].get(match.match_id, {}).get("demand_checked_at") != demand_stamp)
    ]


def _demand_refresh_stamp() -> str:
    from cs2archive import scoring
    return str(scoring.load_demand_payload().get("updated_at") or "")


def _recheck_star_gated_match(state: State, match: Match, record: dict,
                             indexes: dict | None) -> None:
    """Revive a match the retired star gate skipped, from cached cards.

    State written before the gate was demoted still carries
    ``skip_reason == "star gate"``; those matches were dropped on a signal
    that does not predict views, so they are re-queued rather than left dead.
    """
    stamp = _demand_refresh_stamp()
    cards = _candidate_cards(match, indexes, pool=_match_card_pool(match))
    record["demand_checked_at"] = stamp
    if cards:
        _enqueue(state, cards, indexes)
        record.update(status="queued", cards=cards, last_error=None)
        record.pop("skip_reason", None)
        print(f"[demand-recheck] {match.match_id}: queued from new demand evidence", flush=True)


def _drain_queue(args, state: State, *, hltv_busy: bool) -> None:
    """Run the existing single-worker queue, with the same slot and lock guards."""
    while state.data["queue"] and _slots_left(state) > 0:
        if not args.dry_run and _pipeline_lock_held():
            print("[queue] another pipeline is rendering (lock held) — "
                  f"holding {len(state.data['queue'])} card(s) until it finishes",
                  flush=True)
            break
        card = _next_card(state.data["queue"], hltv_busy)
        if card is None:
            held = sum(1 for c in state.data["queue"] if _is_faceit_card(c))
            print(f"[hltv] match live or starting within "
                  f"{int(FACEIT_HORIZON.total_seconds() // 3600)}h — holding "
                  f"{held} FACEIT card(s)", flush=True)
            break
        if not args.dry_run and not (ROOT / card).exists():
            print(f"[queue] missing card, dropping: {card}", flush=True)
            state.data["queue"].remove(card)
            state.save()
            continue
        ok = _run_pipeline(card, args.dry_run, _render_tune(args))
        if not ok:
            for record in state.data["matches"].values():
                if card in record.get("cards", []):
                    record["status"] = "failed"
                    record["last_error"] = f"pipeline hard-failed for {card}"
            state.save()
            print(f"[queue] HARD FAIL pipeline for {card} — fix underlying bug, not skipping", flush=True)
            raise SystemExit(f"hard fail: pipeline failed for {card}")
        _finish_card(state, card, dry_run=args.dry_run)
        if args.dry_run:
            break
    if state.data["queue"] and _slots_left(state) <= 0:
        print(f"[daily] {DAILY_UPLOAD_LIMIT} uploads used for {_local_day()}, "
              f"holding {len(state.data['queue'])} queued card(s)", flush=True)


async def poll_once(args, state: State) -> None:
    event_url = args.event_url
    _daily(state)
    # Demand refreshes independently of match discovery. Reorder even when no
    # newly discovered card caused _enqueue, and let expired boosts fall away.
    state.data["queue"] = _sort_queue(state.data.get("queue") or [])
    # Persist rollover immediately: the on-disk ledger must not appear stuck
    # on yesterday while discovery or an ingest subprocess takes minutes.
    state.save()
    # Cached HLTV POVs need no network discovery to establish source precedence.
    # FACEIT-only queues still go through the live HLTV-window check below.
    if _slots_left(state) > 0 and _next_card(state.data["queue"], hltv_busy=True):
        print("[queue] ready HLTV POVs take priority over new acquisition", flush=True)
        _drain_queue(args, state, hltv_busy=True)
        return
    indexes = None if getattr(args, "results_order", False) \
        and not getattr(args, "star_gate", True) else _load_score_indexes()
    # Refresh on first use and whenever the cached copy went stale, so a
    # long-running listener (or one restarted weeks later) still gates on the
    # current top 20. --no-refresh-teams pins the cached list instead.
    if not state.data["teams"] or (args.refresh_teams and teams_stale(state)):
        html = await asyncio.to_thread(fetch_hltv_page_html, args.rankings_url,
                                        headless=False, wait_selector=None)
        teams = parse_top_teams(html)
        if not teams:
            raise RuntimeError("HLTV rankings page contained no team names")
        state.data["teams"] = teams
        state.data["teams_updated_at"] = _now()
        print(f"[teams] tracking: {', '.join(teams)}")

    now = datetime.now()
    today = now.date()
    # ``?date=`` is ignored by HLTV; one /results dump, filter by headline date.
    # Results are read BEFORE the event page: with no pinned --event-url the
    # tracked event is whatever these results are actually in.
    results_html = await asyncio.to_thread(
        fetch_hltv_page_html,
        f"{settings.hltv_base_url}/results",
        headless=False,
        wait_selector=".results-holder .result-con",
    )
    result_links = parse_match_links(
        results_html, on_dates={today, today - timedelta(days=1)})

    if event_url:
        # Pinned: the notable-team gate is scoped to this one event.
        event_html = await asyncio.to_thread(fetch_hltv_page_html, event_url,
                                             headless=False, wait_selector=None)
        event_ids = parse_event_match_ids(event_html)
        scheduled = parse_scheduled_matches(event_html)
        if not any(item.live or item.unix_ms for item in scheduled):
            tab = event_matches_url(event_url)
            if tab != event_url:
                tab_html = await asyncio.to_thread(
                    fetch_hltv_page_html, tab, headless=False, wait_selector=None)
                extra = parse_scheduled_matches(tab_html)
                if extra:
                    scheduled = extra
                event_ids |= parse_event_match_ids(tab_html)
        event_name = re.sub(
            r"[-_]+", " ",
            event_url.rstrip("/").rsplit("/", 1)[-1]).casefold()
        print(f"[event] pinned: {event_name}", flush=True)
    else:
        teams_lower = {team.casefold() for team in state.data["teams"]}
        notable_results = [
            match for match in result_links
            if match.team1.casefold() in teams_lower
            or match.team2.casefold() in teams_lower
        ]
        picked_name, resolved_url = auto_event(notable_results)
        if not picked_name:
            # Nothing notable to follow — keep the historical default rather
            # than tracking nothing at all, and say so loudly.
            event_url = DEFAULT_EVENT_URL
            event_html = await asyncio.to_thread(
                fetch_hltv_page_html, event_url, headless=False,
                wait_selector=None)
            event_ids = parse_event_match_ids(event_html)
            scheduled = parse_scheduled_matches(event_html)
            event_name = re.sub(
                r"[-_]+", " ",
                event_url.rstrip("/").rsplit("/", 1)[-1]).casefold()
            print("[event] auto: no notable result to follow; falling back "
                  f"to {event_name}", flush=True)
        else:
            event_url = resolved_url
            event_name = picked_name.casefold()
            event_ids: set[str] = set()
            scheduled = []
            if resolved_url:
                # Enrich with the event page's scheduled/live list so
                # hltv_next_12h still works in auto mode.
                event_html = await asyncio.to_thread(
                    fetch_hltv_page_html, resolved_url, headless=False,
                    wait_selector=None)
                event_ids = parse_event_match_ids(event_html)
                scheduled = parse_scheduled_matches(event_html)
            print(
                f"[event] auto-tracking: {picked_name} "
                f"({len(notable_results)} notable result(s) in "
                f"{today}/{today - timedelta(days=1)}"
                f"{'' if resolved_url else '; event page unresolved'})",
                flush=True,
            )
    state.data["event_url"] = event_url or f"auto:{event_name}"
    matches = select_matches(result_links, event_ids, state.data["teams"],
                             event_name)
    matches = list({match.match_id: match for match in matches}.values())
    hltv_busy = event_busy(scheduled, now)
    print(
        f"[poll] {len(matches)} notable completed event match(es); "
        f"hltv_next_12h={'yes' if hltv_busy else 'no'}; "
        f"{_slots_left(state)}/{DAILY_UPLOAD_LIMIT} upload slot(s) left",
        flush=True,
    )
    print(f"[schedule] {format_scheduled(scheduled, now)}", flush=True)
    if not state.data.get("result_baseline_initialized"):
        initialize_result_baseline(state, matches)
        state.save()
        print(f"[baseline] skipped {len(matches)} existing completed match(es)",
              flush=True)
    else:
        actionable = _actionable_matches(state, matches)
        if actionable and not getattr(args, "results_order", False):
            # Best fixture first: the day's slots are scarce (2/day, one per
            # match), and /results order is arbitrary.
            actionable = order_matches_by_demand(actionable, indexes)
        state.data["result_baseline_ids"] = sorted(
            set(state.data.get("result_baseline_ids", []))
            | {match.match_id for match in matches}
        )

        for match in actionable:
            record = state.data["matches"].setdefault(match.match_id, {
                "match": asdict(match), "status": "discovered",
                "attempts": 0, "last_error": None,
            })
            if record["status"] in {"queued", "running", "completed"}:
                continue
            if not _retry_ready(record):
                continue
            if record.get("skip_reason") == "star gate" and not args.dry_run:
                _recheck_star_gated_match(state, match, record, indexes)
                state.save()
                continue
            if _queue_room(state) <= 0:
                # The daily upload slots are spent — but acquisition must not
                # stop: keep downloading the demo, extracting it and building
                # cards so the next free slot has something to render. The card
                # is held in the queue by the drain loop below (which only runs
                # while slots remain) instead of being skipped entirely.
                print(f"[daily] {DAILY_UPLOAD_LIMIT}/day cap for uploads; "
                      f"acquiring {match.match_id} without a slot", flush=True)
            cards = _candidate_cards(match, indexes)
            if cards and _cards_already_uploaded(cards):
                # Cards exist AND each one's own run id has a completed upload.
                # A rebaseline plus a later results-page appearance must not
                # queue it again.
                print(
                    f"[backlog] already uploaded for {match.match_id}, "
                    f"not re-rendering",
                    flush=True,
                )
                _mark_existing_backlog_done(record, cards)
                state.save()
                continue
            reused_cards = bool(cards)
            if reused_cards:
                # Cards exist but nothing was uploaded (an earlier create_backlog
                # run, or a render that died before step 6). Queue the pick instead
                # of retiring the match - this shipped a grand final as "completed"
                # with zero videos (2400208, 2026-11-16). No need to rebuild them.
                print(
                    f"[backlog] cards exist but no completed upload for "
                    f"{match.match_id} - queueing from existing cards",
                    flush=True,
                )
            if not reused_cards:
                record["attempts"] += 1
                if not _run_backlog(match, args.dry_run, args.backlog_retries):
                    _schedule_retry(record, "create_backlog failed")
                    state.save()
                    continue
            # Rank the candidate POOL before the per-match pick. The demand
            # star used to filter here; it now only ranks (_card_rank), so the
            # pool is logged rather than narrowed.
            pool = _match_card_pool(match)
            rank = _card_rank if getattr(args, "star_gate", True) else _rating_rank
            if getattr(args, "star_gate", True) and not args.dry_run:
                record["demand_checked_at"] = _demand_refresh_stamp()
                _log_pool(match, pool)
            cards = _candidate_cards(match, indexes, pool=pool, rank=rank)
            if args.dry_run:
                cards = [f"backlog/{match_slug_from_url(match.url)}/high/<generated>.json"]
            if not cards:
                # No high/medium performer at all (all ratings below 1.0).
                # A completed no-op, not a retry.
                record["status"] = "completed"
                record["cards"] = []
                record["no_candidate_cards"] = True
                record["last_error"] = None
                state.save()
                continue
            _enqueue(state, cards, indexes)
            record["status"] = "queued"
            record["cards"] = cards
            record["last_error"] = None
            state.save()

    if should_poll_faceit(state, hltv_busy=hltv_busy):
        await _maybe_queue_faceit(args, state, indexes)

    _drain_queue(args, state, hltv_busy=hltv_busy)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--event-url", default=None,
                        help="pin the tracked HLTV event; omit to auto-follow "
                             "the event today's notable results are in")
    parser.add_argument("--rankings-url", default=DEFAULT_RANKINGS_URL)
    parser.add_argument("--state", type=Path, default=DEFAULT_STATE)
    parser.add_argument("--interval", type=int, default=300,
                        help="poll interval in seconds (default: 300)")
    parser.add_argument("--backlog-retries", type=int, default=3,
                        help="attempt each failed backlog acquisition this many times")
    parser.add_argument("--pipeline-retries", type=int, default=3,
                        help="retry a failed pipeline this many times before skipping it")
    parser.add_argument("--batches", type=int, default=None,
                        help="forwarded to the pipeline: CSDM launches per render "
                             "(default: the pipeline's own 1)")
    parser.add_argument("--hook-timeout", type=float, default=None,
                        help="forwarded to the pipeline: seconds to wait for the "
                             "first >=1 MB sequence before calling the HLAE hook "
                             "failed (default: the pipeline's own 150)")
    parser.add_argument("--hook-retries", type=int, default=None,
                        help="forwarded to the pipeline: HLAE hook attempts per "
                             "render. The vanilla-viewer flake eats the first "
                             "launch often enough that 2 is thin — use 3-4 "
                             "(default: the pipeline's own 2)")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--refresh-teams",
        dest="refresh_teams",
        action="store_true",
        default=True,
        help=f"Re-scrape the HLTV top-20 team list when the cached copy is "
             f"older than {int(TEAMS_MAX_AGE.total_seconds() // 3600)}h "
             f"(default: on)",
    )
    parser.add_argument(
        "--no-refresh-teams",
        dest="refresh_teams",
        action="store_false",
        help="Never re-scrape; reuse the cached team list from state",
    )
    parser.add_argument(
        "--no-star-gate",
        dest="star_gate",
        action="store_false",
        default=True,
        help="Rank HLTV POVs on HLTV rating alone. Default ON orders the pool "
             "by the fitted POV-view model (player/org/rating/K-D/map) with the "
             "demand star as a tiebreak; the star no longer filters, because it "
             "has no player-level predictive power (eval_stars: spearman +0.04, "
             "p=0.89) and used to discard 90%% of the card pool.",
    )
    parser.add_argument(
        "--results-order",
        dest="results_order",
        action="store_true",
        help="Action matches in /results page order instead of the default "
             "demand-chip order (biggest fixture wins the scarce daily slots).",
    )
    parser.add_argument("--status", action="store_true")
    parser.add_argument(
        "--faceit-highlights",
        dest="faceit_highlights",
        action="store_true",
        help="enable the WIP FACEIT highlight track (demo download + "
        "backlog/faceit-highlights record); default off, solo POV picks "
        "still queue",
    )
    parser.add_argument(
        "--no-faceit-highlights",
        dest="faceit_highlights",
        action="store_false",
        help="deprecated alias for the default (highlight track off)",
    )
    parser.add_argument(
        "--no-rebaseline",
        action="store_true",
        help="keep existing result_baseline_ids across launch (for event switches / catch-up)",
    )
    return parser


async def main(args) -> None:
    state = State(args.state)
    if args.status:
        print(json.dumps(state.data, indent=2))
        return
    with SingleInstance(args.state.with_suffix(".lock")):
        # Default: every launch establishes a fresh edge — results already
        # visible now are historical, while anything appearing after this
        # launch is new. --no-rebaseline keeps the on-disk baseline (used
        # when switching events so already-completed matches can still be
        # actioned if removed from baseline_ids).
        if not args.no_rebaseline:
            state.data["result_baseline_initialized"] = False
            state.data["queue"] = []
            state.save()
        # Every launch: drop missing cards + dups of completed uploads so a
        # restart never re-renders an already-uploaded POV.
        _clean_queue_on_start(state)
        # Cap consecutive poll failures. This loop used to swallow every
        # exception and keep polling forever, so an environment-level breakage
        # (dead scrape, locked profile, missing tool) produced a listener that
        # looked alive, never queued anything, and reported nothing — the same
        # shape as the wrapper's unbounded restart loop. Three in a row is
        # already ~15 minutes of a poll that retries internally, so fail loudly.
        consecutive_failures = 0
        while True:
            try:
                await poll_once(args, state)
                # A successful poll clears the recorded error: otherwise
                # --status keeps reporting a failure that has already been
                # fixed (a 2026-11-29 CloakBrowser message survived ten
                # successful polls, which reads as "the listener is broken").
                if state.data.get("last_error") or state.data.get(
                        "consecutive_poll_failures"):
                    state.data["last_error"] = None
                    state.data["consecutive_poll_failures"] = 0
                state.save()
                consecutive_failures = 0
            except Exception as exc:
                consecutive_failures += 1
                print(f"[listener-error] {type(exc).__name__}: {exc}",
                      file=sys.stderr, flush=True)
                state.data["last_error"] = str(exc)
                state.data["consecutive_poll_failures"] = consecutive_failures
                state.save()
                if consecutive_failures >= MAX_CONSECUTIVE_POLL_FAILURES:
                    raise SystemExit(
                        f"listener poll failed {consecutive_failures} times in a "
                        f"row ({type(exc).__name__}: {exc}) — exiting so the "
                        f"failure is visible instead of polling forever")
            if args.once:
                return
            await asyncio.sleep(args.interval)


if __name__ == "__main__":
    asyncio.run(main(build_parser().parse_args()))
