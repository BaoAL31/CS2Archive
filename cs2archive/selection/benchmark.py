"""Side-by-side benchmark of the two POV selectors.

The FACEIT pug selector and the HLTV tournament selector answer the same
question — of the things we could publish, do we publish what the competitor
channels publish? — so they are measured here by identical code. That is the
whole point of ``cs2archive.selection``: without a shared metric the two numbers
are not comparable, because the pool sizes and publish rates differ by an order
of magnitude.

Run::

    python -m cs2archive.selection.benchmark

Inputs (all local, no network):

* ``.data/faceit_game_history.json`` — every game of the roster players' FACEIT
  histories. Complete, so the negative set is absolute.
* ``.data/hltv_match_universe.json`` — every completed non-qualifier tournament
  match on HLTV /results. The HLTV equivalent of the above.
* ``exports/pov_market/video_history.csv`` — what the competitor channels
  actually published.

Reading the numbers: ``precision@K`` is the overlap between our top-K picks and
theirs, K = how many they published in that bucket. ``random`` is what a blind
selector gets on the same buckets, and ``lift`` is the ratio — the only figure
that is comparable across products, because the absolute precision depends on how
big the pool is.
"""

from __future__ import annotations

import csv
import json
import re
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

from cs2archive.selection.metrics import (
    expected_precision_at_k,
    lift,
    precision_at_k,
)

ROOT = Path(__file__).resolve().parents[2]
HISTORY = ROOT / "exports" / "pov_market" / "video_history.csv"
FACEIT_GAMES = ROOT / ".data" / "faceit_game_history.json"
HLTV_UNIVERSE = ROOT / ".data" / "hltv_match_universe.json"
HLTV_RANKING = ROOT / ".data" / "hltv_team_ranking.json"
TEAM_DEMAND = ROOT / ".data" / "team_demand_index.json"

WINDOW_DAYS = 7

# --- shared title parsing -------------------------------------------------

EVENTS = ["IEM", "ESL Pro League", "PGL", "BLAST", "Thunderpick", "Major",
          "ESL", "BetBoom", "Perfect World", "Elisa", "CCT"]
TIER1 = {"IEM", "ESL Pro League", "PGL", "BLAST", "Major"}
PUG = re.compile(r"faceit|soloq|5-stack|ranked|\belo\b|premier|lvl ?10|level 10", re.I)
QUALIFIER = re.compile(r"qualifier|pre-qual|open qual|closed qual|showmatch|"
                       r"fantasy|pick.?em|betting", re.I)
KD = re.compile(r"\((\d+)-(\d+)\)")
MAPS = ("ancient", "mirage", "inferno", "nuke", "anubis", "overpass",
        "vertigo", "dust2", "train", "cache")
JUNK_TEAMS = {"the", "a", "an", "vs", "team", "and", "of", "esports", "gg"}
ALIAS = {
    "navi": "natus vincere", "vp": "virtus.pro", "col": "complexity",
    "ef": "eternal fire", "mongolz": "the mongolz", "nip": "ninjas in pyjamas",
    "virtus pro": "virtus.pro",
}


def event_of(text: str) -> str | None:
    for name in EVENTS:
        if name.lower() in (text or "").lower():
            return name
    return None


VS = re.compile(r"\bvs\.?\s+[A-Z0-9]")
PUG_CHANNELS = ("LIM-CS POV", "EDCS - POV", "CAL CS POV")


def kind_of(row: dict) -> str:
    """pug / tournament / other, matching the shipped pug evaluator.

    The ``vs`` test comes first: a title naming two teams is a tournament video
    even when it also carries a FACEIT tag.
    """
    title = row["title"]
    if VS.search(title):
        return "tournament"
    if PUG.search(title):
        return "pug"
    if row.get("has_faceit", "").lower() == "true":
        return "pug"
    return "other"


def norm_team(name: str) -> str:
    t = re.sub(r"\s+", " ", (name or "").strip().lower())
    t = re.sub(r"^(team\s+)", "", t)
    return ALIAS.get(t, t)


def map_of(text: str) -> str:
    low = (text or "").lower()
    for name in MAPS:
        if name in low:
            return name
    return ""


def week_of(day: date) -> tuple[int, int]:
    year, week, _ = day.isocalendar()
    return (year, week)


def load_history() -> list[dict]:
    return list(csv.DictReader(open(HISTORY, encoding="utf-8-sig")))


MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun",
     "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
TITLE_DATE = re.compile(r"([A-Z][a-z]{2})\s+(\d{1,2}),\s*(\d{4})")


def _published_date(row: dict) -> date | None:
    """The match date, as the shipped pug evaluator derives it.

    A date in the title wins (pug titles carry one); otherwise the upload date
    minus a day, since the video lands the day after the game.
    """
    match = TITLE_DATE.search(row.get("title") or "")
    if match:
        month = MONTHS.get(match.group(1).lower())
        if month:
            try:
                return date(int(match.group(3)), month, int(match.group(2)))
            except ValueError:
                pass
    try:
        return date.fromisoformat(row["published_at"][:10]) - timedelta(days=1)
    except (KeyError, ValueError):
        return None


# --- FACEIT pug -----------------------------------------------------------

def faceit_buckets(history: list[dict]) -> list[list[tuple[dict, bool]]]:
    """player-week buckets of (game, published).

    A game is matched to a published video on kills, deaths, map and a one-day
    date window — the only fields both sides carry.

    The pug/tournament split and the channel set match the evaluator the pug
    selector was shipped on, so the number here is the shipped number and not a
    re-measurement on a different slice.
    """
    games = json.loads(FACEIT_GAMES.read_text(encoding="utf-8"))
    published: dict[str, list[dict]] = defaultdict(list)
    for row in history:
        if row["channel"] not in PUG_CHANNELS:
            continue
        title = row["title"]
        if kind_of(row) != "pug":
            continue
        match = KD.search(title)
        if not match:
            continue
        nick = str(row.get("primary_player") or "").strip().lower()
        if nick not in games:
            continue
        published[nick].append({
            "kills": int(match.group(1)),
            "deaths": int(match.group(2)),
            "map": map_of(title),
            "date": _published_date(row),
        })

    buckets = []
    for nick, entry in games.items():
        used: set[int] = set()
        rows = []
        for game in entry["games"]:
            hit = False
            for index, video in enumerate(published.get(nick, [])):
                if index in used:
                    continue
                if video["kills"] != game["kills"] or video["deaths"] != game["deaths"]:
                    continue
                if video["map"] and game["map"] and video["map"] != game["map"]:
                    continue
                if video["date"] and game.get("started_at"):
                    try:
                        played = date.fromisoformat(game["started_at"][:10])
                    except ValueError:
                        played = None
                    if played and abs((played - video["date"]).days) > 1:
                        continue
                used.add(index)
                hit = True
                break
            try:
                played = date.fromisoformat(game["started_at"][:10])
            except (KeyError, ValueError):
                continue
            rows.append((played, game, hit))
        by_week: dict[tuple[int, int], list] = defaultdict(list)
        for played, game, hit in sorted(rows, key=lambda r: r[0]):
            by_week[week_of(played)].append((game, hit))
        buckets.extend(by_week.values())
    return buckets


def faceit_score(game: dict) -> float:
    """The shipped pug pattern (``create_pug_backlog._pattern_score``)."""
    kills = float(game.get("kills") or 0)
    deaths = float(game.get("deaths") or 0)
    rating = float(game.get("rating") or 0)
    return (0.746 * rating + 0.634 * kills / 10.0
            - 0.491 * deaths / 10.0 + 0.230 * (kills + deaths) / 20.0)


# --- HLTV tournament ------------------------------------------------------

def load_universe() -> list[dict]:
    rows = json.loads(HLTV_UNIVERSE.read_text(encoding="utf-8"))
    out = []
    for row in rows:
        if len(row.get("teams") or []) < 2 or not row.get("date"):
            continue
        name = row.get("event") or ""
        if QUALIFIER.search(name):
            continue
        event = event_of(name)
        if not event:
            continue
        teams = tuple(sorted((norm_team(row["teams"][0]),
                              norm_team(row["teams"][1]))))
        if any(len(t) < 2 or t in JUNK_TEAMS for t in teams):
            continue
        out.append({"teams": teams, "event": event, "event_name": name,
                    "date": date.fromisoformat(row["date"])})
    return out


def hltv_buckets(history: list[dict]) -> tuple[list, dict]:
    """channel-week buckets of (fixture, published), plus the fixture table.

    Videos are matched to fixtures by team pair and date, never by parsing the
    event out of the title: titles put the player and score in front of the
    teams, and CAL names only the opponent.
    """
    universe = load_universe()
    fixtures: dict[tuple, dict] = {}
    for match in universe:
        key = (match["teams"], match["event_name"], match["date"])
        if key not in fixtures:
            match["key"] = key
            fixtures[key] = match

    by_pair: dict[tuple, list] = defaultdict(list)
    by_team: dict[str, list] = defaultdict(list)
    for fixture in fixtures.values():
        by_pair[fixture["teams"]].append(fixture)
        for team in fixture["teams"]:
            by_team[team].append(fixture)
    for bucket in list(by_pair.values()) + list(by_team.values()):
        bucket.sort(key=lambda f: f["date"])

    known = {t for m in universe for t in m["teams"]}
    patterns = [(t, re.compile(r"(?<![a-z0-9])" + re.escape(t) + r"(?![a-z0-9])"))
                for t in sorted(known, key=len, reverse=True)]

    published: dict[str, set] = defaultdict(set)
    for row in history:
        title = row["title"]
        if not event_of(title) or PUG.search(title):
            continue
        day = _published_date(row)
        if day is None:
            continue
        low = title.lower()
        found: list[str] = []
        for team, pattern in patterns:
            if team in found:
                continue
            if pattern.search(low):
                found.append(team)
                if len(found) == 2:
                    break
        hit = None
        if len(found) == 2:
            for fixture in by_pair.get(tuple(sorted(found)), ()):
                if abs((fixture["date"] - day).days) <= 2:
                    hit = fixture
                    break
        elif len(found) == 1:
            event = event_of(title)
            near = [f for f in by_team.get(found[0], ())
                    if f["event"] == event and abs((f["date"] - day).days) <= 3]
            if len(near) == 1:
                hit = near[0]
        if hit is not None:
            published[row["channel"]].add(hit["key"])

    pool_by_week: dict[tuple[int, int], list] = defaultdict(list)
    for key, fixture in fixtures.items():
        pool_by_week[week_of(fixture["date"])].append(key)

    buckets = []
    for channel, keys in published.items():
        by_week: dict[tuple[int, int], set] = defaultdict(set)
        for key in keys:
            by_week[week_of(fixtures[key]["date"])].add(key)
        for week, selected in by_week.items():
            pool = pool_by_week.get(week, [])
            if pool:
                buckets.append((channel, [(k, k in selected) for k in pool]))
    return buckets, fixtures


def hltv_score(fixture_key: tuple, demand: dict[str, float]) -> float:
    """The shipped fixture ordering: both teams' demand index."""
    return sum(demand.get(team, 0.0) for team in fixture_key[0])


# --- cross-stream ---------------------------------------------------------

def _pug_candidates_by_day() -> dict[date, list[dict]]:
    games = json.loads(FACEIT_GAMES.read_text(encoding="utf-8"))
    out: dict[date, list[dict]] = defaultdict(list)
    for nick, entry in games.items():
        for game in entry["games"]:
            try:
                day = date.fromisoformat(game["started_at"][:10])
            except (KeyError, ValueError):
                continue
            out[day].append({"player": nick, "game": game,
                             "score": faceit_score(game)})
    return out


def _tournament_candidates_by_day(demand: dict[str, float]) -> dict[date, list]:
    fixtures: dict[tuple, dict] = {}
    for match in load_universe():
        key = (match["teams"], match["event_name"], match["date"])
        if key not in fixtures:
            fixtures[key] = match
    out: dict[date, list[dict]] = defaultdict(list)
    for key, fixture in fixtures.items():
        out[fixture["date"]].append({"key": key,
                                     "score": hltv_score(key, demand)})
    return out


def _published_pugs(history: list[dict]) -> dict[tuple, set]:
    out: dict[tuple, set] = defaultdict(set)
    for row in history:
        if kind_of(row) != "pug":
            continue
        match = KD.search(row["title"])
        day = _published_date(row)
        if not match or day is None:
            continue
        nick = str(row.get("primary_player") or "").strip().lower()
        out[(row["channel"], nick, day)].add(
            (int(match.group(1)), int(match.group(2)), map_of(row["title"])))
    return out


def _published_fixtures(history: list[dict]) -> dict[tuple, set]:
    universe = load_universe()
    by_pair: dict[tuple, list] = defaultdict(list)
    for match in universe:
        by_pair[match["teams"]].append(
            ((match["teams"], match["event_name"], match["date"]),
             match["date"]))
    known = {t for m in universe for t in m["teams"]}
    patterns = [(t, re.compile(r"(?<![a-z0-9])" + re.escape(t) + r"(?![a-z0-9])"))
                for t in sorted(known, key=len, reverse=True)]
    out: dict[tuple, set] = defaultdict(set)
    for row in history:
        if kind_of(row) != "tournament":
            continue
        day = _published_date(row)
        if day is None:
            continue
        low = row["title"].lower()
        found: list[str] = []
        for team, pattern in patterns:
            if team in found:
                continue
            if pattern.search(low):
                found.append(team)
                if len(found) == 2:
                    break
        if len(found) != 2:
            continue
        for key, when in by_pair.get(tuple(sorted(found)), ()):
            if abs((when - day).days) <= 2:
                out[(row["channel"], day)].add(key)
                break
    return out


def unified_buckets(history: list[dict]) -> list[tuple[str, date, list]]:
    """channel-day buckets holding candidates from BOTH streams."""
    demand = json.loads(TEAM_DEMAND.read_text(encoding="utf-8"))["index"]
    demand = {norm_team(k): float(v) for k, v in demand.items()}
    pugs = _pug_candidates_by_day()
    tours = _tournament_candidates_by_day(demand)
    pub_pug = _published_pugs(history)
    pub_fix = _published_fixtures(history)

    days_by_channel: dict[str, set] = defaultdict(set)
    for (channel, _nick, day) in pub_pug:
        days_by_channel[channel].add(day)
    for (channel, day) in pub_fix:
        days_by_channel[channel].add(day)

    out = []
    for channel, days in days_by_channel.items():
        for day in days:
            items = []
            for cand in pugs.get(day, []):
                game = cand["game"]
                key = (game["kills"], game["deaths"],
                       str(game.get("map") or "").lower())
                hit = key in pub_pug.get((channel, cand["player"], day), set())
                items.append(({"stream": "pug", "score": cand["score"]}, hit))
            for cand in tours.get(day, []):
                hit = cand["key"] in pub_fix.get((channel, day), set())
                items.append(({"stream": "tournament",
                               "score": cand["score"]}, hit))
            if items:
                out.append((channel, day, items))
    return out


def _z_scorer(buckets: list) -> callable:
    """Within-stream z over the whole pool (identical to within-day z)."""
    per_stream: dict[str, list[float]] = defaultdict(list)
    for _c, _d, items in buckets:
        for cand, _hit in items:
            per_stream[cand["stream"]].append(cand["score"])
    stats = {s: (sum(v) / len(v),
                 (sum((x - sum(v) / len(v)) ** 2 for x in v) / len(v)) ** 0.5
                 or 1.0)
             for s, v in per_stream.items()}

    def score(cand: dict) -> float:
        mean, sd = stats[cand["stream"]]
        return (cand["score"] - mean) / sd

    return score


# --- report ---------------------------------------------------------------

def _row(label: str, buckets, score) -> str:
    base = expected_precision_at_k(buckets)
    value = precision_at_k(buckets, score)
    return (f"  {label:<26} {value:.3f}   random {base:.3f}   "
            f"lift {lift(value, base):.2f}x")


def main() -> None:
    history = load_history()

    print("=" * 72)
    print("FACEIT pug selector  (unit: player-game, bucket: player-week)")
    print("=" * 72)
    pug = faceit_buckets(history)
    games = sum(len(b) for b in pug)
    published = sum(1 for b in pug for _g, hit in b if hit)
    print(f"  {len(pug)} buckets, {games} games, {published} published "
          f"(base rate {published / games:.3f})")
    print(_row("shipped pattern", pug, faceit_score))

    print()
    print("=" * 72)
    print("HLTV tournament selector  (unit: fixture, bucket: channel-week)")
    print("=" * 72)
    buckets, fixtures = hltv_buckets(history)
    demand = json.loads(TEAM_DEMAND.read_text(encoding="utf-8"))["index"]
    demand = {norm_team(k): float(v) for k, v in demand.items()}
    by_channel: dict[str, list] = defaultdict(list)
    for channel, bucket in buckets:
        by_channel[channel].append(bucket)
    print(f"  {len(fixtures)} fixtures in the universe")
    for channel in sorted(by_channel, key=lambda c: -len(by_channel[c])):
        rows = by_channel[channel]
        if len(rows) < 3:
            continue
        print(f"\n  {channel}  ({len(rows)} channel-weeks)")
        print(_row("team demand (shipped)", rows,
                   lambda key: hltv_score(key, demand)))
        print(_row("HLTV rank", rows,
                   lambda key: -min(_rank_of(fixtures[key]), 60.0)))

    print()
    print("=" * 72)
    print("Cross-stream ranking  (unit: candidate, bucket: channel-day)")
    print("=" * 72)
    unified = unified_buckets(history)
    both = sum(1 for _c, _d, items in unified
               if len({i["stream"] for i, _h in items}) == 2)
    print(f"  {len(unified)} channel-days, {both} with candidates from both streams")
    z = _z_scorer(unified)
    by_channel: dict[str, list] = defaultdict(list)
    for channel, _day, items in unified:
        by_channel[channel].append(items)
    for channel in sorted(by_channel, key=lambda c: -len(by_channel[c])):
        rows = by_channel[channel]
        if len(rows) < 10:
            continue
        print(f"\n  {channel}  ({len(rows)} days)")
        print(_row("pug stream only", rows,
                   lambda c: z(c) if c["stream"] == "pug" else -9.0))
        print(_row("tournament stream only", rows,
                   lambda c: z(c) if c["stream"] == "tournament" else -9.0))
        print(_row("both, z-pooled", rows, z))


def _rank_of(fixture: dict) -> float:
    ranking = _ranking()
    return min(ranking.get(t, 60.0) for t in fixture["teams"])


_RANKING: dict[str, int] | None = None


def _ranking() -> dict[str, int]:
    global _RANKING
    if _RANKING is None:
        raw = json.loads(HLTV_RANKING.read_text(encoding="utf-8"))["teams"]
        _RANKING = {norm_team(k): int(v) for k, v in raw.items()}
    return _RANKING


if __name__ == "__main__":
    main()
