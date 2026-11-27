"""Which HLTV events count as Clip Observation fixtures.

BLAST Open/Premier/Bounty/Rivals, EWC, Majors (incl. RMR), big IEM, ESL Pro
League, PGL/StarLadder majors. Not CCT, Challenger, academy, or open/closed
qualifiers.

``blast-rivals`` was missing until 2026-11-15, which silently dropped the whole
BLAST Rivals 2026 Season 2 event (12 matches, 2026-11-12..14) from the pool —
including m0NESY's 83.5k-view Dust 2 4K clutch and kyousuke's 79k-view Anubis
ace. The picker then reported "no recent m0NESY clip" while the store held
three of them.
"""

from __future__ import annotations

import re

_EXCLUDE = re.compile(
    r"qualifier|challenger|academy|showmatch|cct\b|epl-open|closed-qualifier|"
    r"open-qualifier|female|saqu|dust2\.us|rising-event|circuit-x|"
    r"2027|2028|2029",
    re.I,
)
_INCLUDE = re.compile(
    r"major|blast-open|blast-premier|blast-bounty|blast-tv|blast-rivals|"
    r"esports-world-cup|\bewc\b|"
    r"\biem-|"
    r"esl-pro-league|"
    r"pgl-|starladder|star-ladder|\brmr\b",
    re.I,
)


def is_popular_event(slug: str, name: str = "") -> bool:
    text = f"{slug} {name}".strip()
    if not text:
        return False
    if _EXCLUDE.search(text):
        return False
    return bool(_INCLUDE.search(text))
