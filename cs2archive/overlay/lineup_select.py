"""Throw selection for the util-cam PiP overlay.

Canon pipeline (``overlay_pov.run_overlay``) integration:

1. **Best per type** — a POV player repeats lineups across rounds. PiP shows
   the strongest lineup per util type (blind effect first, lineup strength
   second, earliest tick tiebreak) — an early dud never shadows a later
   real lineup. Applied both when rendering flight clips and when counting
   expected clips so the hard-fail validation stays honest.
2. **Straightforwardness** — wraps CS2UtilArchive's ``classify_throw``
   (``cs2archive/render/volumes.py``): LOS eye->detonate, same air volume,
   exit distance, range, rise. Fail-safe: missing mesh / trajectories /
   scipy → straightforward (no PiP).

No frame holds are inserted here: the lineup aim hold comes from the
in-game capture (CS2UtilArchive pauses with ``mirv_fov``), so this module
never touches the video or the round_offsets sidecar.
"""
from __future__ import annotations

import math
import sys
from pathlib import Path
from typing import Any

from cs2archive.overlay._common import (
    _log,
    prefer_cs2util_scripts,
)

# Fallback release-spot tolerance for util types CS2UtilArchive doesn't list.
DEFAULT_SPOT_TOLERANCE = 96.0

# High-arc tosses that stay in the thrower's own air volume for a long run are
# open lobs, not lineups: the sightline is blocked by geometry FAR along the
# path, so any stand/aim roughly works. CS2UtilArchive's ``classify_throw``
# marks ANY throw with ``rise >= RISE_MIN`` as non-straightforward, which
# over-includes these (e.g. a long intuitive HE at 45s). A genuine loft over a
# nearby wall leaves the thrower's volume almost immediately (tiny exit_dist).
# Tunable: raise to accept more lobs as intuitively straightforward.
LOFT_EXIT_MAX = 250.0


def is_intuitive_lob(*, los_open: bool, exit_dist: float) -> bool:
    """True when a blocked sightline is a long open lob, not a nearby loft.

    Only ever turns a non-straightforward verdict into straightforward (never
    the reverse), so it can only reduce freeze/PiP count.
    """
    return (not bool(los_open)) and float(exit_dist) >= LOFT_EXIT_MAX

_GRID_CACHE: dict[str, Any] = {}


def _cs2util(name: str):
    """Import a symbol from the sibling CS2UtilArchive checkout (or None)."""
    prefer_cs2util_scripts()
    try:
        if name == "cluster_throws_grid":
            from rank_utils import cluster_throws_grid
            return cluster_throws_grid
        if name == "release_tolerance":
            from select_top_utils import (
                release_spot_tolerance_for,
                RELEASE_SPOT_TOLERANCE_BY_UTIL_TYPE,
            )
            return release_spot_tolerance_for, RELEASE_SPOT_TOLERANCE_BY_UTIL_TYPE
        if name == "volumes":
            from render.volumes import (
                build_watershed_volumes,
                exit_distance,
                classify_throw,
            )
            return build_watershed_volumes, exit_distance, classify_throw
        if name == "los":
            from render.map_collision import closest_hit
            return closest_hit
        if name == "throw_type":
            from throw_type import (
                classify,
                freeze_anchor_tick,
                ANCHOR_BEFORE_THROW,
                FREEZE_SECONDS,
            )
            return classify, freeze_anchor_tick, ANCHOR_BEFORE_THROW, FREEZE_SECONDS
    except Exception:
        return None
    return None


def lineup_tolerance_for(util_type: str) -> float:
    """Release/landing clustering tolerance from CS2UtilArchive's table.

    Single source of truth is
    ``scripts/select_top_utils.py::RELEASE_SPOT_TOLERANCE_BY_UTIL_TYPE``
    (smoke/fire 96u, flash/he 128u). Hard-fails when that table is
    unreachable — a silent local fallback would quietly re-tune dedupe.
    """
    got = _cs2util("release_tolerance")
    if got is None:
        _log("[ERROR] CS2UtilArchive release-spot tolerance table unavailable "
             "(scripts/select_top_utils.py) — refusing to guess dedupe tolerance")
        sys.exit(1)
    release_spot_tolerance_for, _table = got
    try:
        return float(release_spot_tolerance_for(util_type, 96.0))
    except Exception as e:
        _log(f"[ERROR] tolerance lookup failed for {util_type!r}: {e}")
        sys.exit(1)


def _xyz(t: dict[str, Any], prefix: str) -> tuple[float, float, float] | None:
    try:
        return (float(t[f"{prefix}_x"]), float(t[f"{prefix}_y"]), float(t[f"{prefix}_z"]))
    except (KeyError, TypeError, ValueError):
        return None


def _dist(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    return ((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 + (a[2] - b[2]) ** 2) ** 0.5


def dedupe_throws_by_lineup(throws: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep the earliest throw per util type; repeats never PiP again.

    One smoke PiP per video, one flash, one HE, one fire — spots do not
    matter. Output sorted by throw_tick. Idempotent.

    DEPRECATED: kept for backward-compat only. The pipeline now uses
    ``keep_best_per_type`` (strongest lineup per type, not earliest), which
    subsumes this. Do not use for new call sites.
    """
    ordered = sorted(throws, key=lambda t: int(t.get("throw_tick", 0)))
    seen: set[str] = set()
    kept: list[dict[str, Any]] = []
    dropped = 0
    for t in ordered:
        ut = str(t.get("util_type", "unknown")).lower()
        if ut == "decoy":
            kept.append(t)
            continue
        if ut in seen:
            dropped += 1
            _log(f"  [lineup] {ut} t{t.get('throw_tick')} already PiP'd — skipping repeat")
            continue
        seen.add(ut)
        kept.append(t)
    if dropped:
        _log(f"  [lineup] deduped {dropped} repeat-util throws "
             f"({len(throws)} -> {len(kept)} PiPs)")
    return kept


def _throw_rank_key(t: dict[str, Any]) -> tuple:
    """Best-per-type ranking: blind effect first, lineup strength second,
    earliest tick tiebreak (smaller sorts first = better)."""
    try:
        flashed = int(t.get("enemies_flashed") or 0)
    except (TypeError, ValueError):
        flashed = 0
    try:
        dmg = float(t.get("damage_dealt") or 0)
    except (TypeError, ValueError):
        dmg = 0.0
    rel = _xyz(t, "release") or _xyz(t, "throw")
    det = _xyz(t, "detonate") or _xyz(t, "land")
    rng = _dist(rel, det) if rel and det else 0.0
    return (-flashed, -dmg, -rng, int(t.get("throw_tick", 0)))


def keep_best_per_type(throws: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep the strongest lineup per util type (blind effect, then range,
    then earliest). Runs AFTER straightforward filtering: only lineups are
    ranked, so an early straightforward dud can never shadow a later real
    lineup — and a later dud can never displace an early one either.
    Decoys are never deduped (all kept). Output sorted by throw_tick.
    Idempotent.
    """
    best: dict[str, tuple[tuple, dict[str, Any]]] = {}
    decoys: list[dict[str, Any]] = []
    dropped = 0
    for t in throws:
        ut = str(t.get("util_type", "unknown")).lower()
        if ut == "decoy":
            decoys.append(t)
            continue
        key = _throw_rank_key(t)
        if ut not in best or key < best[ut][0]:
            if ut in best:
                dropped += 1
                _log(f"  [lineup] {ut} t{best[ut][1].get('throw_tick')} outranked "
                     f"by t{t.get('throw_tick')} — keeping best")
            best[ut] = (key, t)
        else:
            dropped += 1
            _log(f"  [lineup] {ut} t{t.get('throw_tick')} outranked — keeping best")
    kept = [t for _, t in best.values()] + decoys
    kept.sort(key=lambda t: int(t.get("throw_tick", 0)))
    if dropped:
        _log(f"  [lineup] kept best per type "
             f"({len(throws)} -> {len(kept)} PiPs)")
    return kept


def _util_key(t: dict[str, Any]) -> tuple:
    """Identity of a distinct lineup: map + type + side + landing spot.

    The same util thrown to the same cluster twice is one lineup (PiP'd
    once); the same type at a different spot is a different lineup (own
    PiP). Matches the util_id behind the shared render-dir slug
    (map:type:side:land), so a shared flight clip always exists for a kept
    throw. Throws with no landing data never collapse: they key on throw
    identity instead of a bogus shared origin.
    """
    ut = str(t.get("util_type", "unknown")).lower()
    side = str(t.get("thrower_side", "") or "").upper()
    try:
        land = (int(round(float(t["land_x"]))),
                int(round(float(t["land_y"]))),
                int(round(float(t["land_z"]))))
    except (KeyError, TypeError, ValueError):
        land = None
    if not land or land == (0, 0, 0):
        return (ut, side, "noid", str(t.get("throw_id", "")),
                int(t.get("throw_tick", 0)))
    map_name = str(t.get("map_name") or t.get("map") or "")
    return (map_name, ut, side, land)


def keep_first_per_util(throws: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep the first occurrence per distinct lineup (util).

    Same landing cluster PiP'd once — a repeat of the same util never PiPs
    again. Distinct spots of the same type each get their own PiP. No
    ranking: the earliest instance wins, period. Decoys are never deduped
    (all kept). Output sorted by throw_tick. Idempotent.
    """
    seen: dict[tuple, dict[str, Any]] = {}
    decoys: list[dict[str, Any]] = []
    dropped = 0
    ordered = sorted(throws, key=lambda t: int(t.get("throw_tick", 0)))
    for t in ordered:
        ut = str(t.get("util_type", "unknown")).lower()
        if ut == "decoy":
            decoys.append(t)
            continue
        key = _util_key(t)
        if key in seen:
            dropped += 1
            _log(f"  [lineup] util t{t.get('throw_tick')} already PiP'd — "
                 f"skipping repeat")
            continue
        seen[key] = t
    kept = list(seen.values()) + decoys
    kept.sort(key=lambda t: int(t.get("throw_tick", 0)))
    if dropped:
        _log(f"  [lineup] kept first per util "
             f"({len(throws)} -> {len(kept)} PiPs)")
    return kept


def select_window_throws(
    throws: list[dict[str, Any]],
    round_tick_ranges: dict[int, tuple[int, int]] | None,
) -> list[dict[str, Any]]:
    """Keep throws inside the recorded CSDM play windows.

    Dedupe must run on this subset: an earliest instance lost to the
    freeze/death cut must not shadow a watchable repeat of the same lineup.
    """
    if not round_tick_ranges:
        return list(throws)
    from cs2archive.overlay.overlay_utilcams import _play_window_for_throw
    return [
        t for t in throws
        if _play_window_for_throw(int(t.get("throw_tick", -1)), round_tick_ranges) is not None
    ]


# -- Straightforwardness wrapper -------------------------------------------


def _volume_grid(map_name: str):
    if map_name in _GRID_CACHE:
        return _GRID_CACHE[map_name]
    got = _cs2util("volumes")
    if got is None:
        return None
    build_watershed_volumes, _exit, _cls = got
    try:
        grid = build_watershed_volumes(map_name)
    except Exception as e:
        _log(f"  [freeze] no volume grid for {map_name} ({e}) — all throws straightforward")
        return None
    _GRID_CACHE[map_name] = grid
    return grid


def classify_throws_straightforward(
    throws: list[dict[str, Any]],
    *,
    data_dir: Path | None,
    map_name: str,
) -> dict[str, bool]:
    """Map throw_id -> True (straightforward toss, no freeze needed).

    Reference assembly mirrors CS2UtilArchive's temp/classify_nuke_map.py:
    trajectory xyz + eye=(throw_x,y,z) -> exit_distance on the watershed
    grid, los via closest_hit eye->detonate, rise = peak_z - eye_z.
    ANY failure (no trajectories, no mesh, short track) fails SAFE to True.
    """
    out: dict[str, bool] = {str(t.get("throw_id", "")): True for t in throws}
    got = _cs2util("volumes")
    if got is None:
        _log("  [freeze] CS2Util volumes unavailable — all throws straightforward")
        return out
    _build, exit_distance, classify_throw = got
    closest_hit = _cs2util("los")

    traj_by_id: dict[str, Any] = {}
    if data_dir is not None:
        tp = Path(data_dir) / "trajectories.parquet"
        if tp.is_file():
            try:
                import pandas as pd
                df = pd.read_parquet(tp)
                for tid, sub in df.groupby("throw_id"):
                    traj_by_id[str(tid)] = sub.sort_values("tick")
            except Exception as e:
                _log(f"  [freeze] trajectories unreadable ({e}) — all straightforward")
                return out
    if not traj_by_id:
        return out

    grid = _volume_grid(map_name)
    if grid is None:
        return out

    import numpy as np
    for t in throws:
        tid = str(t.get("throw_id", ""))
        try:
            sub = traj_by_id.get(tid)
            if sub is None or len(sub) < 4:
                continue
            xyz = sub[["x", "y", "z"]].to_numpy(float)
            eye = (float(t["throw_x"]), float(t["throw_y"]), float(t["throw_z"]))
            det = (float(t["detonate_x"]), float(t["detonate_y"]), float(t["detonate_z"]))
            dv = (det[0] - eye[0], det[1] - eye[1], det[2] - eye[2])
            dist = math.sqrt(dv[0] ** 2 + dv[1] ** 2 + dv[2] ** 2)
            if closest_hit is not None and dist > 1e-6:
                los_open = closest_hit(eye, dv, dist, map_name=map_name) is None
            else:
                # No mesh to test against, or eye == detonate (drop at feet):
                # sightline is trivially open -> straightforward, no freeze.
                los_open = True
            ex, rng, ev, lv = exit_distance(grid, np.asarray(xyz, dtype=float), eye)
            rise = float(t.get("peak_z", eye[2])) - eye[2]
            straight = bool(classify_throw(
                los_open=bool(los_open), same_volume=(ev == lv),
                exit_dist=float(ex), total_range=float(rng), rise=float(rise),
            ))
            if not straight and is_intuitive_lob(
                los_open=bool(los_open), exit_dist=float(ex)
            ):
                # Long open lob: blocked sightline is far along the path, so
                # the toss is intuitive and needs no lineup freeze/PiP.
                straight = True
                _log(f"  [freeze] {t.get('util_type')} t{t.get('throw_tick')} "
                     f"open lob (exit={ex:.0f} rng={rng:.0f}) — straightforward")
            out[tid] = straight
            if not straight:
                _log(f"  [freeze] lineup {t.get('util_type')} t{t.get('throw_tick')} "
                     f"(los_open={int(bool(los_open))} same_vol={int(ev == lv)} "
                     f"exit={ex:.0f} rng={rng:.0f} rise={rise:.0f})")
        except Exception:
            continue
    n_lineups = sum(1 for v in out.values() if not v)
    _log(f"  [freeze] {n_lineups} non-straightforward of {len(out)} throws")
    return out


# -- Anchor / hold specs ----------------------------------------------------


def split_straightforward(
    throws: list[dict[str, Any]],
    *,
    data_dir: Path | None,
    include_straightforward: bool = True,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Partition throws into (lineups, straightforward).

    Lineups (non-straightforward) are the ONLY throws that get rendered,
    PiP'd, and frozen. Straightforward tosses are dropped entirely.
    Fail-safe: when classification cannot actually run (no trajectories,
    no volume grid), NOTHING is dropped — a PiP with a straightforward
    throw beats a missing-PiP validation failure.
    The gate is OFF by default (``include_straightforward=True``): every
    throw counts as a lineup (first-per-util selection downstream still
    PiPs each distinct lineup once). Pass ``include_straightforward=False``
    (--straightforward-filter) to re-enable the gate while it is fragile.
    """
    if not throws:
        return [], []
    if include_straightforward:
        _log(f"  [lineup] straightforward filter disabled — keeping all "
             f"{len(throws)} throws")
        return list(throws), []
    first = throws[0]
    map_name = str(first.get("map_name") or first.get("map") or "")
    trajs = Path(data_dir) / "trajectories.parquet" if data_dir is not None else None
    if trajs is None or not trajs.is_file() or not map_name \
            or _cs2util("volumes") is None or _volume_grid(map_name) is None:
        _log("  [lineup] straightforward filter unavailable "
             "(no trajectories/grid) — keeping all throws")
        return list(throws), []
    straight = classify_throws_straightforward(
        throws, data_dir=data_dir, map_name=map_name,
    )
    keep = [t for t in throws if not straight.get(str(t.get("throw_id", "")), True)]
    drop = [t for t in throws if straight.get(str(t.get("throw_id", "")), True)]
    if drop:
        _log(f"  [lineup] {len(drop)} straightforward throw(s) excluded "
             f"(no render/PiP/freeze): "
             + ", ".join(f"{t.get('util_type')} t{t.get('throw_tick')}" for t in drop[:8]))
    return keep, drop

