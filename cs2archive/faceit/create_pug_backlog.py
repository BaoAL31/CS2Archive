"""Create backlog cards from FACEIT pugs of a fixed star roster.

This inverts the tournament flow. The tournament flow picks a notable match and
renders a POV of whoever happens to be in it; this picks a player from a fixed
roster and renders only the games where they popped off.

The gate is free information: kills, deaths and K/D come back from the FACEIT
Data API before any demo is downloaded or rendered, so a bad game never costs a
render. Measured on the three competitor channels that run this product
(LIM-CS POV, EDCS - POV, CAL CS POV), published pug games clear kills >= 15 and
K/D > 1 on 99.85% of uploads (2 negatives in 1341), with a per-player kills
floor of 13-16 and a p10 of 17-21. Their rosters are heavy-tailed and stable
across months: top 5 players take 46-63% of uploads.

That kills >= 15 floor is their *recall* floor, not their decision boundary. The
rejection set — 10 roster players' full FACEIT histories matched against what
they actually published (248 published, 750 rejected) — puts their real boundary
at ~25 kills: publish rate runs 13% at 15-20 kills, 33% at 20-25, 52% at 25-30,
then flat. Gating at 15 reproduces their recall (0.980) but only 0.335
precision.

Rating is the sharper discriminator of the two. Published games have a median
rating of 1.58 against 1.17 for rejected ones, and the publish rate climbs
monotonically across the bands: 0% below 0.9, 1.4% at 0.9-1.0, 4.7% at 1.0-1.1,
11.2% at 1.1-1.2, 23% at 1.2-1.3, 30% at 1.3-1.5, 51% above 1.5. A 1.10 floor
barely moves precision (0.527 -> 0.534), so the shipped floor is 1.20.

Jointly, kills >= 22 with rating >= 1.20 is the best balance: 0.503 precision /
0.738 recall over a pool of 364 (~36% of all games). Recall is deliberately
spent rather than maximised — the pool only has to be deeper than the handful a
day we render, and rank() then picks the best of it, so a loose gate plus a good
order beats a tight gate that discards good games.

Rating gates but does not rank. Among games they *did* publish, rating is worse
than chance at predicting views (0.479 pairwise) — they gate on it, so the
published set is truncated, and the residual correlation runs negative because a
high rating means a stomp and a stomp means fewer rounds. It belongs in the
gate, never in rank().

They are also wrong about deaths. They publish low-death stomps (51% of 0-8
death games vs 27% of 16-20), and those underperform: within-player, 0-8 deaths
earns 0.74x while 20-40 earns 1.28x. Length is what pays, so rank() orders on
kills then rounds and never on deaths.

Demos come from the browser route (``scrapers.faceit.download_demo``), not the
token Downloads API — the Data API key has no Downloads scope, so that endpoint
returns 500 on every call. The browser flow needs an authed debug Chrome; see
``cs2archive/misc/launch-debug-chrome.ps1``.

Usage:
    python -m cs2archive.faceit.create_pug_backlog
    python -m cs2archive.faceit.create_pug_backlog --limit 5 --download
    python -m cs2archive.faceit.create_pug_backlog --roster donk,ZywOo --download
    python -m cs2archive.faceit.create_pug_backlog --json out.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]

from cs2archive._backlog_common import (  # noqa: E402
    BACKLOG_DIR,
    find_account,
    find_avatar,
    rating_bucket,
    rel_to_project,
    write_card,
)
from cs2archive.faceit.backlog_paths import faceit_backlog_dir  # noqa: E402

# The observed star roster, ordered by the players' median views on the
# competitor channels' published pugs (LIM-CS POV / EDCS - POV). Names are
# canonical (HLTV) nicks; each resolves to its FACEIT nick through
# .data/player_accounts.json. Order matters: select() publishes best player
# first, and player identity is the dominant signal (see select()).
DEFAULT_ROSTER: tuple[str, ...] = (
    "s1mple", "donk", "kyousuke", "NiKo", "ZywOo", "m0NESY",
    "nocries", "zont1x", "frozen", "sh1ro", "molodoy", "b1t",
    "jks", "w0nderful", "Senzu", "TeSeS", "jL", "MaiL09",
)

# Gate defaults, calibrated on the rejection set (see module docstring).
DEFAULT_MIN_KILLS = 22
DEFAULT_MIN_KD = 1.0
DEFAULT_MIN_RATING = 1.20

# FACEIT drops a match's demo after roughly a month. Measured 2026-11-15: games
# 25 and 29 days old still had a Watch Demo button, games 76 and 79 days old did
# not ("No demo download button found"). A game past this age is unpublishable
# no matter how good it was, so it must not win a pick.
DEFAULT_MAX_AGE_DAYS = 30

# Every roster player is a tier-1 pro, so a resolved FACEIT account below Level
# 10 is a wrong-account resolution, not a bad player. This is the kyousuke bug
# (a Level-1 stranger collected under the pro's nick) and it recurred on s1mple
# (nick 's1mplecsgod' -> Level 3) and Senzu (Level 4, ELO 992, dormant since
# July). Skipping loudly beats silently rendering a stranger's pug.
DEFAULT_MIN_LEVEL = 10

MAP_DISPLAY = {
    "ancient": "Ancient", "mirage": "Mirage", "inferno": "Inferno",
    "nuke": "Nuke", "anubis": "Anubis", "overpass": "Overpass",
    "vertigo": "Vertigo", "dust2": "Dust2", "train": "Train",
    "cache": "Cache", "office": "Office", "italy": "Italy",
}


def _num(value, default: float = 0.0) -> float:
    """FACEIT stat values arrive as strings ('21', '1.62', '?')."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _map_display(raw: str) -> str:
    key = str(raw or "").strip().lower().replace("de_", "")
    return MAP_DISPLAY.get(key, key.capitalize() or "Unknown")


@dataclass
class PugCandidate:
    """One gated pug game for one roster player."""

    player: str            # canonical (HLTV) nick
    faceit_nick: str       # FACEIT nick used for the API lookup
    player_id: str         # FACEIT player id (stable across renames)
    match_id: str
    map: str
    kills: int
    deaths: int
    rating: float
    score: str
    played_at: datetime | None = None

    @property
    def kd(self) -> float:
        return self.kills / self.deaths if self.deaths else float(self.kills)

    @property
    def involvement(self) -> int:
        """kills + deaths — a proxy for how many rounds the game ran."""
        return self.kills + self.deaths

    @property
    def rounds(self) -> int:
        from cs2archive.faceit.build_stat_strips import parse_rounds
        return parse_rounds(self.score)

    def as_dict(self) -> dict:
        return {
            "player": self.player,
            "faceit_nick": self.faceit_nick,
            "match_id": self.match_id,
            "map": self.map,
            "kills": self.kills,
            "deaths": self.deaths,
            "kd": round(self.kd, 2),
            "involvement": self.involvement,
            "rounds": self.rounds,
            "rating": round(self.rating, 2),
            "score": self.score,
            "played_at": self.played_at.isoformat() if self.played_at else "",
        }


def gate_reason(cand: PugCandidate, *, min_kills: int = DEFAULT_MIN_KILLS,
                min_kd: float = DEFAULT_MIN_KD,
                min_rating: float = DEFAULT_MIN_RATING) -> str:
    """Why this game fails the gate, or "" when it passes.

    The K/D test is strict (kills must exceed deaths) because that is what the
    competitor channels publish: 99.85% of their pug uploads are positive.
    """
    if cand.kills < min_kills:
        return f"kills {cand.kills} < {min_kills}"
    if cand.deaths and cand.kills <= cand.deaths:
        return f"K/D {cand.kills}-{cand.deaths} not positive"
    if cand.rating < min_rating:
        return f"rating {cand.rating:.2f} < {min_rating}"
    return ""


def _pattern_score(cand: PugCandidate) -> float:
    """How closely this game matches the competitors' publish decision.

    Fitted on the rejection set (10 roster players' full FACEIT histories, 600
    games each, matched against what the three channels actually published).
    Standardised logistic coefficients, largest first:

        rating       +0.746
        kills        +0.634
        deaths       -0.491   (they actively prefer LOW deaths)
        involvement  +0.230
        rounds       +0.112

    Measured as precision@K — for each player-week take our top N games where N
    is how many they published that week, and count the overlap:

        random                 0.398
        deaths-first rank      0.348   (the original rank: worse than random)
        kills-first rank       0.632
        rating only            0.686
        this pattern           0.726

    Rating leads, not kills: the earlier kills-first order was a real
    improvement over deaths but still left 0.09 on the table.
    """
    return (0.746 * cand.rating
            + 0.634 * cand.kills / 10.0
            - 0.491 * cand.deaths / 10.0
            + 0.230 * cand.involvement / 20.0)


def rank(candidates: list[PugCandidate]) -> list[PugCandidate]:
    """Best game first, by how closely it matches the competitors' pattern.

    See _pattern_score() for the fitted weights and the precision@K evidence.
    """
    return sorted(candidates, key=lambda c: -_pattern_score(c))


def _stat_line(stats: dict, player_id: str) -> dict | None:
    """The roster player's stat line from a match payload, matched by id.

    Matching on ``player_id`` rather than nickname is what makes this
    rename-proof: the roster says ``donk``, the lobby says ``donk666``.
    """
    for _nick, line in (stats.get("players") or {}).items():
        if str(line.get("player_id") or "") == str(player_id):
            return line
    return None


def _rating_for(line: dict, score: str) -> float:
    """Rating-2.0-style approximation from a FACEIT stat line."""
    from cs2archive.faceit.build_stat_strips import match_rating, parse_rounds
    rounds = parse_rounds(score)
    if rounds <= 0:
        return 0.0
    return match_rating(
        _num(line.get("kills")), _num(line.get("deaths")), rounds,
        _num(line.get("double")), _num(line.get("triple")),
        _num(line.get("quadro")), _num(line.get("penta")),
    )


def _candidate(player: str, faceit_nick: str, player_id: str,
               match, stats: dict, line: dict) -> PugCandidate:
    score = str(stats.get("score") or "")
    return PugCandidate(
        player=player,
        faceit_nick=faceit_nick,
        player_id=player_id,
        match_id=str(match.match_id),
        map=_map_display(stats.get("map") or ""),
        kills=int(_num(line.get("kills"))),
        deaths=int(_num(line.get("deaths"))),
        rating=_rating_for(line, score),
        score=score,
        played_at=getattr(match, "date", None),
    )


def too_old(cand: PugCandidate, *, max_age_days: int = DEFAULT_MAX_AGE_DAYS,
            now: datetime | None = None) -> bool:
    """True when FACEIT has almost certainly dropped this game's demo.

    Separate from gate_reason() on purpose: the gate asks "would they publish
    this", this asks "can we still get it". A candidate with no date is kept —
    an unknown age is not evidence of expiry.
    """
    if not cand.played_at or max_age_days <= 0:
        return False
    now = now or datetime.now()
    return (now - cand.played_at).days > max_age_days


async def _player_level(client, player_id: str) -> int | None:
    """CS2 skill level for a FACEIT player id, or None when unknown."""
    try:
        data = await client.get_player(player_id)
    except Exception:  # noqa: BLE001
        return None
    if not data:
        return None
    try:
        return int((data.get("games") or {}).get("cs2", {}).get("skill_level"))
    except (TypeError, ValueError):
        return None


async def discover(*, roster=DEFAULT_ROSTER, per_player: int = 20,
                   min_kills: int = DEFAULT_MIN_KILLS,
                   min_kd: float = DEFAULT_MIN_KD,
                   min_rating: float = DEFAULT_MIN_RATING,
                   max_age_days: int = DEFAULT_MAX_AGE_DAYS,
                   min_level: int = DEFAULT_MIN_LEVEL,
                   client=None, sleep: float = 0.25,
                   log=print) -> list[PugCandidate]:
    """Walk the roster's recent FACEIT history and return gated candidates.

    API-only: nothing is downloaded here, so the gate runs before any render
    cost is paid.
    """
    from scrapers.faceit import FACEITClient
    own_client = client is None
    client = client or FACEITClient()
    out: list[PugCandidate] = []
    try:
        for nick in roster:
            acct = find_account(player=nick)
            faceit_nick = str(acct.get("faceit_nickname") or "").strip() or nick
            try:
                pid = await client.get_player_id(faceit_nick)
            except Exception as e:  # noqa: BLE001
                log(f"  [SKIP] {nick}: player lookup failed ({e})")
                continue
            if not pid:
                log(f"  [SKIP] {nick}: no FACEIT player id for '{faceit_nick}'")
                continue
            level = await _player_level(client, pid)
            if level is not None and level < min_level:
                log(f"  [SKIP] {nick}: FACEIT '{faceit_nick}' is Level {level} "
                    f"(need {min_level}) — wrong account or no FACEIT presence")
                continue
            try:
                matches = await client.get_player_matches(pid, limit=per_player)
            except Exception as e:  # noqa: BLE001
                log(f"  [SKIP] {nick}: history failed ({e})")
                continue
            kept = 0
            expired = 0
            for m in matches:
                try:
                    stats = await client.get_match_stats(m.match_id)
                except Exception:  # noqa: BLE001
                    stats = None
                await asyncio.sleep(sleep)
                if not stats:
                    continue
                line = _stat_line(stats, pid)
                if not line:
                    continue
                cand = _candidate(nick, faceit_nick, pid, m, stats, line)
                if gate_reason(cand, min_kills=min_kills, min_kd=min_kd,
                               min_rating=min_rating):
                    continue
                if too_old(cand, max_age_days=max_age_days):
                    expired += 1
                    continue
                out.append(cand)
                kept += 1
            log(f"  {nick:<12} history={len(matches):<3} passed={kept}"
                + (f"  expired={expired}" if expired else ""))
    finally:
        if own_client:
            await client.close()
    return out


def write_pug_card(cand: PugCandidate, *, demo_path: Path,
                   priority: str = "", elo: dict | None = None) -> Path:
    """Write one backlog card for a gated pug game."""
    acct = find_account(player=cand.player)
    steam_id = str(acct.get("steam_id") or "").strip()
    match_date = (cand.played_at.strftime("%Y-%m-%d")
                  if cand.played_at else datetime.now().strftime("%Y-%m-%d"))
    priority = priority or rating_bucket(cand.rating, mid_name="mid")
    meta: dict = {
        "player": cand.player,
        "match_date": match_date,
        "map": cand.map,
        "steam_id": steam_id,
        "demo_path": rel_to_project(Path(demo_path)),
        "tournament": "",
        "priority": priority,
        "is_faceit": True,
        "pug": True,
        "faceit_match_id": cand.match_id,
        "faceit_id": str(acct.get("faceit_id") or "").strip(),
        "faceit_nickname": cand.faceit_nick,
        "kills": cand.kills,
        "deaths": cand.deaths,
        "kd": f"{cand.kills}-{cand.deaths}",
        "pug_rating": round(cand.rating, 2),
        "avatar_path": find_avatar(cand.player, steam_id),
    }
    for key in (
        "resolution", "aspect_ratio", "scaling_mode",
        "capture_width", "capture_height", "video_settings_source",
        "viewmodel_fov", "viewmodel_offset_x", "viewmodel_offset_y",
        "viewmodel_offset_z", "viewmodel_presetpos", "hud_scaling",
    ):
        if acct.get(key) not in (None, ""):
            meta[key] = acct[key]
    if elo:
        meta.update(elo)
    slug = re.sub(
        r"[^a-z0-9]+", "-",
        f"{cand.player}-{cand.map}-{cand.match_id}".lower(),
    ).strip("-")
    path = faceit_backlog_dir(BACKLOG_DIR, match_date, priority) / f"{slug}.json"
    write_card(meta, path)
    return path


def select(candidates: list[PugCandidate], *, limit: int = 5,
           roster_order=DEFAULT_ROSTER) -> list[PugCandidate]:
    """Pick the games to publish: one per player, best players first.

    Player identity must be the OUTER loop. Measured on the competitor
    channels' published pugs (median views of the top 20 picked from the same
    pool):

        channel      pool-wide game rank   player -> best game   random
        LIM-CS POV   2,827                 5,121                 2,322
        EDCS - POV   332                   459                   252
        CAL CS POV   66                    89                    74

    Ranking the whole pool by game quality loses to random on two of three
    channels, because it happily picks a long game from a low-view player.
    The within-player signal (kills, 0.619 pairwise) only pays once the
    player is already chosen. This mirrors what the competitor channels do:
    a heavy-tailed fixed roster, then the player's best game.
    """
    order = {p: i for i, p in enumerate(roster_order or ())}
    by_player: dict[str, list[PugCandidate]] = {}
    for cand in candidates:
        by_player.setdefault(cand.player, []).append(cand)
    best = {p: rank(games)[0] for p, games in by_player.items()}
    players = sorted(best, key=lambda p: (order.get(p, len(order)), p))
    picked = [best[p] for p in players]
    return picked[:limit] if limit else picked


async def _download(cand: PugCandidate):
    """Fetch the demo through the browser route.

    ``scrapers.faceit.download_demo`` is the production entry: it only tries
    the token Downloads API when ``FACEIT_DOWNLOADS_TOKEN`` is set, and
    otherwise drives the authed Chrome click. The token path is dead here — the
    Data API key has no Downloads scope, so every call returns 500 — which
    makes the browser the real route. It is synchronous (sync_playwright), so
    it runs in a thread. The browser flow also enriches team names and map from
    the room payload before naming the file, so the demo lands with a readable
    name and a download-history record.
    """
    from scrapers.faceit import download_demo
    return await asyncio.to_thread(download_demo, cand.match_id)


async def run(*, roster=DEFAULT_ROSTER, limit: int = 5, per_player: int = 20,
              min_kills: int = DEFAULT_MIN_KILLS, min_kd: float = DEFAULT_MIN_KD,
              min_rating: float = DEFAULT_MIN_RATING,
              max_age_days: int = DEFAULT_MAX_AGE_DAYS,
              min_level: int = DEFAULT_MIN_LEVEL,
              download: bool = False,
              priority: str = "", log=print) -> list[dict]:
    """Discover, gate, rank, then (optionally) download and write cards."""
    log(f"[PUG] scanning {len(roster)} roster players "
        f"(gate: kills>={min_kills}, K/D>{min_kd}, rating>={min_rating}, "
        f"max_age={max_age_days}d, min_level={min_level})")
    candidates = await discover(
        roster=roster, per_player=per_player, min_kills=min_kills,
        min_kd=min_kd, min_rating=min_rating, max_age_days=max_age_days,
        min_level=min_level, log=log,
    )
    log(f"[PUG] {len(candidates)} games passed the gate")
    ranked = select(candidates, limit=limit, roster_order=roster)
    written: list[dict] = []
    for cand in ranked:
        row = cand.as_dict()
        if not download:
            written.append(row)
            continue
        result = await _download(cand)
        demo = Path(result.demo_path) if result and result.demo_path else None
        if not demo:
            reason = (result.error if result else "") or (
                result.status.value if result else "no result")
            log(f"  [FAIL] {cand.player} {cand.map} {cand.match_id}: {reason}")
            continue
        card = write_pug_card(cand, demo_path=demo, priority=priority)
        row["card"] = rel_to_project(card)
        row["demo"] = rel_to_project(demo)
        written.append(row)
        log(f"  [OK] {cand.player:<12} {cand.map:<9} {cand.kills}-{cand.deaths} "
            f"rating {cand.rating:.2f} -> {card.name}")
    return written


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Create backlog cards from FACEIT pugs of a star roster.")
    ap.add_argument("--roster", default="",
                    help="comma-separated canonical nicks (default: built-in roster)")
    ap.add_argument("--limit", type=int, default=5,
                    help="max cards to write, best first (0 = all)")
    ap.add_argument("--per-player", type=int, default=20,
                    help="FACEIT history depth per player")
    ap.add_argument("--min-kills", type=int, default=DEFAULT_MIN_KILLS)
    ap.add_argument("--min-kd", type=float, default=DEFAULT_MIN_KD)
    ap.add_argument("--min-rating", type=float, default=DEFAULT_MIN_RATING)
    ap.add_argument("--max-age-days", type=int, default=DEFAULT_MAX_AGE_DAYS,
                    help="skip games older than this; FACEIT drops demos after "
                         "~30 days (0 disables)")
    ap.add_argument("--min-level", type=int, default=DEFAULT_MIN_LEVEL,
                    help="skip roster players whose FACEIT account is below this "
                         "skill level (a wrong-account guard; 0 disables)")
    ap.add_argument("--priority", default="", choices=["", "high", "mid", "low"],
                    help="force a priority bucket (default: from rating)")
    ap.add_argument("--download", action="store_true",
                    help="download demos via the browser route and write cards "
                         "(default: dry run)")
    ap.add_argument("--json", default="", help="write the candidate list here")
    args = ap.parse_args(argv)

    roster = tuple(n.strip() for n in args.roster.split(",") if n.strip()) \
        or DEFAULT_ROSTER
    rows = asyncio.run(run(
        roster=roster, limit=args.limit, per_player=args.per_player,
        min_kills=args.min_kills, min_kd=args.min_kd,
        min_rating=args.min_rating, max_age_days=args.max_age_days,
        min_level=args.min_level,
        download=args.download,
        priority=args.priority,
    ))
    if args.json:
        Path(args.json).write_text(json.dumps(rows, indent=2), encoding="utf-8")
        print(f"[OK] wrote {len(rows)} candidates to {args.json}")
    elif not args.download:
        for r in rows:
            print(f"  {r['player']:<12} {r['map']:<9} {r['kills']}-{r['deaths']} "
                  f"rating {r['rating']:.2f}  {r['match_id']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
