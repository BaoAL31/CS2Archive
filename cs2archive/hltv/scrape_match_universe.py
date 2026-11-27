"""Scrape the absolute HLTV match universe.

The FACEIT pug selector is trustworthy because the FACEIT API gives a COMPLETE
game history per player, so the negative set is absolute. HLTV has no such API,
so the equivalent is every completed match on ``/results``. Without it any fit is
confounded: a relative negative set (other channels' coverage) forces the
channels to look complementary, which is exactly what happened when it was tried
— held-out AUC 0.146 and 0.128, i.e. confidently inverted.

Writes ``.data/hltv_match_universe.json``. Resumable: pages are appended in
order and the next run continues from the last full page.

    python -m cs2archive.hltv.scrape_match_universe [--stop-before YYYY-MM-DD]

Consumed by ``cs2archive.selection.benchmark``.
"""

from __future__ import annotations

import argparse
import json
import re
from datetime import date
from pathlib import Path

from bs4 import BeautifulSoup

from scrapers.hltv_acquire import fetch_hltv_page_html

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / ".data" / "hltv_match_universe.json"
DONE = OUT.with_suffix(".done")
PAGE = 100
MAX_OFFSET = 20000
MONTHS = {m: i for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july",
     "august", "september", "october", "november", "december"], 1)}
HEADLINE = re.compile(
    r"results for\s+([a-z]+)\s+(\d{1,2})(?:st|nd|rd|th)?\s+(\d{4})", re.I)


def headline_date(text: str) -> date | None:
    """The date a results block belongs to, from its ``Results for ...`` header."""
    match = HEADLINE.search((text or "").strip())
    if not match:
        return None
    month = MONTHS.get(match.group(1).lower())
    if not month:
        return None
    try:
        return date(int(match.group(3)), month, int(match.group(2)))
    except ValueError:
        return None


def parse_results(html: str) -> list[dict]:
    """Completed matches on a results page, with the date of their block."""
    soup = BeautifulSoup(html, "lxml")
    holder = soup.select_one(".results-holder")
    if holder is None:
        return []
    rows: list[dict] = []
    current: date | None = None
    for node in holder.descendants:
        if not getattr(node, "name", None):
            continue
        classes = node.get("class") or []
        if "standard-headline" in classes:
            current = headline_date(node.get_text(" ", strip=True))
            continue
        if node.name != "div" or "result-con" not in classes:
            continue
        link = node.select_one('a[href*="/matches/"]')
        if not link:
            continue
        match = re.search(r"/matches/(\d+)/([^/?#]+)", link["href"])
        if not match:
            continue
        event = node.select_one(".event-name")
        teams = [t.get_text(" ", strip=True) for t in node.select(".team")][:2]
        rows.append({
            "match_id": match.group(1),
            "slug": match.group(2),
            "event": event.get_text(" ", strip=True) if event else "",
            "teams": teams,
            "date": current.isoformat() if current else None,
        })
    return rows


def scrape(stop_before: date) -> list[dict]:
    rows: list[dict] = []
    seen: set[str] = set()
    offset = 0
    if OUT.exists():
        rows = json.loads(OUT.read_text(encoding="utf-8"))
        seen = {r["match_id"] for r in rows}
        # round UP: a page that yielded a duplicate must not be re-fetched, or
        # it looks like "no new rows" and the run stops early
        offset = ((len(rows) + PAGE - 1) // PAGE) * PAGE
        print(f"resuming from {len(rows)} cached matches at offset {offset}")

    while offset < MAX_OFFSET:
        html = fetch_hltv_page_html(
            f"https://www.hltv.org/results?offset={offset}",
            wait_selector=".results-holder .result-con",
        )
        page = parse_results(html)
        if not page:
            print(f"offset {offset}: empty page, stopping")
            break
        fresh = [r for r in page if r["match_id"] not in seen]
        for row in fresh:
            seen.add(row["match_id"])
        rows.extend(fresh)
        dates = [r["date"] for r in page if r["date"]]
        oldest = min(dates) if dates else None
        print(f"offset {offset:5d}: {len(page):3d} rows, {len(fresh):3d} new, "
              f"oldest {oldest}, total {len(rows)}")
        if oldest and date.fromisoformat(oldest) < stop_before:
            print("reached stop date, done")
            break
        if not fresh:
            print("no new rows, stopping")
            break
        offset += PAGE
        OUT.write_text(json.dumps(rows), encoding="utf-8")

    OUT.write_text(json.dumps(rows, indent=1), encoding="utf-8")
    DONE.write_text("ok", encoding="utf-8")
    print(f"wrote {len(rows)} matches to {OUT}")
    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stop-before", default="2026-02-01",
                        help="stop once a page's oldest match predates this")
    parser.add_argument("--force", action="store_true",
                        help="re-scrape even if a completed run is cached")
    args = parser.parse_args()
    if DONE.exists() and not args.force:
        rows = json.loads(OUT.read_text(encoding="utf-8"))
        print(f"cached: {len(rows)} matches from {OUT} (--force to re-scrape)")
        return
    DONE.unlink(missing_ok=True)
    scrape(date.fromisoformat(args.stop_before))


if __name__ == "__main__":
    main()
