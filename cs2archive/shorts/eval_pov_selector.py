"""Grade POV selectors against competitor view data.

The listener picks one POV per fixture (``select_best_card``) and orders the
day's fixtures (``order_matches_by_demand``). Both are decisions about *rank*,
so the yardstick is rank accuracy, not regression loss:

* ``within_fixture`` — given the POVs of one fixture, does the selector pick the
  one that got the most views? Pairwise accuracy over every ordered pair, plus
  top-1. This is the listener's per-match job.
* ``day_top1`` — given a day's fixtures, does it pick the best one? This is the
  scarce-slot job (2 uploads/day).
* ``leave_one_channel_out`` — train on every channel but one, grade on the
  held-out channel. A model that only wins in-sample is fitting channel
  structure, not demand; this is the test that catches it.

Baselines are always reported: ``rating`` (the shipped pick rule) and
``random``. A selector that cannot beat rating has no business shipping.

Usage:
    python -m cs2archive.shorts.eval_pov_selector
    python -m cs2archive.shorts.eval_pov_selector --dataset .data/pro_pov_dataset.jsonl
"""
from __future__ import annotations

import argparse
import json
import math
import random
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

from cs2archive.shorts.fit_clip_weights import spearman  # noqa: E402
from cs2archive.shorts.fit_pov_weights import (  # noqa: E402
    REF_ALPHAS,
    features_from_row,
    label_views,
    match_key,
    predict_log_views,
    train_run,
)

DATASET = ROOT / ".data" / "pro_pov_dataset.jsonl"
OUT_DEFAULT = ROOT / "exports" / "pov_market" / "selector_eval.json"
# Best LR scale from the pooled sweep; fixed so folds are comparable.
LR_SCALE = 0.5
MIN_FIXTURE_ROWS = 2
MIN_DAY_ROWS = 3
MIN_LOCO_ROWS = 20


def load_rows(path: Path | None = None) -> list[dict]:
    with Path(path or DATASET).open(encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def rating_of(row: dict) -> float:
    try:
        return float(row.get("rating") or 0.0)
    except (TypeError, ValueError):
        return 0.0


def random_of(rows: list[dict]) -> dict[int, float]:
    """Stable per-row noise, so the baseline is reproducible."""
    rng = random.Random(0)
    return {id(row): rng.random() for row in rows}


def _groups(rows: list[dict], key) -> list[list[dict]]:
    buckets: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        if label_views(row) > 0:
            buckets[key(row)].append(row)
    return list(buckets.values())


def within_fixture(rows: list[dict], predictors: dict) -> dict:
    """Pairwise accuracy and top-1 over same-fixture POV sets."""
    fixtures = [g for g in _groups(rows, match_key) if len(g) >= MIN_FIXTURE_ROWS]
    out = {}
    for name, predict in predictors.items():
        hit = total = top1_hit = top1_n = 0
        for items in fixtures:
            preds = [predict(row) for row in items]
            actual = [math.log10(label_views(row)) for row in items]
            for i in range(len(items)):
                for j in range(i + 1, len(items)):
                    if actual[i] == actual[j]:
                        continue
                    total += 1
                    hit += (preds[i] > preds[j]) == (actual[i] > actual[j])
            top1_n += 1
            best = actual[max(range(len(items)), key=lambda i: preds[i])]
            top1_hit += best >= max(actual) - 1e-12
        out[name] = {
            "fixtures": len(fixtures),
            "pairs": total,
            "pairwise_acc": round(hit / total, 3) if total else None,
            "top1_acc": round(top1_hit / top1_n, 3) if top1_n else None,
        }
    return out


def day_top1(rows: list[dict], predictors: dict) -> dict:
    """Does the selector pick the day's best fixture?"""
    days = [g for g in _groups(rows, lambda r: str(r.get("published_at") or "")[:10])
            if len(g) >= MIN_DAY_ROWS]
    out = {}
    for name, predict in predictors.items():
        hit = 0
        for items in days:
            preds = [predict(row) for row in items]
            actual = [math.log10(label_views(row)) for row in items]
            hit += actual[max(range(len(items)), key=lambda i: preds[i])] \
                >= max(actual) - 1e-12
        out[name] = {
            "days": len(days),
            "top1_acc": round(hit / len(days), 3) if days else None,
        }
    return out


def video_spearman(rows: list[dict], predictors: dict) -> dict:
    out = {}
    for name, predict in predictors.items():
        pairs = [(predict(row), math.log10(label_views(row)))
                 for row in rows if label_views(row) > 0]
        out[name] = round(spearman([p[0] for p in pairs], [p[1] for p in pairs]), 3) \
            if len(pairs) >= 3 else None
    return out


def _alphas() -> dict:
    return {k: (v * LR_SCALE if k not in ("bias", "channel", "l2") else v)
            for k, v in REF_ALPHAS.items()}


def fit(rows: list[dict]) -> dict:
    """Fit on ``rows``; returns the weights (channel bias is a training device)."""
    weights, _bias, _history, _epoch, _mse = train_run(
        rows, rows, _alphas(), max_epochs=40, patience=5)
    return weights


def leave_one_channel_out(rows: list[dict]) -> dict:
    """Train on every channel but one, grade on the held-out channel.

    A pooled fit that wins in-sample but collapses here is fitting channel
    structure (which channel a row came from) rather than demand.
    """
    channels = sorted({str(row.get("channel") or "") for row in rows})
    out = {}
    for held in channels:
        train = [r for r in rows if str(r.get("channel") or "") != held]
        test = [r for r in rows if str(r.get("channel") or "") == held]
        if len(test) < MIN_LOCO_ROWS or len(train) < MIN_LOCO_ROWS:
            out[held] = {"rows": len(test), "skipped": "too few rows"}
            continue
        weights = fit(train)
        block = within_fixture(test, {
            "model": lambda r, w=weights: predict_log_views(features_from_row(r), w),
            "rating": rating_of,
        })
        out[held] = {
            "rows": len(test),
            "model_pairwise": block["model"]["pairwise_acc"],
            "rating_pairwise": block["rating"]["pairwise_acc"],
            "model_spearman": video_spearman(test, {
                "model": lambda r, w=weights: predict_log_views(features_from_row(r), w),
            })["model"],
        }
    return out


def evaluate(rows: list[dict], *, weights: dict | None = None) -> dict:
    """Full report: shipped rule vs a model fitted on these rows vs random."""
    weights = fit(rows) if weights is None else weights
    noise = random_of(rows)
    predictors = {
        "rating": rating_of,
        "model": lambda r: predict_log_views(features_from_row(r), weights),
        "random": lambda r: noise[id(r)],
    }
    return {
        "rows": len(rows),
        "channels": sorted({str(r.get("channel") or "") for r in rows}),
        "within_fixture": within_fixture(rows, predictors),
        "day_top1": day_top1(rows, predictors),
        "video_spearman": video_spearman(rows, predictors),
        "leave_one_channel_out": leave_one_channel_out(rows),
    }


def format_report(result: dict) -> str:
    lines = [f"selector eval — {result['rows']} rows, "
             f"{len(result['channels'])} channel(s)"]
    lines.append("")
    lines.append("  within-fixture        fixtures  pairs   pairwise   top1")
    for name, block in result["within_fixture"].items():
        lines.append(f"  {name:<20} {block['fixtures']:>8} {block['pairs']:>6} "
                     f"{_fmt(block['pairwise_acc']):>10} {_fmt(block['top1_acc']):>6}")
    lines.append("")
    lines.append("  day top-1             days   top1")
    for name, block in result["day_top1"].items():
        lines.append(f"  {name:<20} {block['days']:>4} {_fmt(block['top1_acc']):>6}")
    lines.append("")
    lines.append("  video spearman")
    for name, value in result["video_spearman"].items():
        lines.append(f"  {name:<20} {_fmt(value):>6}")
    lines.append("")
    lines.append("  leave-one-channel-out   rows   model   rating")
    for channel, block in result["leave_one_channel_out"].items():
        if block.get("skipped"):
            lines.append(f"  {channel:<22} {block['rows']:>5}   ({block['skipped']})")
            continue
        lines.append(f"  {channel:<22} {block['rows']:>5} "
                     f"{_fmt(block['model_pairwise']):>7} "
                     f"{_fmt(block['rating_pairwise']):>8}")
    return "\n".join(lines)


def _fmt(value) -> str:
    return "n/a" if value is None else f"{value:.3f}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dataset", type=Path, default=DATASET)
    parser.add_argument("--out", type=Path, default=OUT_DEFAULT)
    parser.add_argument("--no-write", action="store_true")
    args = parser.parse_args(argv)

    rows = load_rows(args.dataset)
    if not rows:
        sys.stderr.write(f"no rows in {args.dataset}\n")
        return 1
    result = evaluate(rows)
    print(format_report(result))
    if not args.no_write:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(result, indent=2), encoding="utf-8")
        print(f"\nwrote {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
