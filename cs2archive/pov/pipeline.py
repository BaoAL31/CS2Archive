"""
E2E pipeline: backlog metadata -> analyze -> render -> concat -> overlay -> outro -> thumbnail.
Reads all POV metadata from a backlog file.
Structured errors for agent parsing.
Auto-downloads missing demos from HuggingFace (if hf_root set) or falls back to CloakBrowser (if hltv_url set).

Usage:
    python cs2archive/pov/pipeline.py --backlog backlog/<match_slug>/<priority>/<slug>.json [--step N] [--raw-only]

    Steps (use --step N to start at a specific step):
  1 = analyze    csdm analyze the demo
  2 = render     Render all rounds as POV clips
  3 = concat     Concatenate rounds; raw-only copies combined to youtube/
  4 = overlay    Util-cam PiPs + input overlay (default product; skipped with --raw-only)
  5 = outro      Generate 5s silent outro, concat onto video.mp4
  6 = thumbnail  Generate 1280x720 thumbnail + write upload_meta.json
  7 = cleanup    Remove renders folder + pipeline state

NOTE: Uploading is NOT done by the pipeline. The pipeline only produces the
finished video, thumbnail, and upload_meta.json (title/description/tags/
thumbnail_path/youtube_id=None/upload_status="pending"). A separate script,
cs2archive/upload/upload_pending.py, scans every upload_meta.json under youtube/ and
uploads any that are still pending.

Default product is one overlay variant at youtube/{run_id}_overlay/.
Pass --raw-only for youtube/{run_id}/ with no overlay.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import traceback
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]

from cs2archive.upload.assign_playlist import normalize_playlist_name
from cs2archive.config import settings, apply_runtime_env
from cs2archive.paths import pov_dir as _pov_dir, run_id_from_name as _slug
from cs2archive.paths import hook_dir as _hook_dir, intro_dir as _intro_dir
from cs2archive.pov.round_windows import (
    DEADAIR_SPAN_TICKS,
    dump_round_windows,
    load_voided_rounds,
    plan_round_windows,
    write_voided_rounds,
)

apply_runtime_env()
try:
    from huggingface_hub import hf_hub_download
except ImportError:
    # The Windows conda env carries huggingface_hub; minimal Linux envs may not.
    # HF demo pull is optional — _ensure_demo already degrades to CloakBrowser,
    # so keep importing the pipeline instead of failing at module load.
    hf_hub_download = None  # type: ignore[assignment]
STATE_DIR = PROJECT_ROOT / ".pipeline"
STATE_DIR.mkdir(parents=True, exist_ok=True)
os.chdir(str(PROJECT_ROOT))

CSDM = settings.csdm_cmd
PY = sys.executable

STEPS = {
    1: "analyze",
    2: "render",
    3: "concat",
    4: "overlay",
    5: "outro",
    6: "thumbnail",
    7: "cleanup",
}

REQUIRED_META_FIELDS = [
    "player",
    "map",
    "hltv_url",
    "steam_id",
    "demo_path",
    "ratings_path",
    "tournament",
]


def _tournament_logo_path(tournament: str, hf_root: str) -> Path | None:
    """Return a logo image path for known tournaments (e.g. EWC 2026), else None."""
    t = (tournament or "").lower()
    h = (hf_root or "").lower()
    if "esports world cup" in t or h == "esports_world_cup_2026" or "ewc" in h:
        p = PROJECT_ROOT / "assets" / "tournaments" / "ewc_2026.png"
        if p.exists():
            return p
    return None


def _tournament_label(tournament: str, hf_root: str) -> str:
    """Text chip for the thumbnail instead of a logo badge (e.g. 'EPL 24')."""
    import re

    t = (tournament or "").lower()
    h = (hf_root or "").lower()
    if "esl pro league" in t or "esl-pro-league" in h or "esl_pro_league" in h:
        m = re.search(r"season[ _-]*(\d+)", t) or re.search(r"season[ _-]*(\d+)", h)
        return f"EPL {m.group(1)}" if m else "EPL"
    return ""


def pipeline_error(step: int, code: str, message: str) -> str:
    payload = json.dumps({
        "error": True,
        "step": step,
        "step_name": STEPS.get(step, "unknown"),
        "code": code,
        "message": message,
    })
    return f"[PIPELINE_ERROR] {payload}"


def fail(step: int, code: str, message: str) -> None:
    print(pipeline_error(step, code, message))
    sys.exit(1)


def load_state(run_id: str) -> dict:
    path = STATE_DIR / f"{run_id}.json"
    if path.exists():
        return json.loads(path.read_text())
    return {"step": 1, "data": {}}


GLOBAL_LOCK_PATH = STATE_DIR / "pipeline.lock"


def acquire_global_lock() -> object:
    """Fail fast if another pipeline run is already active.

    Two pipelines sharing one CS2/HLAE (and one render dir) corrupt each
    other into unusable outputs (57 GB duplicated concat, 2026-10-07 — two
    overlapping resumes racing the same folder). The OS releases the
    byte-range lock when the holder exits for ANY reason (clean exit, crash,
    kill), so a stale lock is impossible and no override flag is needed.
    """
    fd = os.open(str(GLOBAL_LOCK_PATH),
                 os.O_CREAT | os.O_RDWR, 0o644)
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            # POSIX: advisory flock, released by the OS on any exit (mirrors
            # the listener's SingleInstance lock on Windows/POSIX).
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (ImportError, OSError):
        os.close(fd)
        fail(0, "PIPELINE_ALREADY_RUNNING",
             f"another pipeline run holds {GLOBAL_LOCK_PATH} — "
             f"wait for it to finish instead of running two at once")
    return fd


def release_global_lock(fd: object) -> None:
    try:
        os.close(fd)
    except OSError:
        pass


def save_state(run_id: str, state: dict) -> None:
    (STATE_DIR / f"{run_id}.json").write_text(json.dumps(state, indent=2))


def _minimize_cs2() -> None:
    """Minimize the CS2 window.

    A plain import now: before CR-01 this loaded cs2_minimizer.py through
    importlib.util.spec_from_file_location purely to dodge the CS2UtilArchive copy that
    shadowed ours on sys.path (the package makes the shadowing impossible).
    """
    from cs2archive.cs2_minimizer import ensure_cs2_closed

    ensure_cs2_closed()


def run_id_from_name(name: str) -> str:
    return _slug(name)


def pov_render_dir(dem_stem: str, player: str) -> Path:
    return _pov_dir(dem_stem, player)


# Fields that record a *finished* upload. Step 6 rewrites upload_meta.json on
# every run, and hard-coding these to None/"pending" is what let the already
# published sh1ro Anubis be uploaded a second time (2026-10-25): the rerun made
# a published POV look like a brand-new pending upload.
_UPLOAD_RECEIPT_FIELDS = (
    "youtube_id",
    "upload_status",
    "bilibili_aid",
    "bilibili_upload_status",
)


def merge_upload_meta(existing: object, fresh: dict) -> dict:
    """Merge a freshly built upload_meta over the one already on disk (pure).

    The fresh dict wins for everything it legitimately owns (title, paths, the
    new render's own fields). A *published* upload receipt is carried forward
    instead of being cleared, so a rebuild cannot silently re-upload a video
    that is already live; ``rebuilt_after_upload`` records that the video file
    was rebuilt after publication, which is the signal a human needs to decide
    whether to publish the new render on purpose.
    """
    if not isinstance(existing, dict):
        return dict(fresh)
    merged = {**fresh}
    prior_id = existing.get("youtube_id")
    if existing.get("upload_status") == "completed" and prior_id:
        for field in _UPLOAD_RECEIPT_FIELDS:
            if existing.get(field) is not None:
                merged[field] = existing[field]
        merged["rebuilt_after_upload"] = True
    return merged


def _faceit_rename_map(demo_path: Path) -> dict:
    """Build {SteamID64 -> canonical pro name} for recognized pros in a FACEIT demo.

    Players often change their in-game FACEIT name to avoid recognition, so the
    rendered HUD shows each recognized pro's canonical name instead of the demo's
    recorded (possibly disguised) name. Only pros we actually recognize are
    renamed; everyone else keeps their recorded name.
    """
    from cs2archive.faceit.faceit_names import known_pro_steam_ids

    if not demo_path or not demo_path.exists():
        return {}
    try:
        import demoparser2 as dp
        info = dp.DemoParser(str(demo_path)).parse_player_info()
        steam_ids = {str(r.get("steamid", "")).strip() for _, r in info.iterrows()}
    except Exception:
        return {}
    pro_names = known_pro_steam_ids()  # steam_id_64 -> canonical pro name
    from cs2archive.overlay.swift_demoui import _strip_markup
    rename_map = {}
    for sid in steam_ids:
        name = pro_names.get(sid)
        if name:
            rename_map[sid] = _strip_markup(name)
    return rename_map


# FACEIT POVs enable voice comms by default ONLY when the demo has enough
# real voice to be worth it (Swift HUD + comms mix). Below this many seconds of
# POV-team voice, default stays OFF to avoid mixing near-empty comms.
VOICE_AUTO_MIN_TEAM_SECONDS = 180.0  # ~3 min of team voice


def _faceit_voice_enabled(demo_path: Path, steam_id: str) -> bool:
    """Whether a FACEIT demo warrants voice by default (enough team voice).

    Auto-detection: enable voice only if the POV player's team has at least
    VOICE_AUTO_MIN_TEAM_SECONDS of recorded voice. Absent/unknown → False so we
    never default into mixing a demo that has no real comms.
    """
    if not demo_path or not demo_path.exists():
        return False
    try:
        from cs2archive.faceit.mix_team_voice import pov_team_voice_seconds
        secs = pov_team_voice_seconds(demo_path, steam_id)
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(
            "FACEIT voice comms required, but voice detection failed: "
            f"{type(e).__name__}: {e}"
        ) from e
    return secs >= VOICE_AUTO_MIN_TEAM_SECONDS


def _faceit_kd_from_demo(demo_path: Path, steam_id: str) -> tuple[int, int] | None:
    """(kills, deaths) for the POV player from the demo's player_death events.

    Fallback used when the backlog card lacks explicit kills/deaths (older match
    cards only stored the `kd` ratio). Matches csdm's convention: suicides
    (attacker == victim) and the knife round are excluded. None when unavailable
    or the player had zero deaths.
    """
    try:
        import demoparser2 as dp
        parser = dp.DemoParser(str(demo_path))
        deaths = parser.parse_event("player_death")
        round_starts = parser.parse_event("round_start")
    except Exception:
        return None
    if deaths is None or len(deaths) == 0:
        return None
    first_real_tick = 0
    if round_starts is not None and len(round_starts):
        r1 = round_starts[round_starts["round"] == 1]
        if len(r1):
            first_real_tick = int(r1["tick"].max())
    att = deaths["attacker_steamid"].astype(str)
    vic = deaths["user_steamid"].astype(str)
    core = deaths[(deaths["tick"] >= first_real_tick) & (att != vic)]
    kills = int((core["attacker_steamid"].astype(str) == steam_id).sum())
    deaths_n = int((core["user_steamid"].astype(str) == steam_id).sum())
    if deaths_n == 0:
        return None
    return kills, deaths_n


def _parse_backlog(path: str) -> dict:
    """Parse backlog .json file and validate required fields."""
    p = Path(path)
    if not p.exists():
        fail(0, "BACKLOG_NOT_FOUND", f"Backlog file not found: {p}")

    if p.suffix.lower() not in (".json",):
        fail(0, "BACKLOG_BAD_FORMAT", f"Backlog must be .json, got: {p.suffix}")

    try:
        meta = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        fail(0, "BACKLOG_PARSE_ERROR", f"Failed to parse {path}: {e}")

    missing = [f for f in REQUIRED_META_FIELDS if not meta.get(f)]
    # FACEIT matches have no HLTV url/ratings — those fields are optional there.
    if meta.get("is_faceit") or str(meta.get("demo_path", "")).replace("\\", "/").count("demos/faceit"):
        missing = [f for f in missing if f not in ("hltv_url", "ratings_path", "tournament")]
    if missing:
        fail(0, "BACKLOG_MISSING_FIELDS",
             f"Backlog missing required fields: {', '.join(missing)}")

    return meta


DEATH_CUT_TICKS = 256  # 4s of post-death action -> director cuts away
RESTART_GAP_TICKS = 2_880  # 45s after a restart-marker cluster = voided attempt


def _kill_list(data: dict) -> list[dict]:
    kills = data.get("kills", [])
    if isinstance(kills, dict):
        kills = list(kills.values())
    return [k for k in kills if isinstance(k, dict)]


def flag_round_risks(data: dict, pov_names: set[str]) -> list[str]:
    """Warn-only scan for rounds that will break/surprise the render.

    - Oversize spans (halftime/tech dead air): HLAE emits "Raw files not
      found" on huge sequences — trim to the action window instead.
    - POV death long before the last kill: the auto-director cuts to a
      teammate and no working lock exists on current builds (see gotchas).
    - Restart-marker clusters (simultaneous self-kills) followed by a long
      gap: voided tech attempt inside the span — review trim_manifest.
    Returns human-readable warnings; never fails.
    """
    names = {str(n).casefold() for n in pov_names if n}
    rounds = {}
    for r in data.get("rounds", []):
        try:
            rounds[int(r.get("number"))] = (int(r.get("startTick", 0)),
                                              int(r.get("endTick", 0)))
        except (TypeError, ValueError):
            continue
    real: dict[int, list[int]] = {}
    markers: dict[int, list[int]] = {}
    for k in _kill_list(data):
        try:
            rn, tick = int(k.get("roundNumber")), int(k.get("tick"))
        except (TypeError, ValueError):
            continue
        if not tick:
            continue
        if (k.get("killerName") or "") == (k.get("victimName") or ""):
            markers.setdefault(rn, []).append(tick)
        else:
            entry = (tick, str(k.get("victimName") or "").casefold())
            real.setdefault(rn, []).append(entry)
    warns: list[str] = []
    for rn, (a, b) in sorted(rounds.items()):
        ticks = sorted(t for t, _ in real.get(rn, []))
        if b - a > DEADAIR_SPAN_TICKS:
            warns.append(
                f"round {rn}: span {a}-{b} ({(b - a) / 64:.0f}s) — halftime/tech "
                f"dead air, HLAE will fail; trim to action window")
        deaths = sorted(t for t, v in real.get(rn, []) if v in names)
        if deaths and ticks and ticks[-1] - deaths[0] > DEATH_CUT_TICKS:
            warns.append(
                f"round {rn}: POV dies at {deaths[0]}, action runs to "
                f"{ticks[-1]} ({(ticks[-1] - deaths[0]) / 64:.0f}s later) — "
                f"director will cut away, no working lock on current build")
        clust = {}
        for t in markers.get(rn, []):
            clust[t] = clust.get(t, 0) + 1
        seen_first_cluster = False
        for t, n in sorted(clust.items()):
            if n < 3 or not (a + 128 < t < b - 128):
                continue
            if not seen_first_cluster:
                # Earliest cluster = legitimate round-start markers
                # (e.g. after halftime); only later clusters are restarts.
                seen_first_cluster = True
                continue
            after = [x for x in ticks if x > t]
            if after and after[0] - t > RESTART_GAP_TICKS:
                warns.append(
                    f"round {rn}: {n}x restart markers at {t}, next action "
                    f"{(after[0] - t) / 64:.0f}s later — possible voided "
                    f"tech attempt, review trim_manifest")
    return warns

def _harden_stdio() -> None:
    """Console encoding must never be able to kill a render."""
    from cs2archive.safe_stdio import safe_stdio

    safe_stdio()


def _overlay_inputs_hash(render_dir: Path) -> str:
    """Hash the inputs that decide where — and at what size — overlay frames land.

    combined.mp4's size plus the full sidecar contents: the sidecar carries the
    per-round tick spans and durations the compositor maps with, so ANY edit to
    it must invalidate a previously composited overlay.

    The delivery canvas is part of it too: the composite is baked at that size,
    so moving to a new one must re-composite. Without it a 4:3 overlay survived
    the switch to the fixed 2560x1440 canvas and shipped unstretched
    (2026-12-06: the pipeline reported "overlay video already exists").
    """
    import hashlib

    from cs2archive.capture_res import delivery_size

    h = hashlib.sha256()
    h.update(f"canvas={delivery_size()[0]}x{delivery_size()[1]}".encode())
    combined = render_dir / "combined.mp4"
    if combined.is_file():
        h.update(str(combined.stat().st_size).encode())
    for name in ("combined.round_offsets.json", "combined.sequence_ticks.json"):
        p = render_dir / name
        if p.is_file():
            h.update(name.encode())
            h.update(p.read_bytes())
    return h.hexdigest()


# The look an overlay is rendered with when nothing is pinned.
_DEFAULT_OVERLAY_LOOK = {
    "style": "auto",
    "anim": "instant",
    "keyboard": True,
    "straightforward_filter": False,
}


def _overlay_look(args) -> dict:
    """The overlay-render inputs that change what the composite LOOKS like.

    These are not sync inputs — ``_overlay_inputs_hash`` covers those — but
    they still decide whether an existing overlay video is the one that was
    asked for: a different button preset, press animation, keyboard on/off,
    straightforward-throw filter produces a different picture
    from the same combined.mp4. Values mirror exactly what ``step_overlay``
    passes to ``run_overlay``.

    """
    return {
        "style": getattr(args, "overlay_style", None) or _DEFAULT_OVERLAY_LOOK["style"],
        "anim": getattr(args, "overlay_anim", None) or _DEFAULT_OVERLAY_LOOK["anim"],
        "keyboard": bool(getattr(args, "keyboard", _DEFAULT_OVERLAY_LOOK["keyboard"])),
        "straightforward_filter": bool(getattr(
            args, "straightforward_filter",
            _DEFAULT_OVERLAY_LOOK["straightforward_filter"])),
    }


def _overlay_look_matches(youtube_dir: Path, look: dict) -> bool:
    """True only when the overlay in ``youtube_dir`` is recorded as rendered
    with exactly ``look``.

    Fails CLOSED. A missing or unreadable record means the look is unknown, and
    an unknown look must not be assumed to be the default one: a directory
    stamped before this record existed may hold a composite rendered with an
    explicit ``--overlay-style``, so reading it as ``auto`` would reuse the
    wrong picture. Failing closed costs one re-overlay (PiP clips and overlay
    batches are cached); failing open ships the wrong look.
    """
    stamp = youtube_dir / ".overlay_look.json"
    try:
        recorded = json.loads(stamp.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    recorded.pop("size", None)  # legacy key from a short-lived canvas stamp
    return recorded == look


# Provenance of the overlay work input (``.overlay_work/video.mp4``). The work
# copy is either the raw ``combined.mp4`` (hardlinked or copied) or a recovered
# overlay that was already composited. Re-running the overlay on a recovered
# composite double-composites it, so a rebuild must be able to tell the two
# apart — and must refuse to reuse a work copy whose provenance is unknown.
_WORK_PROVENANCE = "video.provenance.json"


def _write_work_provenance(work_dir: Path, kind: str, source: str, path: Path) -> None:
    """Record what ``.overlay_work/video.mp4`` actually is."""
    try:
        st = path.stat()
        (work_dir / _WORK_PROVENANCE).write_text(json.dumps({
            "kind": kind,
            "source": source,
            "size": st.st_size,
            "mtime": st.st_mtime,
        }, indent=2), encoding="utf-8")
    except OSError as e:
        print(f"  [warn] could not record overlay work provenance ({e})")


def _read_work_provenance(work_dir: Path, path: Path) -> dict | None:
    """Provenance of ``path``, or ``None`` when unknown or stale.

    Stale means the recorded size/mtime no longer match the file on disk: the
    work copy was replaced by something the record does not describe, so the
    record cannot be trusted to say what it is.
    """
    try:
        rec = json.loads((work_dir / _WORK_PROVENANCE).read_text(encoding="utf-8"))
        st = path.stat()
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(rec, dict):
        return None
    try:
        if int(rec.get("size", -1)) != st.st_size:
            return None
        if abs(float(rec.get("mtime", -1.0)) - st.st_mtime) > 1e-3:
            return None
    except (TypeError, ValueError):
        return None
    return rec


class Pipeline:
    def __init__(self, args):
        self.args = args
        self.meta = _parse_backlog(args.backlog)
        self._ensure_video_settings()

        self.player = self.meta["player"]
        self.map_name = self.meta["map"]
        self.hltv_url = self.meta.get("hltv_url", "")
        self.steam_id = self.meta.get("steam_id", "")
        self.tournament = self.meta.get("tournament", "")
        self.hf_root = self.meta.get("hf_root", "").strip()

        demo_path_str = self.meta.get("demo_path", "")
        self.demo_path = Path(demo_path_str) if demo_path_str else None

        self.is_faceit = bool(self.meta.get("is_faceit")) or bool(
            self.demo_path and "demos/faceit" in str(self.demo_path).replace("\\", "/")
        )
        self._voice_cache: bool | None = None
        self._rename_map: dict | None = None

        ratings_path_str = self.meta.get("ratings_path", "")
        self.ratings_json = Path(ratings_path_str) if ratings_path_str else PROJECT_ROOT / "demos" / "analysis" / ""

        avatar_path_str = self.meta.get("avatar_path", "")
        self.avatar_path = Path(avatar_path_str) if avatar_path_str else None

        self.start_step = args.step if args.step is not None else 1
        self._cli_step = args.step  # None = no explicit --step → allow auto-skip
        self.end_step = args.until if args.until is not None else max(STEPS.keys())
        # Post-pipeline upload spawn (default on: a hand-run pipeline uploads like
        # the listener's does). The listener passes --no-upload because it owns the
        # spawn so it can charge its daily-slot ledger.
        self.auto_upload = bool(getattr(args, "auto_upload", True))
        # Default is no-cleanup (skip step 7) unless --cleanup is passed.
        # Default run therefore stops after thumbnail (step 6), producing the
        # finished video + upload_meta.json but NOT uploading or cleaning up.
        if getattr(args, "no_cleanup", True) and self.end_step == max(STEPS.keys()):
            self.end_step = max(STEPS.keys()) - 1

        from scrapers.hltv_acquire import match_id_from_url
        from cs2archive.pov.variant import resolve_skip_overlay, youtube_dir_name

        if self.is_faceit:
            # FACEIT has no HLTV url — derive match id from demo stem / meta.
            self.match_id = self.meta.get("faceit_match_id") or (
                self.demo_path.stem.split(" - ")[0] if self.demo_path else "faceit"
            )
            slug = self.match_id
        else:
            slug = self.hltv_url.rstrip("/").split("/")[-1]
            self.match_id = match_id_from_url(self.hltv_url)
        dem_stem = self.demo_path.stem if self.demo_path else slug
        self.render_dir = pov_render_dir(dem_stem, self.player)
        self.run_id = run_id_from_name(f"{self.match_id}_{dem_stem}_{self.player}_{self.map_name}")
        self.state = load_state(self.run_id)
        self.state.setdefault("data", {})
        self.state["data"]["steam_id"] = self.steam_id

        raw_only = bool(getattr(args, "raw_only", False))
        self.skip_overlay = resolve_skip_overlay(raw_only=raw_only, state=self.state)
        yt_name = youtube_dir_name(self.run_id, skip_overlay=self.skip_overlay)
        self.youtube_dir = PROJECT_ROOT / "youtube" / yt_name

        if self.state["data"].get("demo_path"):
            self.demo_path = Path(self.state["data"]["demo_path"])
        self.state["data"]["render_dir"] = str(self.render_dir)
        self.state["data"]["youtube_dir"] = str(self.youtube_dir)
        self.state["data"]["ratings_path"] = str(self.ratings_json)
        self.state["data"]["skip_overlay"] = self.skip_overlay
        if self.avatar_path:
            self.state["data"]["avatar_path"] = str(self.avatar_path)

    def _account_record(self) -> dict:
        """Recognised-Pro account for this backlog card, if any.

        Matches stable steam_id first, then nickname / faceit_nickname
        (case-insensitive) — FACEIT cards carry the FACEIT nick (donk666)
        while the account + prosettings live under the HLTV nick (donk).
        """
        try:
            from cs2archive._backlog_common import find_account
            return find_account(
                player=self.meta.get("player", ""),
                steam_id=self.meta.get("steam_id", ""),
            )
        except Exception:
            return {}

    def _ensure_video_settings(self) -> None:
        """Fill capture dims + viewmodel from the Recognised-Pro account, else prosettings."""
        need_capture = not (
            int(self.meta.get("capture_width") or 0) >= 800
            and int(self.meta.get("capture_height") or 0) >= 600
        )
        need_vm = self.meta.get("viewmodel_fov") is None
        if not need_capture and not need_vm:
            return
        # 1) Account record first: stored capture fields are authoritative and
        #    cover FACEIT-nick cards (donk666) that never match prosettings
        #    (listed as donk) — without this the render silently falls back
        #    to 1920x1080 16:9 Native.
        acct = self._account_record()
        if acct:
            if need_capture and int(acct.get("capture_width") or 0) >= 800 \
                    and int(acct.get("capture_height") or 0) >= 600:
                for k in (
                    "resolution", "aspect_ratio", "scaling_mode",
                    "capture_width", "capture_height", "video_settings_source",
                ):
                    if acct.get(k) not in (None, ""):
                        self.meta[k] = acct[k]
                need_capture = False
                print(f"  [video] {self.meta['capture_width']}x{self.meta['capture_height']} "
                      f"{self.meta.get('aspect_ratio', '')} {self.meta.get('scaling_mode', '')} "
                      f"(source=player_accounts:{acct.get('nickname', '?')})")
            if need_vm:
                for k in (
                    "viewmodel_fov", "viewmodel_offset_x", "viewmodel_offset_y",
                    "viewmodel_offset_z", "viewmodel_presetpos",
                ):
                    if self.meta.get(k) is None and acct.get(k) is not None:
                        self.meta[k] = acct[k]
                if self.meta.get("viewmodel_fov") is not None:
                    need_vm = False
        if not need_capture and not need_vm:
            return
        try:
            from scrapers.prosettings import VideoSettingsUnresolved, backlog_video_fields
            lookup = str(acct.get("nickname") or "") if acct else ""
            fields = backlog_video_fields(lookup or self.meta.get("player", ""))
            if need_capture:
                for k in (
                    "resolution", "aspect_ratio", "scaling_mode",
                    "capture_width", "capture_height", "video_settings_source",
                ):
                    if k in fields:
                        self.meta[k] = fields[k]
                print(f"  [video] {fields['capture_width']}x{fields['capture_height']} "
                      f"{fields.get('aspect_ratio', '')} {fields.get('scaling_mode', '')} "
                      f"(source={fields.get('video_settings_source', '?')})")
            if need_vm:
                for k in (
                    "viewmodel_fov", "viewmodel_offset_x", "viewmodel_offset_y",
                    "viewmodel_offset_z", "viewmodel_presetpos",
                ):
                    if fields.get(k) is not None:
                        self.meta[k] = fields[k]
                if self.meta.get("viewmodel_fov") is not None:
                    print(f"  [viewmodel] fov={self.meta.get('viewmodel_fov')} "
                          f"xyz=({self.meta.get('viewmodel_offset_x')},"
                          f"{self.meta.get('viewmodel_offset_y')},"
                          f"{self.meta.get('viewmodel_offset_z')})")
        except VideoSettingsUnresolved as e:
            # Was `print [WARN]` + continue, which shipped the card's stale/default
            # values — the same silent-wrong-aspect class as render_pov.
            print(f"[PIPELINE_ERROR] {{\"error\": true, \"step\": 0, "
                  f"\"step_name\": \"preflight\", \"code\": "
                  f"\"VIDEO_SETTINGS_UNRESOLVED\", "
                  f"\"message\": \"{str(e).replace(chr(34), chr(39))}\"}}")
            raise SystemExit(1)
        except Exception as e:
            print(f"[PIPELINE_ERROR] {{\"error\": true, \"step\": 0, "
                  f"\"step_name\": \"preflight\", \"code\": "
                  f"\"VIDEO_SETTINGS_LOOKUP_FAILED\", "
                  f"\"message\": \"{str(e).replace(chr(34), chr(39))}\"}}")
            raise SystemExit(1)

    def _ensure_demo(self) -> None:
        if self.demo_path and self.demo_path.exists():
            return
        if not self.demo_path:
            return

        from scrapers.hltv_acquire import acquire_match
        from cs2archive.models import DownloadStatus

        hf_root = self.meta.get("hf_root", "").strip()
        hf_repo = self.meta.get("hf_repo", "cs2povarchive/cs2-demos")

        if hf_root:
            match_slug = self.demo_path.parent.name
            dem_filename = self.demo_path.name
            hf_folder = f"{self.match_id}-{match_slug}" if self.match_id else match_slug
            hf_remote = f"{hf_root}/{hf_folder}/{dem_filename}"
            self.demo_path.parent.mkdir(parents=True, exist_ok=True)
            print(f"  [HF] Demo not found locally. Downloading from {hf_repo}...")
            print(f"       hf://{hf_repo}/{hf_remote}")
            try:
                if hf_hub_download is None:
                    raise RuntimeError(
                        "huggingface_hub is not installed; HF demo download unavailable")
                cached = hf_hub_download(
                    repo_id=hf_repo,
                    filename=hf_remote,
                    repo_type="dataset",
                )
                shutil.copy2(cached, self.demo_path)
                if self.demo_path.exists():
                    mb = self.demo_path.stat().st_size / 1024 / 1024
                    rel = self.demo_path.relative_to(PROJECT_ROOT) if self.demo_path.is_absolute() else self.demo_path
                    print(f"  [OK] Demo downloaded ({mb:.0f} MB): {rel}")
                    return
            except Exception as e:
                print(f"  [WARN] HF download failed: {e}")

        if not self.hltv_url:
            fail(0, "DEMO_NOT_FOUND",
                 f"Demo not found ({self.demo_path}) and no hltv_url or hf_root to download from")

        print(f"  [DL] Falling back to CloakBrowser: {self.hltv_url}")
        try:
            result = acquire_match(self.hltv_url)
            if result.status != DownloadStatus.COMPLETED:
                fail(0, "DEMO_DOWNLOAD_CLOAK_FAILED",
                     f"CloakBrowser download failed: {result.error or 'unknown'}")
        except Exception as e:
            fail(0, "DEMO_DOWNLOAD_CLOAK_ERROR",
                 f"CloakBrowser error: {e}")

        if not self.demo_path.exists():
            fail(0, "DEMO_NOT_FOUND",
                 f"Download complete but demo still not found: {self.demo_path}")
        mb = self.demo_path.stat().st_size / 1024 / 1024
        rel = self.demo_path.relative_to(PROJECT_ROOT) if self.demo_path.is_absolute() else self.demo_path
        print(f"  [OK] Demo downloaded ({mb:.0f} MB): {rel}")

    def _auto_skip_completed(self) -> None:
        """Bump start_step past steps whose output artifacts already exist on disk.

        Lets `pipeline.py` re-runs skip re-rendering when combined.mp4 etc.
        are already there. Honors --step (CLI override always wins).
        Only applies to steps 1-3 (render-side artifacts); steps 4+ have their
        own resume logic.
        """
        # If user explicitly passed --step, don't auto-bump
        cli_step = getattr(self, "_cli_step", None)
        if cli_step is not None:
            return
        # Already saved state takes precedence
        if self.state.get("step", 0) > self.start_step:
            self.start_step = max(self.start_step, self.state["step"])
        # Step 1: analyze — csdm "already in database" is fast, skip only if
        # rounds count in state matches what's on disk. Cheap re-run otherwise.
        # Step 2: render — combined.mp4 in render_dir means all batches done
        render_dir = self.render_dir
        combined = render_dir / "combined.mp4"
        if combined.is_file() and combined.stat().st_size > 100 * 1024 * 1024:
            # combined.mp4 only exists after step 3 (concat) has run, so step 2
            # (render) is complete. The overlay path keeps the master at the
            # capture resolution (it stretches at delivery), so the file on disk
            # IS the finished concat — but a raw-only run resizes here, and an
            # aborted resize would leave it at the capture resolution, so step 3
            # must re-run in that case.
            from cs2archive.pov.concat_rounds import _get_resolution

            w, h = _get_resolution(combined)
            if self.skip_overlay:
                from cs2archive.capture_res import delivery_size

                wanted = delivery_size()
            else:
                wanted = (w, h)
            if (w, h) == wanted:
                print(f"  [skip] render + concat complete: {combined.name} "
                      f"({combined.stat().st_size // 1024 // 1024} MB, {w}x{h})")
                if self.start_step <= 3:
                    self.start_step = 4
                    self.state["step"] = 4
                    save_state(self.run_id, self.state)
            else:
                # Explicit resize incomplete — force step 3 to re-run, even if
                # stale state claimed a later step. Step 2 stays skipped
                # (combined exists => render done).
                print(f"  [resume] combined.mp4 is {w}x{h}, not the requested "
                      f"{wanted[0]}x{wanted[1]} -- step 3 (concat) will re-run")
                if self.start_step != 3:
                    self.start_step = 3
            return
        # Step 2 partial: any batch-*.mp4 ≥1MB exists → skip analyze (cheap
        # re-analyze is fine) but DO NOT skip render (filesystem-based resume
        # inside render_pov.py will pick up existing batches).
        # Step 3: no combined.mp4 yet → keep at user's start_step

    def _voice_enabled(self) -> bool:
        """Enable comms and the Swift HUD for qualifying FACEITs or explicit flags."""
        if getattr(self.args, "enable_voice_comms", False):
            return True
        if not self.is_faceit:
            return False
        # FACEIT defaults ON only when the demo actually carries enough
        # POV-team voice (>= VOICE_AUTO_MIN_TEAM_SECONDS). Many FACEIT demos
        # record zero team voice packets — mixing those would refuse with
        # VOICE_COMMS_FAILED rather than emit a silent 'comms' result.
        return _faceit_voice_enabled(self.demo_path, self.steam_id)

    def _voice_indicator_style(self) -> str:
        return getattr(self.args, "voice_indicators", "swift")

    def _cached_rename_map(self) -> dict:
        """FACEIT pro rename map, parsed once per process.

        Step 2 (render) and step 5 (intro) both need it; sharing one parse
        saves a full demoparser2 player-info pass and guarantees the intro's
        HUD names match the POV's. Safe to memoize: resume spawns a new
        process, and demo_path is fixed for the run.
        """
        if self._rename_map is None:
            self._rename_map = _faceit_rename_map(self.demo_path)
        return self._rename_map

    def _check_voice_capture(self, step: int) -> None:
        if self._voice_enabled() and self._voice_indicator_style() == "swift":
            from cs2archive.overlay.swift_demoui import require_swift_capture
            try:
                require_swift_capture(
                    self.render_dir, self.steam_id,
                )
            except (ValueError, RuntimeError) as exc:
                fail(step, "VOICE_INDICATOR_CAPTURE_REQUIRED", str(exc))

    def _setup_logging(self) -> Path:
        """Redirect all output (Python prints + subprocess stdout/stderr) to
        ``logs/{self.run_id}.log`` so harness stdout truncation can't kill a
        long pipeline. Returns the log path. Call after printing the path to
        original stdout."""
        log_path = PROJECT_ROOT / "logs" / f"{self.run_id}.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        # Fresh start marker
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(f"\n{'='*60}\n")
            f.write(f"Pipeline {self.run_id} starting at {ts}\n")
            f.write(f"{'='*60}\n")
        # Redirect at OS level so subprocess output also goes to the log.
        try:
            log_fd = os.open(str(log_path), os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o644)
            os.dup2(log_fd, sys.stdout.fileno())
            os.dup2(log_fd, sys.stderr.fileno())
            os.close(log_fd)
            # Re-wrap Python stdout/stderr on the redirected FDs
            sys.stdout = open(1, "w", encoding="utf-8", closefd=False)
            sys.stderr = open(2, "w", encoding="utf-8", closefd=False)
        except Exception as exc:
            # Non-fatal: if redirection fails, continue with original stdout
            print(f"  [warn] failed to set up log redirection to {log_path}: {exc}")
        return log_path

    def should_purge_after_run(self) -> bool:
        """True only when renders may be deleted at end of run.

        Requires reaching at least step 6 (thumbnail — the youtube video
        exists) AND an explicit --cleanup. Partial --until N runs and
        default runs keep renders (repair path; upload_pending.py purges
        after every variant is uploaded).
        """
        return self.end_step >= 6 and not getattr(self.args, "no_cleanup", True)

    def run(self) -> None:
        _harden_stdio()
        self._start_resource_monitor()
        self._start_screen_off()
        log_path = PROJECT_ROOT / "logs" / f"{self.run_id}.log"
        print(f"Pipeline log -> {log_path.resolve()}")
        self._setup_logging()
        lock_fd = acquire_global_lock()
        try:
            self._run_steps()
        finally:
            self._stop_screen_off()
            self._stop_resource_monitor()
            release_global_lock(lock_fd)

    # ── Resource recording ────────────────────────────────────────────
    # A render is GPU-bound on a shared box; without a record, "why was this
    # slow / was it throttled?" is unanswerable after the fact. Enabled by
    # default, opt out with --no-resource-log, sample interval via
    # --resource-interval.
    # ── Screen-off automation ─────────────────────────────────────────
    # "Render with the panel dark" must not need a hand on the monitor button.
    # Uses Windows DPMS (never DDC standby: that wedges this panel's DDC until a
    # physical power cycle) and re-asserts on a timer because every CS2 launch
    # sets a new display mode and the panel wakes for it.
    def _start_screen_off(self) -> None:
        if str(getattr(self.args, "screen", "keep")).lower() != "off":
            return
        try:
            from cs2archive.keep_awake import DisplayDarkener
        except Exception:
            return
        dark = DisplayDarkener(interval=float(getattr(self.args, "screen_interval", 15.0)))
        dark.start()
        self._screen_off = dark

    def _stop_screen_off(self) -> None:
        dark = getattr(self, "_screen_off", None)
        if dark is None:
            return
        try:
            dark.stop()
            print("  [screen] display restored", flush=True)
        except Exception:
            pass
        self._screen_off = None

    def _start_resource_monitor(self) -> None:
        if getattr(self.args, "resource_log", True) is False:
            return
        try:
            from cs2archive.resource_monitor import ResourceMonitor
        except Exception:
            return
        out = Path(self.state.get("data", {}).get("render_dir")
                   or getattr(self, "render_dir", "")) / "resource_log.jsonl"
        try:
            out.parent.mkdir(parents=True, exist_ok=True)
            monitor = ResourceMonitor(
                out, interval=float(getattr(self.args, "resource_interval", 5.0)),
                disk_path=PROJECT_ROOT,
                process_interval=float(getattr(self.args, "resource_process_interval", 60.0)),
                capture_dir=Path(settings.cs2_cfg_dir).parent)
            monitor.start()
            self._resource_monitor = monitor
            print(f"  [resources] recording GPU/CPU/disk -> {out}")
        except Exception as e:  # noqa: BLE001
            print(f"  [warn] resource monitor disabled ({e})")

    def _stop_resource_monitor(self) -> None:
        monitor = getattr(self, "_resource_monitor", None)
        if monitor is None:
            return
        try:
            monitor.stop()
            monitor.report()
        except Exception as e:  # noqa: BLE001
            print(f"  [warn] resource report failed ({e})")
        self._resource_monitor = None

    def _run_steps(self) -> None:
        if self.end_step < self.start_step:
            fail(0, "INVALID_STEP_RANGE", f"--until {self.end_step} is before --step {self.start_step}")
        self._ensure_demo()
        self._auto_skip_completed()
        for step_num in range(self.start_step, self.end_step + 1):
            step_name = STEPS[step_num]
            print(f"\n{'='*60}")
            print(f"  Step {step_num}/{max(STEPS.keys())}: {step_name}")
            print(f"{'='*60}")
            monitor = getattr(self, "_resource_monitor", None)
            if monitor is not None:
                monitor.set_phase(step_name)
            try:
                getattr(self, f"step_{step_name}")()
                self.state["step"] = step_num + 1
                save_state(self.run_id, self.state)
            except Exception as e:
                # Include traceback so the failing file/line is visible in the
                # log — str(e) alone often hides WHERE the step blew up.
                tb = traceback.format_exc()
                print(tb)
                fail(step_num, f"STEP_{step_name.upper()}_EXCEPTION",
                     f"{e} | {tb.strip().splitlines()[-1] if tb else ''}")

        if self.should_purge_after_run():
            print(f"\n  [OK] Pipeline complete -> {self.youtube_dir}/")
            # Render cleanup moved to post-upload (upload_pending.py purges
            # renders/pov-* once every variant is uploaded). The render folder
            # is the only repair path (re-overlay, re-scale), so the pipeline
            # keeps it by default; pass --cleanup for the old purge-at-end
            # behavior (or run step 7).
            print("\n  [cleanup] purging render intermediates...")
            try:
                self._purge_render_intermediates(full=True)
            except Exception as e:
                print(f"  [WARN] post-run cleanup failed (non-fatal): {e}")
        elif self.end_step >= 6:
            print(f"\n  [OK] Pipeline complete -> {self.youtube_dir}/")
            print(f"\n  [keep-renders] {self.render_dir.name}/ kept — "
                  f"purged after upload by upload_pending.py")
        else:
            print(f"\n  [OK] Steps {self.start_step}-{self.end_step} done; "
                  f"youtube video not ready yet — keeping render intermediates.")
        if self.end_step >= 6 and self.auto_upload:
            self._start_upload()

    def _start_upload(self) -> None:
        """Hand the finished video to upload_pending.py in its own console.

        A hand-run pipeline uploads like the listener's does; ``--no-upload``
        opts out (the listener passes it, because the listener owns the spawn so
        it can charge its daily-slot ledger and record the spawn).
        """
        from cs2archive.upload.spawn_upload import start_upload

        meta_path = Path(self.youtube_dir) / "upload_meta.json"
        if start_upload(meta_path):
            print("  [upload] spawned in a new console (upload_pending.py)")
        else:
            print(f"  [upload] nothing pending for {meta_path.name} "
                  f"(already uploaded/skipped)")

    def _run_py(self, args: list[str], **kwargs):
        # Unbuffered child output: if a render worker is ever hard-killed,
        # its log lines still land on disk instead of dying in the buffer.
        env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"}
        kwargs.setdefault("env", env)
        if kwargs.get("text") and "encoding" not in kwargs:
            kwargs["encoding"] = "utf-8"
        return subprocess.run([PY] + args, **kwargs)


    # ── Step 1: Analyze ──────────────────────────────────────────────────

    def step_analyze(self) -> None:
        if not self.demo_path or not self.demo_path.exists():
            fail(1, "ANALYZE_DEMO_MISSING", f"demo not found: {self.demo_path}")

        cmd = [CSDM, "analyze", str(self.demo_path)]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        combined = (r.stdout or "") + (r.stderr or "")

        if "unknown demo source" in combined.lower():
            cmd += ["--source", "challengermode"]
            print("  [PGL] Retrying with --source challengermode...")
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
            combined = (r.stdout or "") + (r.stderr or "")

        if "already in database" in combined:
            print("  [OK] Already analyzed")
        elif r.returncode == 0 and not combined.strip():
            # csdm analyze prints nothing and exits 0 for demo formats its parser
            # cannot read (BLAST Rivals 2026 demos, 2026-11-14). Reporting "done"
            # here just moves the failure one step later with a misleading code.
            fail(1, "ANALYZE_DEMO_UNPARSEABLE",
                 "csdm analyze printed nothing and exited 0 - the demo format is "
                 "not supported by the installed csdm build")
        elif r.returncode == 0:
            print("  [OK] Analysis done")
        else:
            fail(1, "ANALYZE_FAILED", f"csdm analyze returned {r.returncode}: {combined[:300]}")

        with tempfile.TemporaryDirectory() as tmp:
            json_cmd = [CSDM, "json", str(self.demo_path), "--output-folder", tmp]
            r2 = subprocess.run(json_cmd, capture_output=True, text=True, timeout=300)
            # csdm 3.20.1 FAILS with "unknown demo source" (PBDEMS2 / PGL / BLAST
            # demos) while still exiting 0 and writing nothing, so the exit code
            # alone cannot gate the fallback — an empty export with that stderr is
            # also a source failure. Without this, every new PBDEMS2 card died at
            # step 1 with ANALYZE_NO_JSON (2026-11-14).
            out_low = ((r2.stdout or "") + (r2.stderr or "")).lower()
            if "unknown demo source" in out_low and (r2.returncode != 0
                                                     or not list(Path(tmp).glob("*.json"))):
                print("  [PGL] csdm json: retrying with --source challengermode...")
                json_cmd += ["--source", "challengermode"]
                r2 = subprocess.run(json_cmd, capture_output=True, text=True, timeout=300)
            if r2.returncode != 0:
                fail(1, "ANALYZE_JSON_FAILED",
                     f"csdm json export failed: {(r2.stderr or r2.stdout or '')[:300]}")
            jf = list(Path(tmp).glob("*.json"))
            if not jf and "no demos to export" in out_low:
                # The demo never entered csdm's database: its parser choked on the
                # format, so `analyze` had nothing to record. Not a pipeline bug and
                # not fixable locally - upstream csdm needs to support the demo.
                fail(1, "ANALYZE_DEMO_UNPARSEABLE",
                     "csdm cannot parse this demo format (analyze stored nothing): "
                     + ((r2.stderr or r2.stdout or "").strip()[:300] or "(no output)"))
            if not jf:
                fail(1, "ANALYZE_NO_JSON",
                     "csdm json produced no output files: "
                     + ((r2.stderr or r2.stdout or "").strip()[:300] or "(no output)"))
            data = json.loads(jf[0].read_text(encoding="utf-8"))
            rounds = data.get("rounds", [])
            kills = data.get("kills", [])
            print(f"  [OK] Rounds: {len(rounds)}, Kills: {len(kills)}")
            if len(rounds) == 0:
                fail(1, "ANALYZE_NO_ROUNDS", "csdm analysis has zero rounds")
            self.state["data"]["round_count"] = len(rounds)
            tickrate = data.get("tickrate", 0)
            if tickrate:
                self.state["data"]["tickrate"] = tickrate
            # Persist the full csdm analysis json next to the render dir so
            # later steps (concat validation) can cross-check round count and
            # total tick span against the finished video without re-exporting.
            self.render_dir.mkdir(parents=True, exist_ok=True)
            analysis_path = self.render_dir / "csdm_analysis.json"
            analysis_path.write_text(json.dumps(data), encoding="utf-8")
            self.state["data"]["analysis_json"] = str(analysis_path)
            # Warn-only risk scan (dead-air spans, post-death director cuts,
            # voided tech attempts) — surfaces problems BEFORE the render
            # burns hours. Never fails the step.
            pov_names = {(self.meta.get("player") or "").strip()}
            for pl in data.get("players", []):
                if str(pl.get("steamId")) == str(self.steam_id):
                    pov_names.add((pl.get("name") or "").strip())
            risks = flag_round_risks(data, pov_names)
            for w in risks:
                print(f"  [risk] {w}")
            if risks:
                print(f"  [risk] {len(risks)} round risk(s) flagged — review before render")
            self.state["data"]["round_risks"] = risks
            windows = plan_round_windows(data, steam_id=str(self.steam_id or ""))
            dump_round_windows(windows, self.render_dir / "round_windows.json")
            skipped = [w for w in windows if w.skip]
            trimmed = [w for w in windows if w.trimmed]
            for w in skipped:
                print(f"  [skip] round {w.number}: {w.reason}")
            for w in trimmed:
                print(f"  [trim] round {w.number}: {w.reason} "
                      f"(ticks {w.start_tick}-{w.end_tick})")
            if skipped or trimmed:
                print(f"  [ok] {len(skipped)} voided round(s) skipped, "
                      f"{len(trimmed)} round(s) trimmed for HLAE")
            write_voided = {w.number for w in skipped}
            write_voided_rounds(self.render_dir, write_voided)
            self.state["data"]["voided_rounds"] = sorted(write_voided)

    # ── Step 2: Render ───────────────────────────────────────────────────

    def step_render(self) -> None:
        if not self.demo_path or not self.demo_path.exists():
            fail(2, "RENDER_DEMO_MISSING", f"demo not found: {self.demo_path}")

        if os.name == "nt":
            from cs2archive.pov.render_version_check import (
                RenderVersionError,
                assert_render_versions,
                ensure_hlae_for_cs2,
            )

            # Adapt HLAE to the running CS2 BEFORE gating. render_pov does this too,
            # but the gate below runs first and used to fail on a settings.json left
            # over from a previous CS2 build — the auto-adapt sat one layer deeper
            # and never executed (three wasted daemon cycles, 2026-11-05).
            if ensure_hlae_for_cs2() is None:
                fail(2, "RENDER_NO_HLAE_INSTALLED",
                     "no HLAE under ~/.csdm/hlae-versions — install one from "
                     "https://github.com/advancedfx/advancedfx/releases")

            try:
                vers = assert_render_versions(self.demo_path)
                print(
                    f"  [OK] versions demo={vers.get('demo')} cs2={vers.get('cs2')} "
                    f"hlae={vers.get('hlae')} csdm={vers.get('csdm')}"
                )
                if vers.get("hlae_path"):
                    print(f"  [OK] HLAE path: {vers['hlae_path']}")
            except RenderVersionError as e:
                fail(2, e.code, e.message)

            nvcheck = subprocess.run(
                [
                    settings.ffmpeg_exe,
                    "-y", "-f", "lavfi", "-i", "color=c=red:s=2560x1440:d=1",
                    "-c:v", "h264_nvenc", "-rc", "vbr_hq", "-b:v", "0", "-cq", "15",
                    "-preset", "p7", "-f", "null", "-",
                ],
                capture_output=True, text=True, timeout=30,
            )
            if nvcheck.returncode != 0:
                fail(2, "RENDER_NO_NVENC",
                     "h264_nvenc not available in ffmpeg. Install NVIDIA GPU drivers + NVENC-enabled ffmpeg.")

            steam_check = subprocess.run(["tasklist", "/FI", "IMAGENAME eq steam.exe"],
                                         capture_output=True, text=True, timeout=10)
            if "steam.exe" not in steam_check.stdout:
                fail(2, "RENDER_STEAM_NOT_RUNNING", "Steam must be running before rendering")
        else:
            # Linux uses CSDM's native CS2 startmovie + libx264 path. HLAE, PE
            # version reads, NVENC and tasklist are Windows-only gates.
            print("  [OK] render gates: Linux CS + libx264 "
                  "(HLAE/NVENC/PE/tasklist checks skipped)")

        _minimize_cs2()

        skip_failed = getattr(self.args, "skip_failed_rounds", False)
        export_w = int(getattr(self.args, "width", None) or 0)
        export_h = int(getattr(self.args, "height", None) or 0)
        render_args = [
            "cs2archive/pov/render_pov.py", str(self.demo_path), self.steam_id,
            "--output", str(self.render_dir),
            "--batches", str(getattr(self.args, "batches", 1)),
            "--hook-timeout", str(getattr(self.args, "hook_timeout", 150.0)),
            "--hook-retries", str(getattr(self.args, "hook_retries", 2)),
        ]
        if self._voice_enabled() and self._voice_indicator_style() == "swift":
            render_args += ["--voice-indicators", self._voice_indicator_style()]
        if skip_failed:
            render_args += ["--skip-failed-rounds"]
        # Capture resolution is the pro's own prosettings resolution
        # (capture_res.capture_size_for_player), scaled down only to fit this
        # machine; it is ALSO the delivered size — nothing rescales the master.
        # CLI --width/--height still overrides.
        from cs2archive.capture_res import (
            capture_size_for_aspect,
            capture_size_for_player,
        )

        acct = self._account_record()
        _size = capture_size_for_player(acct or {})
        if _size:
            cap_w, cap_h = _size
        else:
            aspect = (self.meta.get("aspect_ratio")
                      or self.meta.get("resolution")
                      or str((acct or {}).get("aspect_ratio")
                             or (acct or {}).get("resolution") or ""))
            cap_w, cap_h = capture_size_for_aspect(aspect)
        if export_w >= 800 and export_h >= 600:
            hlae_w, hlae_h = export_w, export_h
        else:
            hlae_w, hlae_h = cap_w, cap_h
        render_args += ["--width", str(hlae_w), "--height", str(hlae_h)]
        if export_w >= 800 and export_h >= 600:
            print(f"  [capture] {hlae_w}x{hlae_h} (CLI --width/--height)")
        else:
            from cs2archive.capture_res import delivery_size

            _dw, _dh = delivery_size()
            print(f"  [capture] {hlae_w}x{hlae_h} "
                  f"{self.meta.get('aspect_ratio', '')} "
                  f"(the pro's own resolution; delivered stretched to {_dw}x{_dh})")
        player = (self.meta.get("player") or "").strip()
        if player:
            render_args += ["--player", player]

        # Default for FACEIT: rename recognized pros in the rendered HUD to their
        # canonical pro name (players often change their FACEIT name to avoid
        # recognition, so we display the official pro name instead). Uses the same
        # canonical nickname logic as the title/thumbnail.
        if (self.is_faceit and self.demo_path and self.demo_path.exists()
                and not self.meta.get("skip_rename")):
            rename_map = self._cached_rename_map()
            if rename_map:
                render_args += ["--rename", json.dumps(rename_map)]
        for flag, key in (
            ("--viewmodel-fov", "viewmodel_fov"),
            ("--viewmodel-offset-x", "viewmodel_offset_x"),
            ("--viewmodel-offset-y", "viewmodel_offset_y"),
            ("--viewmodel-offset-z", "viewmodel_offset_z"),
            ("--viewmodel-presetpos", "viewmodel_presetpos"),
        ):
            val = self.meta.get(key)
            if val is not None and val != "":
                render_args += [flag, str(val)]
        hf_root = self.meta.get("hf_root", "").strip()
        if hf_root:
            render_args += ["--hf-root", hf_root]
            if self.match_id:
                render_args += ["--match-id", str(self.match_id)]
        r = self._run_py(render_args, timeout=43200)
        if r.returncode != 0:
            fail(2, "RENDER_FAILED", f"render_pov.py exited {r.returncode}")

        round_re = re.compile(r"^round-(\d+)-tick-\d+-to-\d+\.mp4$")
        round_files = sorted(
            [f for f in self.render_dir.glob("round-*-tick-*-to-*.mp4") if round_re.match(f.name)],
            key=lambda f: int(round_re.match(f.name).group(1)),
        )
        batch_files = sorted(
            [f for f in self.render_dir.glob("batch-*.mp4") if re.match(r"batch-\d+-\d+\.mp4$", f.name)],
            key=lambda f: int(re.match(r"batch-(\d+)-\d+\.mp4$", f.name).group(1)),
        )

        round_count = self.state["data"].get("round_count", 0)

        if round_files:
            nums = [int(round_re.match(f.name).group(1)) for f in round_files]
            voided = load_voided_rounds(self.render_dir)
            # Split demos (p1/p2): step-1 analysis only covers the analyzed
            # part, so round_count can be smaller than reality (12 vs 21
            # here). Gate on the max of both so a missing later part can
            # never pass as complete.
            expected_total = max(round_count or 0, max(nums))
            missing = [n for n in range(1, expected_total + 1)
                       if n not in set(nums) and n not in voided]
            total_mb = sum(f.stat().st_size for f in round_files) / 1024 / 1024
            if missing:
                if skip_failed:
                    print(f"  [OK] {len(round_files)} of {round_count} round clip(s) "
                          f"({total_mb:.0f} MB) — {len(missing)} failed/skipped rounds: "
                          f"{missing[:20]}")
                else:
                    fail(2, "RENDER_INCOMPLETE",
                         f"missing round clips: {missing[:20]}{'...' if len(missing) > 20 else ''}")
            else:
                print(f"  [OK] {len(round_files)} round clip(s) ({total_mb:.0f} MB)")
        elif batch_files:
            # Legacy batch-*.mp4 layout
            if round_count > 0:
                last_batch = batch_files[-1]
                last_end = int(re.match(r"batch-\d+-(\d+)\.mp4$", last_batch.name).group(1))
                if last_end < round_count:
                    fail(2, "RENDER_INCOMPLETE",
                         f"last batch ends at round {last_end}, expected {round_count}")
            total_rounds = sum(
                int(re.match(r"batch-\d+-(\d+)\.mp4$", f.name).group(1))
                - int(re.match(r"batch-(\d+)-\d+\.mp4$", f.name).group(1))
                + 1
                for f in batch_files
            )
            total_mb = sum(f.stat().st_size for f in batch_files) / 1024 / 1024
            print(f"  [OK] {len(batch_files)} batch(es), {total_rounds} round(s) ({total_mb:.0f} MB)")
        else:
            fail(2, "RENDER_NO_CLIPS",
                 f"no round-*.mp4 or batch-*.mp4 files in {self.render_dir}")

    # ── Step 3: Concat ───────────────────────────────────────────────────

    def _copy_video_to_youtube(
        self, youtube_dir: Path, source: Path,
        label: str,
    ) -> None:
        """Copy ``source`` to ``youtube_dir/video.mp4`` unless a non-trivial
        video is already there. Preserves prior runs so re-invoking step 3
        (or resuming past it) doesn't clobber a working video.mp4 — e.g. one
        produced by an external overlay pass in a different render dir.
        ``label`` is just for log clarity ("raw" / "overlay")."""
        target = youtube_dir / "video.mp4"
        if target.exists() and target.stat().st_size > 1_000_000:
            print(f"  [skip] {label} video.mp4 already present "
                  f"({target.stat().st_size / 1e9:.1f} GB) >= 1MB; "
                  f"preserving (delete to force re-copy from {source.name})")
            return
        shutil.copy2(str(source), str(target))
        print(f"  [OK] Copied {label} video.mp4 "
              f"({target.stat().st_size / 1e9:.1f} GB)")

    def _find_round_offsets(self) -> Path | None:
        """Locate the round_offsets sidecar in the render dir. Returns None
        if not found. overlay_pov.py needs this for per-round tick mapping."""
        for candidate in (
            self.render_dir / f"{self.render_dir.name}.round_offsets.json",
            self.render_dir / "combined.round_offsets.json",
        ):
            if candidate.is_file():
                return candidate
        return None

    def _copy_round_offsets(self, youtube_dir: Path) -> None:
        if (youtube_dir / "video.round_offsets.json").exists():
            return
        src = self._find_round_offsets()
        if src is not None:
            shutil.copy2(str(src), str(youtube_dir / "video.round_offsets.json"))
            print(f"  [OK] Copied video.round_offsets.json to {youtube_dir.name}")

    def _load_analysis(self) -> dict | None:
        """Return the persisted csdm analysis json (rounds + tickrate).

        Re-exports from the demo via csdm json if the sidecar is missing
        (e.g. step 1 was skipped on resume and the file was cleaned).
        Returns None if the demo/analysis is unavailable."""
        saved = self.state["data"].get("analysis_json")
        if saved and Path(saved).is_file():
            try:
                return json.loads(Path(saved).read_text(encoding="utf-8"))
            except Exception:
                pass
        if not self.demo_path or not self.demo_path.exists():
            return None
        with tempfile.TemporaryDirectory() as tmp:
            r = subprocess.run(
                [CSDM, "json", str(self.demo_path), "--output-folder", tmp],
                capture_output=True, text=True, timeout=300,
            )
            if r.returncode != 0:
                return None
            jf = list(Path(tmp).glob("*.json"))
            if not jf:
                return None
            return json.loads(jf[0].read_text(encoding="utf-8"))

    def _rendered_crosshair_label(self) -> str:
        """Verbatim crosshair label matching what render_pov actually used.

        render_pov records its winning source in render_dir/crosshair_used.json
        (prosettings-first, demo fallback). Returns "" when unknown so the
        caller falls back to the demo share code path.
        """
        try:
            used = json.loads((self.render_dir / "crosshair_used.json").read_text(encoding="utf-8"))
        except Exception:
            return ""
        if used.get("source") == "prosettings" and used.get("settings"):
            from scrapers.prosettings import crosshair_summary
            summary = crosshair_summary(used["settings"])
            if summary:
                return f"prosettings ({summary})"
        return ""

    def _pov_crosshair_code(self) -> str:
        """POV player's crosshair share code from the persisted csdm analysis.

        Reads only the step-1 sidecar (``render_dir/csdm_analysis.json``) —
        never re-runs csdm, so this stays cheap inside the title step. Returns
        "" when unavailable.
        """
        saved = (self.state.get("data") or {}).get("analysis_json")
        analysis_path = Path(saved) if saved else None
        if analysis_path is None or not analysis_path.is_file():
            cand = self.render_dir / "csdm_analysis.json"
            if cand.is_file():
                analysis_path = cand
        if analysis_path is None or not analysis_path.is_file():
            return ""
        try:
            data = json.loads(analysis_path.read_text(encoding="utf-8"))
        except Exception:
            return ""
        for pl in data.get("players", []):
            if str(pl.get("steamId") or "") == self.steam_id:
                return str(pl.get("crosshairShareCode") or "").strip()
        return ""

    def _faceit_kd(self) -> tuple[int, int] | None:
        """(kills, deaths) for the POV player, resolved from the backlog card
        or computed from the demo as a fallback.

        Caches the result into ``self.meta`` so both the title and thumbnail
        steps agree and we only parse the demo once per run.
        """
        if not self.is_faceit:
            return None
        kills = self.meta.get("kills")
        deaths = self.meta.get("deaths")
        if kills is not None and deaths is not None:
            return int(kills), int(deaths)
        kd = _faceit_kd_from_demo(self.demo_path, str(self.steam_id))
        if kd is not None:
            self.meta["kills"], self.meta["deaths"] = kd
        return kd

    @staticmethod
    def _probe_duration(path: Path) -> float:
        r = subprocess.run(
            [settings.ffprobe_exe, "-v", "quiet", "-print_format", "json",
             "-show_format", str(path)],
            capture_output=True, text=True, timeout=60,
        )
        if r.returncode != 0:
            return 0.0
        data = json.loads(r.stdout)
        return float(data.get("format", {}).get("duration", 0) or 0)

    def _validate_concat(self, combined: Path, skip_failed: bool = False) -> None:
        """Cross-check the finished concatenated video against the csdm
        analysis. Two independent checks:

        1. ROUND COUNT (hard fail): concat's round count must equal the
           number of rounds in the demo analysis. Catches a dropped or
           duplicated round clip.

        2. DURATION (only when ground-truth per-round tick data exists):
           when the concat sidecar recorded actual rendered tick spans
           (CSDM `sequence-*-tick-*.mp4` files were present at concat time),
           sum those ACTUAL rendered spans / tickrate and compare to the
           probed video duration. This catches a round silently dropped or
           truncated during concat.

        NOTE: we do NOT compare against the full-round tick spans from the
        demo analysis. A player-POV `--event rounds` render is routinely
        shorter than the regulation-max round ticks (player death / shorter
        clips), so that comparison would false-fail on every run."""
        analysis = self._load_analysis()
        if not analysis:
            print("  [warn] no csdm analysis available; skipping concat validation")
            return
        rounds = analysis.get("rounds", [])
        tickrate = analysis.get("tickrate", 0) or self.state["data"].get("tickrate", 0)
        if not rounds or not tickrate:
            print("  [warn] analysis missing rounds/tickrate; skipping concat validation")
            return

        expected_rounds = len(rounds) - len(load_voided_rounds(self.render_dir))

        # Combined round count (prefer the concat sidecar, else batch files).
        offsets = self._find_round_offsets()
        off = None
        if offsets and offsets.is_file():
            off = json.loads(offsets.read_text(encoding="utf-8"))
            actual_rounds = off.get("total_rounds", 0)
        else:
            batch_files = sorted(
                [f for f in self.render_dir.glob("batch-*.mp4")
                 if re.match(r"batch-\d+-\d+\.mp4$", f.name)],
                key=lambda f: int(re.match(r"batch-(\d+)-\d+\.mp4$", f.name).group(1)),
            )
            actual_rounds = sum(
                int(re.match(r"batch-\d+-(\d+)\.mp4$", f.name).group(1))
                - int(re.match(r"batch-(\d+)-\d+\.mp4$", f.name).group(1)) + 1
                for f in batch_files
            )
        # For split (p1/p2) demos the step-1 analysis only covers the part csdm
        # analyzed (e.g. p1), so actual concat rounds legitimately exceed the
        # analysis count. Only a *drop* (actual < expected) is an error; a
        # higher actual count is the normal split-demo case.
        # Zero evidence is NOT ok: with neither a sidecar nor batch files we
        # know nothing about the timeline, so step 4 will refuse (no tick->frame
        # mapping) and HARD FAIL forever. Fail here, once, with the reason.
        if not actual_rounds and expected_rounds:
            fail(3, "CONCAT_SIDECAR_MISSING",
                 f"neither a round-offset sidecar nor batch files in "
                 f"{self.render_dir} ({expected_rounds} rounds expected) — the "
                 f"overlay cannot map ticks to frames; re-run concat_rounds "
                 f"(it rebuilds the sidecar from combined.sequence_ticks.json)")
        if actual_rounds and actual_rounds < expected_rounds:
            if skip_failed:
                print(f"  [OK] {actual_rounds} of {expected_rounds} rounds "
                      f"concat'd ({expected_rounds - actual_rounds} skipped via --skip-failed-rounds)")
            else:
                fail(3, "CONCAT_ROUND_COUNT_MISMATCH",
                     f"concat has {actual_rounds} rounds but csdm analysis expects "
                     f"{expected_rounds} (rounds dropped during concat?)")
        else:
            print(f"  [OK] round count: {actual_rounds} rounds concat'd "
                  f"(analysis {expected_rounds})")

        # Sidecar self-consistency + match against the real combined.mp4
        # duration. Catches corrupt total_duration_seconds / round offsets
        # past EOF (e.g. probing cumulative combined after each batch append).
        if off is not None:
            from cs2archive.pov.concat_rounds import validate_round_offsets_sidecar
            actual_sec = self._probe_duration(combined)
            sidecar_errs = validate_round_offsets_sidecar(
                off, video_duration_seconds=actual_sec if actual_sec > 0 else None,
                allow_gaps=skip_failed,
            )
            if sidecar_errs:
                if skip_failed:
                    for e in sidecar_errs:
                        print(f"  [warn] sidecar: {e}")
                else:
                    fail(3, "CONCAT_SIDECAR_INVALID", "; ".join(sidecar_errs))
            if not sidecar_errs:
                print(f"  [OK] sidecar validated against combined.mp4 "
                      f"({actual_sec:.1f}s)")

        # Duration check — only against ACTUAL rendered tick spans. These are
        #         # Duration estimate from CSDM's own analysis JSON (per-round
        # startTick/endTick spans). This is the actual tick-to-vid-second
        # mapping: sum of (endTick - startTick + 1) / tickrate for each
        # rendered round. The player-POV render window is routinely shorter
        # than the full round span (lead-in/trail, death cutoff), so the
        # estimate is only approximate -- use a loose tolerance and WARN
        # (don't hard-fail). The round-count check above is the authoritative
        # "match up" guarantee.
        rendered = set()
        for b in (off or {}).get("batches", []):
            for rn in range(int(b.get("round_start", 1)), int(b.get("round_end", 1)) + 1):
                rendered.add(rn)
        if not rendered:
            rendered = set(range(1, expected_rounds + 1))
        expected_sec = self._expected_duration_from_analysis(tickrate, sorted(rendered))
        if expected_sec is None:
            print("  [warn] no per-round tick data and no analysis spans;"
                  "skipping duration validation")
            return
        dur_src = "CSDM analysis round spans"
        # Loose: player-POV clip is typically shorter than the full round
        # span, so only catch GROSS truncation (a whole batch missing).
        tol = 0.35 * expected_sec + 2.0 * expected_rounds
        if expected_sec <= 0:
            return
        actual_sec = self._probe_duration(combined)
        if actual_sec <= 0:
            print("  [warn] could not probe combined.mp4 duration; skipping duration check")
            return
        # A missing/truncated round CLIPS the video (shorter) -- that's the
        # failure to catch. Extra padding (csdm lead-in per round) is benign.
        diff = actual_sec - expected_sec
        if diff < -tol:
            print(f"  [WARN] combined.mp4 {actual_sec:.1f}s is SHORTER than expected "
                  f"{expected_sec:.1f}s ({dur_src}; diff {diff:.1f}s < -tol "
                  f"{-tol:.1f}s). Estimate is approximate (player-POV window is "
                  f"shorter than full round span); round-count check passed, so "
                  f"continuing -- but verify no round was truncated.")
        elif diff > tol:
            print(f"  [warn] combined.mp4 {actual_sec:.1f}s LONGER than expected "
                  f"{expected_sec:.1f}s (diff +{diff:.1f}s > tol {tol:.1f}s); "
                  f"likely csdm per-round lead-in -- accepted")
        else:
            print(f"  [OK] duration: {actual_sec:.1f}s vs expected "
                  f"{expected_sec:.1f}s ({dur_src}; diff {diff:+.1f}s, tol +/-{tol:.1f}s")

    def _expected_duration_from_analysis(self, tickrate: float, round_nums: list[int]) -> float | None:
        """Fallback expected duration from CSDM's own analysis JSON.

        Uses the per-round startTick/endTick spans CSDM recorded when it
        analyzed the demo. Reliable ground truth with NO demoparser2
        overcount (the old estimate paired round n's start with round n+1's
        end and overcounted ~2.5x). The actual player-POV render window is
        routinely shorter than the full round span, so callers should use a
        LOOSE tolerance and treat shortfalls as warnings, not hard failures.
        Returns None if no analysis/rounds are available."""
        analysis = self._load_analysis()
        if not analysis:
            return None
        rounds = analysis.get("rounds", [])
        if not rounds or not tickrate:
            return None
        by_num = {int(r.get("number", 0)): r for r in rounds}
        total = 0.0
        used = 0
        for n in round_nums:
            r = by_num.get(n)
            if not r:
                continue
            s = r.get("startTick")
            e = r.get("endTick")
            if s is None or e is None or e <= s:
                continue
            total += (e - s + 1) / tickrate
            used += 1
        return total if used else None

    def _copy_overlay_result_to_youtube(self, overlay: Path) -> None:
        """Copy .overlay.mp4 from renders work dir to overlay youtube dir.

        Resume-safe only when the target is already as new as ``overlay`` and
        large enough. An older leftover youtube video must not block a freshly
        rendered overlay (that previously dropped jump/PiP fixes).
        """
        if self.skip_overlay:
            print("  [skip] raw-only: no overlay youtube dir")
            return
        if not overlay.exists():
            fail(4, "OVERLAY_OUTPUT_MISSING",
                 f"overlay result not found: {overlay}")
        from cs2archive.overlay.overlay_encode import _require_overlay_audio
        try:
            _require_overlay_audio(overlay)
        except (RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            fail(4, "OVERLAY_AUDIO_MISSING", str(exc))
        target = self.youtube_dir / "video.mp4"
        if (
            target.exists()
            and target.stat().st_size > 1_000_000
            and overlay.exists()
            and target.stat().st_mtime >= overlay.stat().st_mtime
            and target.stat().st_size >= overlay.stat().st_size * 0.95
        ):
            print(f"  [skip] overlay video.mp4 already present "
                  f"({target.stat().st_size / 1e9:.1f} GB, up to date)")
            return
        self.youtube_dir.mkdir(parents=True, exist_ok=True)
        if target.exists():
            print(f"  [replace] outdated youtube overlay "
                  f"({target.stat().st_size / 1e9:.1f} GB) <- "
                  f"{overlay.name} ({overlay.stat().st_size / 1e9:.1f} GB)")
            target.unlink()
        # Hardlink instead of copy: the overlay result is a multi-GB file and
        # the render dir sits on the same volume, so a link avoids both the
        # copy and a transient duplicate of the whole file. Safe because every
        # later write to youtube/video.mp4 replaces the file (temp +
        # os.replace) rather than writing through it, and the one in-place
        # restore in _prepend_hook unlinks first. Falls back to a copy across
        # volumes / on filesystems without hardlinks.
        try:
            os.link(str(overlay), str(target))
            verb = "Linked"
        except OSError:
            shutil.copy2(str(overlay), str(target))
            verb = "Copied"
        print(f"  [OK] {verb} overlay video.mp4 "
              f"({target.stat().st_size / 1e9:.1f} GB)")
        # Keep a pristine, un-assembled copy of the body for the single-pass
        # final assembly. It is a second hardlink to the same inode, so it
        # costs no disk; every later write to video.mp4 replaces the directory
        # entry (temp + os.replace) and leaves this one untouched.
        body = self.youtube_dir / "video.body.mp4"
        if body.exists():
            body.unlink()
        try:
            os.link(str(target), str(body))
        except OSError:
            shutil.copy2(str(target), str(body))
        # Record WHICH tick/frame inputs produced this overlay, so a later sidecar
        # edit re-runs step 4 instead of silently reusing a stale composite.
        try:
            (self.youtube_dir / ".overlay_inputs.sha256").write_text(
                _overlay_inputs_hash(self.render_dir), encoding="utf-8")
        except OSError as e:
            print(f"  [warn] could not stamp overlay inputs ({e})")
        # Record the look this composite was rendered with, so a later run with
        # a different --overlay-style/--overlay-anim/--keyboard
        # re-renders instead of reusing a video that looks wrong.
        try:
            (self.youtube_dir / ".overlay_look.json").write_text(
                json.dumps(_overlay_look(self.args), sort_keys=True),
                encoding="utf-8")
        except OSError as e:
            print(f"  [warn] could not stamp overlay look ({e})")
        # The work dir's sidecar is the one the composite was actually made
        # from; the render-dir original must NOT win, or downstream tick
        # mapping (thumbnail kill frame) would drift.
        work_sidecar = overlay.parent / "video.round_offsets.json"
        body_sidecar = self.youtube_dir / "video.body.round_offsets.json"
        # A stale body sidecar would describe the PREVIOUS overlay's timeline,
        # so it is dropped before anything is written.
        body_sidecar.unlink(missing_ok=True)
        if work_sidecar.is_file():
            shutil.copy2(str(work_sidecar), str(body_sidecar))
            print(f"  [OK] Copied video.round_offsets.json from the overlay work dir")
        else:
            self._copy_round_offsets(self.youtube_dir)
            if (self.youtube_dir / "video.round_offsets.json").is_file():
                shutil.copy2(str(self.youtube_dir / "video.round_offsets.json"),
                             str(body_sidecar))
        # The body sidecar is the pristine (un-hooked) timeline the final
        # assembly rebuilds from. The delivered sidecar starts as a copy of it,
        # so a re-copied overlay can never inherit a previous run's hook/intro
        # offsets.
        if body_sidecar.is_file():
            shutil.copy2(str(body_sidecar),
                         str(self.youtube_dir / "video.round_offsets.json"))
        self._clear_hook_marker(self.youtube_dir)

    def _clear_hook_marker(self, youtube_dir: Path) -> None:
        """Undo a previous hook prepend's sidecar bookkeeping.

        The overlay output has no hook, so a sidecar still carrying
        `hook_seconds` (and offsets shifted by it) described the *old* video.
        Left alone, that marker makes step 5 skip the hook while every
        downstream timestamp is displaced by the hook duration — the drift class
        that has been "fixed" repeatedly. Prefer the un-hooked copy when the
        prepend kept one; otherwise shift the offsets back.
        """
        sidecar = youtube_dir / "video.round_offsets.json"
        nohook_sidecar = youtube_dir / "video.round_offsets.nohook.json"
        try:
            data = json.loads(sidecar.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        hook_s = float(data.get("hook_seconds") or 0)
        if nohook_sidecar.is_file() and nohook_sidecar.stat().st_mtime > sidecar.stat().st_mtime:
            shutil.copy2(nohook_sidecar, sidecar)
            print("  [fix] restored un-hooked sidecar (overlay ran without a hook)")
            return
        if not hook_s:
            return
        print(f"  [fix] cleared hook marker ({hook_s:.3f}s) from the fresh overlay sidecar")
        data["round_offsets"] = {
            k: float(v) - hook_s for k, v in (data.get("round_offsets") or {}).items()}
        data["total_duration_seconds"] = float(
            data.get("total_duration_seconds", 0) or 0) - hook_s
        data.pop("hook_seconds", None)
        data.pop("hook_cfg_hash", None)
        sidecar.write_text(json.dumps(data, indent=2), encoding="utf-8")

    def step_concat(self) -> None:
        if not self.render_dir.exists():
            fail(3, "CONCAT_RENDER_DIR_MISSING", f"render dir not found: {self.render_dir}")
        self._check_voice_capture(3)
        skip_failed = getattr(self.args, "skip_failed_rounds", False)

        concat_args = ["cs2archive/pov/concat_rounds.py", str(self.render_dir)]
        # The overlay encode owns the delivery canvas (it stretches the capture
        # to 2560x1440 in its one pass). --raw-only has no overlay encode, so
        # the concat pass has to carry the canvas instead.
        if self.skip_overlay:
            from cs2archive.capture_res import delivery_size

            delivery_w, delivery_h = delivery_size()
            concat_args += ["--width", str(delivery_w), "--height", str(delivery_h)]
            print(f"  [scale] raw-only: concat delivers {delivery_w}x{delivery_h}")
        scaling = (self.meta.get("scaling_mode") or "").strip()
        if scaling:
            concat_args += ["--scaling-mode", scaling]
        if skip_failed or load_voided_rounds(self.render_dir):
            concat_args += ["--allow-gaps"]
        r = self._run_py(concat_args, timeout=36000)
        if r.returncode != 0:
            fail(3, "CONCAT_FAILED", f"concat_rounds.py exited {r.returncode}")

        combined = self.render_dir / "combined.mp4"
        if not combined.exists():
            fail(3, "CONCAT_NO_COMBINED", f"no combined.mp4 found in {self.render_dir}")
        if combined.stat().st_size < 100000:
            fail(3, "CONCAT_OUTPUT_TOO_SMALL", f"combined.mp4 suspiciously small: {combined.stat().st_size} bytes")

        self._validate_concat(combined, skip_failed=skip_failed)

        if self.skip_overlay:
            self.youtube_dir.mkdir(parents=True, exist_ok=True)
            self._copy_video_to_youtube(self.youtube_dir, combined, label="raw")
            self._copy_round_offsets(self.youtube_dir)

    # ── Step 4: Overlay ───────────────────────────────────────────────────

    def _overlay_provenance(self, look_ok: bool) -> dict:
        """Whether the overlay in ``youtube/`` is the one this run would produce.

        Every input that decides the composite's CONTENT is checked, not just
        the look: a re-baked ``combined.mp4`` or an edited tick/frame sidecar
        makes an existing overlay stale even when the look is unchanged. The
        result drives ALL resume decisions (youtube skip, render-side recovery,
        work-input re-establishment, forced rebuild) so they cannot disagree —
        the previous code gated the rebuild on the look alone, so a re-baked
        source or a mismatched sync stamp still reused the stale composite.
        """
        dst = self.youtube_dir / "video.mp4"
        src = self.render_dir / "combined.mp4"
        have_output = dst.is_file() and dst.stat().st_size > 100_000
        re_baked = bool(
            have_output and src.is_file()
            and src.stat().st_mtime > dst.stat().st_mtime
        )
        stamp = self.youtube_dir / ".overlay_inputs.sha256"
        mine = _overlay_inputs_hash(self.render_dir)
        stamp_ok = False
        if stamp.is_file():
            try:
                stamp_ok = stamp.read_text(encoding="utf-8").strip() == mine
            except OSError:
                stamp_ok = False
        reasons: list[str] = []
        if not have_output:
            reasons.append("no overlay output")
        if re_baked:
            reasons.append("combined.mp4 re-baked")
        if not stamp_ok:
            reasons.append("tick/frame inputs changed")
        if not look_ok:
            reasons.append("overlay look changed")
        return {
            "ok": have_output and not re_baked and stamp_ok and look_ok,
            "have_output": have_output,
            "re_baked": re_baked,
            "stamp_ok": stamp_ok,
            "look_ok": look_ok,
            "reasons": reasons,
        }

    def _overlay_target_size(self, video_path: Path) -> tuple[int, int] | None:
        """Delivery canvas for the overlay encode: always 2560x1440.

        Every POV ships on the export canvas, whatever CS2 rendered — a 4:3
        pro's 1280x960 master is stretched to fill 16:9. The stretch is one
        resample folded into this encode (``scale=W:H``, no aspect preserved),
        never a second pass over the video. Returns None only when the master
        already *is* that size (a 16:9 pro captured at 1440p) or when its size
        cannot be probed.
        """
        from cs2archive.capture_res import delivery_size

        export_w, export_h = delivery_size()
        try:
            r = subprocess.run(
                [settings.ffprobe_exe, "-v", "error", "-select_streams", "v:0",
                 "-show_entries", "stream=width,height", "-of", "csv=p=0",
                 str(video_path)],
                capture_output=True, text=True, timeout=60,
            )
            parts = (r.stdout or "").strip().split(",")
            src_w, src_h = int(parts[0]), int(parts[1])
        except (OSError, ValueError, IndexError, subprocess.SubprocessError):
            return None
        if (src_w, src_h) == (export_w, export_h):
            return None
        print(f"  [scale] {src_w}x{src_h} -> {export_w}x{export_h} (delivery canvas, "
              f"aspect ignored) folded into the overlay encode")
        return (export_w, export_h)

    def _establish_overlay_work_input(
        self,
        target_dir: Path,
        video_path: Path,
        prov: dict,
        recover_ok: bool,
    ) -> bool:
        """Make ``.overlay_work/video.mp4`` the input a rebuild must start from.

        Returns True when a render-side overlay was recovered and copied to
        youtube/ (the caller is done), False when the caller must run
        ``overlay_pov.py``.

        Two failure modes this closes:

        * A recovered overlay left in the work dir would be composited a SECOND
          time on a rebuild, then stamped as the requested look.
        * ``combined.mp4`` missing used to warn and reuse whatever work copy was
          there — which may itself be an old recovered overlay. Reuse now
          requires recorded provenance proving the file is the raw input.
        """
        # Auto-recover from render-side overlay artifacts only.
        # Do NOT treat youtube/..._overlay/video.mp4 as a resume source —
        # that is the destination we may be intentionally regenerating.
        src = self.render_dir / "combined.mp4"
        have_src = src.is_file() and src.stat().st_size >= 100_000
        external = self._find_overlay_video(include_youtube=False)
        if external is not None and not recover_ok:
            print(f"  [recover] ignoring stale render-side overlay "
                  f"{external.name} ({', '.join(prov['reasons'])}) — re-rendering")
            external = None
        if external is not None and have_src and (
                external.stat().st_mtime < src.stat().st_mtime):
            # The composite predates the source it was built from, so it cannot
            # describe the current combined.mp4 even in the right look.
            print(f"  [recover] ignoring stale render-side overlay "
                  f"{external.name} (older than combined.mp4) — re-rendering")
            external = None
        if external is not None and external.exists():
            target_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(str(external), str(video_path))
            _write_work_provenance(target_dir, "recovered_overlay",
                                   str(external), video_path)
            print(f"  [recover] copied pre-rendered overlay "
                  f"({external.stat().st_size / 1e9:.1f} GB) from "
                  f"{external.parent.name}/{external.name} -> overlay work dir; "
                  f"skipping overlay_pov.py (already overlaid)")
            self._copy_overlay_result_to_youtube(overlay=video_path)
            return True

        if not have_src:
            # No source to rebuild from. Reusing the work copy is only safe
            # when its provenance proves it is the RAW input: a recovered
            # overlay would be composited a second time and then stamped as
            # the requested look.
            rec = (_read_work_provenance(target_dir, video_path)
                   if video_path.exists() else None)
            if rec is not None and rec.get("kind") == "raw":
                print("  [warn] combined.mp4 missing — reusing the work copy "
                      "recorded as the raw input (cannot rebuild)")
                return False
            kind = rec.get("kind") if rec else "unknown"
            fail(4, "OVERLAY_NO_INPUT",
                 f"combined.mp4 missing/empty in {self.render_dir} and the "
                 f"overlay work copy is not a recorded raw input "
                 f"(provenance: {kind}) — refusing to rebuild from a "
                 f"possibly-composited file")
            return False

        target_dir.mkdir(parents=True, exist_ok=True)
        if video_path.exists():
            # Drop the stale work copy so the raw combined.mp4 is the input.
            # combined.mp4 keeps its own link.
            video_path.unlink()
            print(f"  [setup] discarded stale work copy {video_path.name} "
                  f"({', '.join(prov['reasons'])})")
        # Hardlink instead of copy: combined.mp4 can be 30+ GB after the 1440p
        # scale, and a full copy doubles disk usage (and fails outright when the
        # disk is nearly full). Same volume => hardlink costs nothing;
        # overlay_pov.py only READS the input and writes video.overlay.mp4
        # separately.
        try:
            os.link(str(src), str(video_path))
            linked = True
        except OSError:
            # Cross-volume or filesystem without hardlinks -> copy.
            shutil.copy2(str(src), str(video_path))
            linked = False
        _write_work_provenance(target_dir, "raw", str(src), video_path)
        # Copy sidecar (round_offsets.json) alongside video.mp4 —
        # overlay_pov.py looks for <video>.round_offsets.json next to video.mp4.
        sidecar_src = self.render_dir / "combined.round_offsets.json"
        if sidecar_src.is_file():
            sidecar_dst = target_dir / "video.round_offsets.json"
            shutil.copy2(str(sidecar_src), str(sidecar_dst))
            print(f"  [setup] copied sidecar to {sidecar_dst.name}")
        verb = "hardlinked" if linked else "copied"
        print(f"  [setup] {verb} combined.mp4 into renders/.overlay_work/ "
              f"for overlay_pov.py")
        return False

    def step_overlay(self) -> None:
        """Apply util-cam PiP overlay (+ optional keyboard). Skipped in --raw-only mode."""
        # Skip in raw-only mode
        if self.skip_overlay:
            print("  [skip] Raw-only mode: overlay step disabled")
            return

        # Audio is mixed here; Swift's HUD was captured in step 2.
        enable_voice = self._voice_enabled()
        self._check_voice_capture(4)

        # Skip if the overlay variant already has a valid video (resume from
        # a previous successful run where .overlay_work was cleaned).
        # The requested look (button preset / press animation / keyboard /
        # straightforward filter) is part of the resume fingerprint: a
        # matching look reuses the existing composite, a different one
        # re-renders. Previously ANY explicit --overlay-style/--overlay-anim
        # bypassed the cache outright, so re-running with the same pinned look
        # re-ran the overlay for an identical result — and toggling --keyboard
        # did NOT invalidate the cache at all, shipping a stale overlay.
        look = _overlay_look(self.args)
        look_ok = _overlay_look_matches(self.youtube_dir, look)
        prov = self._overlay_provenance(look_ok)
        if prov["ok"]:
            from cs2archive.overlay.overlay_encode import _require_overlay_audio
            body = self.youtube_dir / "video.nohook.mp4"
            try:
                _require_overlay_audio(
                    body if body.is_file() else self.youtube_dir / "video.mp4")
            except (RuntimeError, ValueError, subprocess.SubprocessError) as exc:
                fail(4, "OVERLAY_AUDIO_MISSING", str(exc))
            print(f"  [skip] Overlay video already exists in "
                  f"{self.youtube_dir.name}/video.mp4")
            return
        print(f"  [re-overlay] {', '.join(prov['reasons'])} — "
              f"re-running overlay_pov.py")
        # A render-side overlay carries no look/input record of its own, so it
        # can only be trusted when the requested look AND the sync inputs are
        # the ones it was built from. Recovering it otherwise copies the OLD
        # composite into youtube/ and stamps it with the NEW look — the exact
        # stale reuse this fingerprint exists to prevent.
        recover_ok = prov["look_ok"] and prov["stamp_ok"] and not prov["re_baked"]
        rebuild = True

        # Work under renders/ so intermediate files (batches, sidecar)
        # don't clutter youtube/. Only copy final result to youtube/.
        target_dir = self.render_dir / ".overlay_work"

        video_path = target_dir / "video.mp4"
        # Ensure the round_offsets sidecar is always present next to video.mp4.
        # overlay_pov.py needs <video>.round_offsets.json for tick->frame sync.
        # The copy below is normally done together with video.mp4, but if a
        # previous run left video.mp4 behind without its sidecar (e.g. killed
        # between the two copies), re-copy the sidecar so resume works.
        sidecar_dst = target_dir / "video.round_offsets.json"
        sidecar_src = self.render_dir / "combined.round_offsets.json"
        if video_path.exists() and not sidecar_dst.exists() and sidecar_src.is_file():
            target_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(str(sidecar_src), str(sidecar_dst))
            print(f"  [setup] re-copied missing sidecar to {sidecar_dst.name}")
        # A failed provenance check invalidates the work dir's GENERATED output
        # too, not just the youtube copy: .overlay_work/video.overlay.mp4 is the
        # composite run_overlay would otherwise resume from (remuxing audio into
        # the old picture), and .overlay_work/video.mp4 may be a recovered
        # overlay rather than the raw input. Re-establish the raw input and
        # force a rebuild. combined.mp4 itself is never touched.
        if self._establish_overlay_work_input(
                target_dir, video_path, prov, recover_ok):
            return
        if not self.demo_path or not self.demo_path.exists():
            fail(4, "OVERLAY_NO_DEMO",
                 f"demo required for overlay but not found: {self.demo_path}")
            return
        steam_id = self.state["data"].get("steam_id", self.meta.get("steam_id", ""))
        if not steam_id:
            fail(4, "OVERLAY_NO_STEAM_ID", "no steam_id for overlay")
            return

        work_dir = self.render_dir / ".overlay_work"
        work_dir.mkdir(parents=True, exist_ok=True)
        target_size = self._overlay_target_size(video_path)
        from cs2archive.overlay.overlay_pov import run_overlay
        from cs2archive.overlay.overlay_utilcams import _ensure_cs2util_data
        try:
            _ensure_cs2util_data(Path(self.demo_path))
            run_overlay(
                Path(video_path),
                Path(self.demo_path),
                steam_id,
                None,
                getattr(self.args, "overlay_batches", 10),
                util_cams_root=self.render_dir / "utility_cams",
                work_dir=work_dir,
                keyboard=bool(getattr(self.args, "keyboard", True)),
                include_straightforward=(not bool(
                    getattr(self.args, "straightforward_filter", False))),
                overlay_style=getattr(self.args, "overlay_style", None) or "auto",
                overlay_anim=getattr(self.args, "overlay_anim", "instant") or "instant",
                map_name=getattr(self, "map_name", None),
                force_rebuild=rebuild,
                target_size=target_size,
            )
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 1
            if code:
                fail(4, "OVERLAY_FAILED", f"overlay_pov exited {code}")

        overlay_sidecar = video_path.with_suffix(".overlay.mp4")
        if not overlay_sidecar.exists():
            fail(4, "OVERLAY_NO_OUTPUT",
                 f"overlay_pov.py succeeded but {overlay_sidecar} not found")
            return

        # -- Voice comms: mix POV-team voice into the overlay audio. ---------
        # Runs only when voice is enabled, with the selected speaker HUD. Uses
        # the FIXED packet-aligned decoder; video is stream-copied (no re-encode).
        if enable_voice:
            offsets_for_comms = target_dir / "video.round_offsets.json"
            if not offsets_for_comms.is_file():
                offsets_for_comms = self.render_dir / "combined.round_offsets.json"
            comms_out = video_path.with_name("video.overlay.voice.mp4")
            r = self._run_py([
                "cs2archive/faceit/mix_team_voice.py",
                "--demo", str(self.demo_path),
                "--video", str(overlay_sidecar),
                "--steam-id", steam_id,
                "--offsets", str(offsets_for_comms),
                "--out", str(comms_out),
                "--force",
            ], timeout=7200, capture_output=True, text=True)
            if r.stdout:
                print(r.stdout)
            if r.returncode != 0:
                if r.stderr:
                    print("[stderr]", r.stderr[-2000:])
                fail(4, "VOICE_COMMS_FAILED", f"mix_team_voice.py exited {r.returncode}")
            if comms_out.exists() and comms_out.stat().st_size > 100_000:
                comms_out.replace(overlay_sidecar)
                print(f"  [voice-comms] mixed team voice into {overlay_sidecar.name}")

        # Copy overlay result from renders/ work dir -> youtube/ variant dir
        self._copy_overlay_result_to_youtube(overlay=overlay_sidecar)
        # Free the big mezzanine files immediately: per-round clips + native
        # pre-scale source are dead weight once the overlay exists.
        self._purge_render_intermediates(full=False)

    def _append_outro(self, youtube_dir: Path, step_num: int = 5) -> None:
        """Generate a 5s silent outro and append it to video.mp4 inside
        ``youtube_dir``. Used for both raw and overlay variants."""
        video = youtube_dir / "video.mp4"
        if not video.exists():
            fail(step_num, "OUTRO_VIDEO_MISSING", f"video.mp4 not found in {youtube_dir}")

        self._run_py(["cs2archive/pov/generate_outro.py", str(video)], timeout=120)

        outro = youtube_dir / "outro.mp4"
        if not outro.exists():
            fail(step_num, "OUTRO_CLIP_MISSING", f"outro.mp4 not generated in {youtube_dir}")
        if outro.stat().st_size < 1000:
            fail(step_num, "OUTRO_TOO_SMALL", f"outro.mp4 too small: {outro.stat().st_size} bytes")

        temp = youtube_dir / "video.temp.mp4"
        outro_dur = self._probe_duration(outro)
        with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False) as f:
            f.write(f"file '{video.resolve()}'\n")
            f.write(f"file '{outro.resolve()}'\n")
            list_path = f.name

        r = subprocess.run(
            [settings.ffmpeg_exe, "-y", "-f", "concat", "-safe", "0", "-i", list_path,
             "-c", "copy", str(temp)],
            capture_output=True, text=True, timeout=3600,
        )
        Path(list_path).unlink(missing_ok=True)

        if r.returncode != 0:
            temp.unlink(missing_ok=True)
            fail(step_num, "OUTRO_CONCAT_FAILED", f"ffmpeg concat failed: {r.stderr[-300:]}")

        temp.replace(video)
        outro.unlink()
        # Record the outro length so a later run can tell this video already
        # has something appended and must not be adopted as the raw body.
        if outro_dur > 0:
            sidecar = youtube_dir / "video.round_offsets.json"
            try:
                data = json.loads(sidecar.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                data = None
            if data is not None:
                data["outro_seconds"] = outro_dur
                sidecar.write_text(json.dumps(data, indent=2), encoding="utf-8")
        vid_mb = video.stat().st_size / 1024 / 1024
        print(f"  [OK] Outro appended in {youtube_dir.name}/ ({vid_mb:.0f} MB)")

    def _purge_render_intermediates(self, full: bool = False) -> None:
        """Reclaim disk space by deleting render intermediates.

        Disk exhaustion ([WinError 112]) during overlay was caused by keeping
        ~50 GB of mezzanine files alive long after they were consumed:
          - round-*.mp4 / batch-*.mp4   (per-round CSDM clips, post-concat)
          - combined.native.mp4         (pre-scale source)
          - .overlay_work/              (hardlinked/copied working video)
          - combined.mp4                (scaled 1440p mezzanine)

        light (full=False, end of step 4): delete everything EXCEPT
            combined.mp4 + sidecar — those still allow a re-overlay without
            a full re-render if a later step fails.
        full=True (after step 6 -> video is youtube-ready): delete the whole
            renders/pov-* folder. The finished video lives in youtube/, and
            upload_pending.py only reads youtube/*/upload_meta.json.

        Opt out with --keep-intermediates.
        """
        if getattr(self.args, "keep_intermediates", False):
            return
        if not self.render_dir.exists():
            return
        freed = 0
        try:
            if full:
                freed = sum(f.stat().st_size for f in self.render_dir.rglob("*") if f.is_file())
                shutil.rmtree(self.render_dir, ignore_errors=False)
                print(f"  [cleanup] removed {self.render_dir.name}/ "
                      f"({freed / 1e9:.1f} GB) — video is youtube-ready")
                return
            patterns = ("round-*.mp4", "batch-*.mp4")
            targets: list[Path] = []
            for pat in patterns:
                targets.extend(self.render_dir.glob(pat))
            native = self.render_dir / "combined.native.mp4"
            if native.exists():
                targets.append(native)
            work = self.render_dir / ".overlay_work"
            for t in targets:
                try:
                    freed += t.stat().st_size
                    t.unlink()
                except OSError:
                    pass
            if work.exists():
                shutil.rmtree(work, ignore_errors=True)
            if freed > 0:
                print(f"  [cleanup] freed {freed / 1e9:.1f} GB of render "
                      f"intermediates (kept combined.mp4 for re-overlay)")
        except OSError as e:
            print(f"  [WARN] intermediate cleanup failed (non-fatal): {e}")

    def _ensure_hook(self, pov_video: Path) -> tuple[Path | None, str]:
        """Render/assemble the hook cold open. ``(None, "")`` when there is none.

        Generation only — the caller decides how the hook is joined, so
        re-rendering a hook never rewrites the delivered video. ``pov_video``
        supplies the resolution/fps the hook must match.

        Hook moments join with jump cuts; the hook tail is faded to black at
        assembly and the intro head fades back in, so the hook->intro boundary
        reads as a dip-to-black across the stream-copy cut (the main video is
        never re-encoded).

        The hook is rendered separately from the POV because the POV footage
        carries the full HUD (scores/round timer = spoilers). Hook segments are
        rendered with the full HUD but the compact alive-count team bar and
        the score digits blurred at assembly (the Shorts HUD policy) and
        re-encoded with the overlay final-export profile, so the join is a
        plain stream copy.

        A demo with no qualifying moment is a normal skip (not an error) — the
        video simply ships without a hook. Raw-only skips (raw stays raw).
        """
        if getattr(self.args, "no_hook", False):
            print("  [skip] --no-hook: no hook cold open")
            return None, ""
        if self.skip_overlay:
            print("  [skip] raw-only: no hook")
            return None, ""
        if not self.demo_path or not self.demo_path.exists():
            fail(5, "HOOK_NO_DEMO", f"demo required for hook: {self.demo_path}")
        if not self.steam_id:
            fail(5, "HOOK_NO_STEAM_ID", "no steam_id for hook")

        hook_dir = _hook_dir(self.render_dir)
        timeline = hook_dir / "hook_timeline.json"
        max_seconds = float(getattr(self.args, "hook_max_seconds", 30.0))
        max_moments = int(getattr(self.args, "hook_max_moments", 3))
        min_round = int(getattr(self.args, "hook_min_round", 2))
        min_seconds = float(getattr(self.args, "hook_min_seconds", 10.0))

        # A cached timeline is reused to avoid re-running detection. Validate it
        # against the CURRENT filters first — otherwise a changed tier/threshold/
        # round filter would be silently ignored by a stale cache.
        if timeline.is_file():
            try:
                from cs2archive.pov.build_hook_timeline import (
                    DEFAULT_TIERS, INSTA_RULE_VERSION, timeline_matches)
                cached = json.loads(timeline.read_text(encoding="utf-8"))
                want_tiers = ([t.strip() for t in str(self.args.hook_tiers).split(",") if t.strip()]
                              if getattr(self.args, "hook_tiers", None)
                              else [t for t in DEFAULT_TIERS.split(",") if t.strip()])
                if not timeline_matches(cached, tiers=want_tiers, min_round=min_round,
                                        max_moments=max_moments,
                                        max_seconds=max_seconds,
                                        min_seconds=min_seconds,
                                        rule_version=INSTA_RULE_VERSION):
                    print("  [stale] hook_timeline.json built with different filters "
                          "— rebuilding")
                    timeline.unlink()
                    for stale in (hook_dir / "hook_render.json", hook_dir / "hook.mp4"):
                        stale.unlink(missing_ok=True)
            except Exception as e:  # noqa: BLE001
                print(f"  [warn] could not validate cached hook timeline ({e}) — rebuilding")
                timeline.unlink(missing_ok=True)

        # 1. Select moments (detection runs only when there is no cached timeline;
        #    delete hook_timeline.json to re-tune the tier threshold).
        if not timeline.is_file():
            args = [
                "cs2archive/pov/build_hook_timeline.py", str(self.demo_path),
                "--player", self.steam_id,
                "--pov-dir", str(self.render_dir),
                "--max-moments", str(max_moments),
                "--max-seconds", str(max_seconds),
                "--min-seconds", str(min_seconds),
                "--min-round", str(min_round),
            ]
            if getattr(self.args, "hook_tiers", None):
                args += ["--tiers", str(self.args.hook_tiers)]
            r = self._run_py(args, timeout=3600)
            if r.returncode != 0:
                fail(5, "HOOK_TIMELINE_FAILED",
                     f"build_hook_timeline.py exited {r.returncode}")
            if not timeline.is_file():
                print("  [skip] no qualifying hook moment for this POV")
                return None, ""

        # 2. Render the planned windows (CSDM, killfeed-only HUD).
        # Same cfg inputs as the POV render (canonical nick + rename map) so
        # the crosshair/viewmodel match; the hook only changes the HUD.
        hook_args = [
            "cs2archive/pov/render_hook.py", str(timeline),
            "--max-seconds", str(max_seconds),
            "--min-seconds", str(float(getattr(self.args, "hook_min_seconds", 10.0))),
            "--hook-timeout", str(getattr(self.args, "hook_timeout", 150.0)),
            "--hook-retries", str(getattr(self.args, "hook_retries", 2)),
            "--player", (self.meta.get("player") or "").strip(),
        ]
        if self.is_faceit and not self.meta.get("skip_rename"):
            rename_map = self._cached_rename_map()
            if rename_map:
                hook_args += ["--rename", json.dumps(rename_map)]
        r = self._run_py(hook_args, timeout=14400)
        if r.returncode != 0:
            fail(5, "HOOK_RENDER_FAILED", f"render_hook.py exited {r.returncode}")
        render_json = hook_dir / "hook_render.json"
        if not render_json.is_file():
            # render_hook exits 0 without a render JSON when the planned hook
            # is below --hook-min-seconds: a lone 3s flash into the intro is
            # disorienting, so the video ships with no hook (normal skip).
            print("  [skip] hook below minimum length for this POV")
            return None, ""

        # 3. Join the clips with jump cuts at the POV's resolution/fps,
        # fading the tail to black (dip-to-black into the intro head's fade-in).
        hook_mp4 = hook_dir / "hook.mp4"
        r = self._run_py([
            "cs2archive/pov/assemble_hook.py", str(render_json),
            "--pov-video", str(pov_video),
            "--end-fade", str(float(getattr(self.args, "hook_fade", 0.5))),
        ], timeout=7200)
        if r.returncode != 0:
            fail(5, "HOOK_ASSEMBLE_FAILED", f"assemble_hook.py exited {r.returncode}")
        if not hook_mp4.is_file() or hook_mp4.stat().st_size < 1_000_000:
            fail(5, "HOOK_NO_OUTPUT", f"hook missing or tiny: {hook_mp4}")

        # The cfg render_hook just built (it re-renders segments whenever the
        # plan/cfg/avatar policy changed — see its stale guard). Hashing the cfg
        # that actually reached CSDM is what makes a hook-code change invalidate
        # an existing assembly: `hook_seconds` alone cannot tell whether the
        # pixels in video.mp4 still match the code.
        current_cfg_hash = ""
        try:
            import hashlib
            from cs2archive.pov.render_hook import HOOK_RENDER_VERSION
            cfg_doc = json.loads((hook_dir / "hook_csdm.json").read_text(encoding="utf-8"))
            cfgs = [s.get("cfg", "").strip()
                    for s in (cfg_doc.get("sequences") or [])]
            # The version token is what makes a *mechanism* change (e.g. the
            # crosshair now also handed to CS2 as --cfg) invalidate an assembly
            # whose cfg text is byte-identical but whose pixels are not.
            cfgs.append(f"render_version={HOOK_RENDER_VERSION}")
            # Assembly-only blur changes must invalidate the delivered video,
            # without invalidating expensive CS2 segment renders.
            from cs2archive import hud_score_blur
            cfgs.append(hashlib.sha256(Path(hud_score_blur.__file__).read_bytes()).hexdigest())
            current_cfg_hash = hashlib.sha256("\n".join(cfgs).encode()).hexdigest()[:16]
        except Exception as e:  # noqa: BLE001
            print(f"  [warn] could not hash hook cfg ({e}) — re-assembling")
        return hook_mp4, current_cfg_hash

    def _prepend_hook(self, youtube_dir: Path, step_num: int = 5) -> None:
        """LEGACY incremental hook prepend (no un-assembled body available).

        Only used for directories assembled by the old three-pass flow, where
        the body cannot be recovered. New runs go through ``step_outro``'s
        single assembly pass.
        """
        video = youtube_dir / "video.mp4"
        if not video.exists():
            fail(step_num, "HOOK_VIDEO_MISSING", f"video.mp4 not found in {youtube_dir}")
        sidecar = youtube_dir / "video.round_offsets.json"
        sidecar_hook_s = 0.0
        prepended_cfg_hash = ""
        if sidecar.is_file():
            try:
                sidecar_data = json.loads(sidecar.read_text())
            except Exception:
                sidecar_data = {}
            sidecar_hook_s = float(sidecar_data.get("hook_seconds", 0) or 0)
            prepended_cfg_hash = str(sidecar_data.get("hook_cfg_hash") or "")

        hook_mp4, current_cfg_hash = self._ensure_hook(video)
        if hook_mp4 is None:
            return

        nohook_video = youtube_dir / "video.nohook.mp4"
        nohook_sidecar = youtube_dir / "video.round_offsets.nohook.json"
        # Skip the (expensive) prepend only when the hook already in video.mp4 was
        # built from this exact cfg.
        if (sidecar_hook_s > 0 and current_cfg_hash
                and current_cfg_hash == prepended_cfg_hash):
            print("  [skip] hook already prepended (unchanged cfg)")
            return
        if sidecar_hook_s > 0:
            if nohook_video.is_file():
                # Hook changed: restore the un-hooked video + sidecar, then
                # prepend the freshly rendered hook instead of shipping the
                # stale one.
                print(f"  [stale] hook cfg changed — re-prepending from "
                      f"{nohook_video.name}")
                # Unlink first: video.mp4 can be a hardlink to a render-dir
                # work copy, and copy2 would write THROUGH that shared inode.
                video.unlink(missing_ok=True)
                shutil.copy2(nohook_video, video)
                if nohook_sidecar.is_file():
                    shutil.copy2(nohook_sidecar, sidecar)
            else:
                print("  [skip] hook already prepended (no un-hooked copy to "
                      "rebuild from; re-run --step 4 to redo the hook)")
                return

        try:
            from cs2archive.faceit.intro_prepend import prepend as _prepend_segment
        except Exception as e:  # noqa: BLE001
            fail(step_num, "HOOK_IMPORT_FAILED", f"intro_prepend.prepend: {e}")
        out = youtube_dir / "video.hook.mp4"
        # Keep the un-hooked video + sidecar so a changed hook (crosshair/cfg/HUD)
        # can be re-prepended without re-running the overlay.
        if not nohook_video.exists():
            try:
                os.link(video, nohook_video)
            except OSError:
                shutil.copy2(video, nohook_video)
        if sidecar.is_file() and not nohook_sidecar.exists():
            shutil.copy2(sidecar, nohook_sidecar)
        _prepend_segment(hook_mp4, video, out)
        if not out.is_file() or out.stat().st_size < 1_000_000:
            fail(step_num, "HOOK_PREPEND_FAILED", f"prepend produced nothing: {out}")
        out.replace(video)

        hook_dur = self._probe_duration(hook_mp4)
        print(f"  [OK] Hook prepended in {youtube_dir.name}/ ({hook_dur:.2f}s)")
        self._shift_sidecar_offsets(sidecar, hook_dur, step_num=step_num,
                                    hook_seconds=hook_dur,
                                    hook_cfg_hash=current_cfg_hash)

    def _shift_sidecar_offsets(self, sidecar: Path, delta: float, *,
                               step_num: int = 5, **fields) -> None:
        """Shift every downstream timestamp by ``delta`` and record ``fields``."""
        if not sidecar.is_file():
            return
        try:
            data = json.loads(sidecar.read_text(encoding="utf-8"))
        except Exception as e:  # noqa: BLE001
            fail(step_num, "SIDECAR_UNREADABLE", f"{sidecar.name}: {e}")
            return
        data["round_offsets"] = {k: float(v) + delta
                                 for k, v in (data.get("round_offsets") or {}).items()}
        data["total_duration_seconds"] = float(
            data.get("total_duration_seconds", 0) or 0) + delta
        data.update(fields)
        fps = self._probe_fps(self.youtube_dir / "video.mp4") or 60.0
        if isinstance(data.get("freeze_windows"), list):
            for w in data["freeze_windows"]:
                try:
                    w["frame"] = float(w.get("frame", 0)) + delta * fps
                except Exception:
                    pass
        sidecar.write_text(json.dumps(data, indent=2), encoding="utf-8")

    def _ensure_intro_segment(self, pov_video: Path) -> Path | None:
        """Compose the match intro card + buy-phase lead-in. None when N/A.

        Generation only — the caller decides how the segment is joined. FACEIT
        cards only: the intro card generator needs a FACEIT match. Raw-only
        skips (raw stays raw).
        """
        if self.skip_overlay:
            print("  [skip] raw-only: no intro")
            return None
        if not self.is_faceit:
            print("  [skip] intro card needs a FACEIT match (HLTV TODO)")
            return None
        if not self.demo_path or not self.demo_path.exists():
            fail(5, "INTRO_NO_DEMO", f"demo required for intro: {self.demo_path}")
        if not self.steam_id:
            fail(5, "INTRO_NO_STEAM_ID", "no steam_id for intro")

        intro_dir = _intro_dir(self.render_dir)
        intro_png = intro_dir / "intro.png"
        # Only trust an intro produced by the Repeek snapshot builder; any
        # other intro.png (e.g. the removed drawn card) must be rebuilt.
        intro_ok = False
        if intro_png.is_file():
            try:
                det = json.loads((intro_dir / "intro_details.json").read_text(encoding="utf-8"))
                intro_ok = (
                    det.get("builder") == "create_repeek_intro"
                    and det.get("effect") == "pane_drop_shadow"
                    and det.get("effect_version") == 5
                )
            except Exception:
                intro_ok = False
        if not intro_ok:
            # Intro frame = a snapshot of the real FACEIT/Repeek room page
            # (scrapers.repeek_snapshot), not a card drawn by us.
            r = self._run_py([
                "cs2archive/faceit/create_repeek_intro.py",
                "--backlog", str(self.args.backlog),
                "--output", str(intro_dir),
                "--strips-dir", str(self.render_dir / "stat-strips"),
            ], timeout=1800)
            if r.returncode != 0:
                fail(5, "INTRO_CARD_FAILED",
                     f"create_repeek_intro.py exited {r.returncode}")
            if not intro_png.is_file():
                cands = sorted(intro_dir.rglob("intro.png"))
                if cands:
                    intro_png = cands[0]
            if not intro_png.is_file():
                fail(5, "INTRO_CARD_MISSING", f"no intro.png under {intro_dir}")

        render_sidecar = self.render_dir / "combined.round_offsets.json"
        if not render_sidecar.is_file():
            fail(5, "INTRO_NO_SIDECAR",
                 f"combined sidecar missing: {render_sidecar}")
        segment = intro_dir / "footage" / "intro_segment.mp4"
        r_args = [
            "cs2archive/faceit/intro_prepend.py",
            "--demo", str(self.demo_path),
            "--steam-id", self.steam_id,
            "--video", str(pov_video),
            "--intro", str(intro_png),
            "--round-offsets", str(render_sidecar),
            "--segment-only",
            "--render-dir", str(intro_dir / "footage"),
            "--player", (self.meta.get("player") or "").strip(),
            # Head fade-in completes the hook's dip-to-black (hook tail fades
            # out, hard cut on black, intro fades back in). Without a hook it
            # simply opens the video from black.
            "--fade-in", str(float(getattr(self.args, "hook_fade", 0.5))),
        ]
        # Match the intro footage's speaker HUD to the POV render: swift
        # only when voice actually rendered it, else mount nothing ("off").
        # _voice_indicator_style() returns the default "swift" even when voice
        # is disabled, so gate on _voice_enabled() here.
        if self._voice_enabled() and self._voice_indicator_style() == "swift":
            r_args += ["--voice-indicators", self._voice_indicator_style()]
        else:
            r_args += ["--voice-indicators", "off"]
        if self.is_faceit and not self.meta.get("skip_rename"):
            rename_map = self._cached_rename_map()
            if rename_map:
                r_args += ["--rename", json.dumps(rename_map)]
        r = self._run_py(r_args, timeout=7200)
        if r.returncode != 0:
            # Resilience: if the intro footage render fails (CSDM/HLAE flake)
            # but a composed segment already exists, ship it with a loud
            # warning instead of failing the run. The segment shows buy-phase
            # footage, which never exhibits the round-end avatar defect, so a
            # pre-avatar-policy segment is visually fine.
            if segment.is_file() and segment.stat().st_size >= 1_000_000:
                print(f"  [WARN] intro footage render failed (rc={r.returncode}) — "
                      f"reusing existing {segment.name} "
                      f"({segment.stat().st_size / 1e6:.1f} MB). The intro "
                      f"shows buy-phase footage only; investigate the CSDM "
                      f"'Game error' separately.")
            else:
                fail(5, "INTRO_FAILED", f"intro_prepend.py exited {r.returncode}")
        if not segment.is_file() or segment.stat().st_size < 1_000_000:
            fail(5, "INTRO_NO_OUTPUT", f"intro segment missing: {segment}")
        return segment

    def _prepend_intro(self, youtube_dir: Path, step_num: int = 5) -> None:
        """LEGACY incremental intro prepend (no un-assembled body available)."""
        video = youtube_dir / "video.mp4"
        if not video.exists():
            fail(step_num, "INTRO_VIDEO_MISSING", f"video.mp4 not found in {youtube_dir}")
        sidecar = youtube_dir / "video.round_offsets.json"
        if sidecar.is_file():
            try:
                if float(json.loads(sidecar.read_text()).get("intro_seconds", 0) or 0) > 0:
                    print("  [skip] intro already prepended (sidecar intro_seconds set)")
                    return
            except Exception:
                pass
        segment = self._ensure_intro_segment(video)
        if segment is None:
            return
        try:
            from cs2archive.faceit.intro_prepend import prepend as _prepend_segment
        except Exception as e:  # noqa: BLE001
            fail(step_num, "INTRO_IMPORT_FAILED", f"intro_prepend.prepend: {e}")
        intro_out = youtube_dir / "video.intro.mp4"
        _prepend_segment(segment, video, intro_out)
        if not intro_out.is_file() or intro_out.stat().st_size < 1_000_000:
            fail(step_num, "INTRO_NO_OUTPUT", f"intro segment missing: {intro_out}")
        intro_out.replace(video)
        print(f"  [OK] Intro prepended in {youtube_dir.name}/")
        seg_dur = self._probe_duration(segment)
        if seg_dur <= 0:
            seg_dur = self._probe_duration(video)
        self._shift_sidecar_offsets(sidecar, seg_dur, step_num=step_num,
                                    intro_seconds=seg_dur)

    def _ensure_outro(self, pov_video: Path) -> Path:
        """Generate the 5s silent outro clip (idempotent, profile-checked).

        The card is stream-copied into the final join, so an existing outro
        from a run with a different capture resolution is unusable — assembly
        refuses a mixed join, and the whole run dies at step 5 (measured
        2026-12-06: a 1920x1440 card from the previous capture against a
        1280x960 body, ``ASSEMBLE_VIDEO_INCOMPATIBLE``). Byte count is not
        enough; the picture profile has to match too.
        """
        outro = self.youtube_dir / "outro.mp4"
        if outro.is_file() and outro.stat().st_size >= 1000:
            from cs2archive.pov.assemble_final import probe_video_params

            want = probe_video_params(pov_video)
            have = probe_video_params(outro)
            if have is not None and have == want:
                return outro
            print(f"  [outro] stale card {have} != body {want} — regenerating")
            outro.unlink(missing_ok=True)
        self._run_py(["cs2archive/pov/generate_outro.py", str(pov_video)], timeout=120)
        if not outro.is_file():
            fail(5, "OUTRO_CLIP_MISSING", f"outro.mp4 not generated in {self.youtube_dir}")
        if outro.stat().st_size < 1000:
            fail(5, "OUTRO_TOO_SMALL", f"outro.mp4 too small: {outro.stat().st_size} bytes")
        return outro

    # ── Final assembly ───────────────────────────────────────────────────

    def _resolve_body(self) -> Path | None:
        """The un-assembled POV body (overlay output, no hook/intro/outro).

        ``video.body.mp4`` is a hardlink to the overlay result, so it costs no
        disk. A directory produced by the old three-pass flow has no such copy;
        the current ``video.mp4`` is adopted only when nothing has been
        assembled onto it yet (no hook/intro/outro marker AND no longer than
        the raw body), otherwise the caller falls back to the incremental path.
        """
        body = self.youtube_dir / "video.body.mp4"
        if body.is_file() and body.stat().st_size > 100_000:
            return body
        video = self.youtube_dir / "video.mp4"
        if not video.is_file() or video.stat().st_size <= 100_000:
            return None
        sidecar = self.youtube_dir / "video.round_offsets.json"
        try:
            data = json.loads(sidecar.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            data = {}
        if (float(data.get("hook_seconds") or 0) > 0
                or float(data.get("intro_seconds") or 0) > 0
                or float(data.get("outro_seconds") or 0) > 0):
            return None
        # Duration is the backstop for markers the old flow never wrote (the
        # outro had none): a delivered video longer than the raw body has
        # something baked in and must not be adopted as the body.
        body_total = 0.0
        try:
            body_total = float(json.loads(
                (self.render_dir / "combined.round_offsets.json")
                .read_text(encoding="utf-8")
            ).get("total_duration_seconds") or 0)
        except (OSError, json.JSONDecodeError):
            body_total = 0.0
        if body_total > 0 and self._probe_duration(video) > body_total + 1.0:
            return None
        self.youtube_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.link(video, body)
        except OSError:
            shutil.copy2(video, body)
        body_sidecar = self.youtube_dir / "video.body.round_offsets.json"
        if sidecar.is_file() and not body_sidecar.exists():
            shutil.copy2(sidecar, body_sidecar)
        print(f"  [assemble] adopted {video.name} as the un-assembled body")
        return body

    def _assembly_stamp(self, parts: list[Path], hook_cfg_hash: str) -> dict:
        """Identity of the exact part set that should be joined."""
        return {
            "version": 1,
            "hook_cfg_hash": hook_cfg_hash,
            "parts": [
                {"name": p.name, "size": p.stat().st_size,
                 "mtime": round(p.stat().st_mtime, 3)}
                for p in parts
            ],
        }

    def _assembly_matches(self, stamp: dict) -> bool:
        """True when the delivered video was assembled from exactly ``stamp``."""
        video = self.youtube_dir / "video.mp4"
        if not video.is_file() or video.stat().st_size <= 100_000:
            return False
        try:
            recorded = json.loads(
                (self.youtube_dir / ".assembly.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return False
        return recorded == stamp

    def _write_assembly_sidecar(self, body: Path, hook: Path | None,
                                intro: Path | None, outro: Path | None,
                                hook_cfg_hash: str) -> None:
        """Rebuild the delivered sidecar from the BODY sidecar + part durations.

        Deterministic and idempotent: offsets are recomputed from the body
        timeline every time instead of being shifted in place, so re-assembling
        cannot accumulate drift.
        """
        sidecar = self.youtube_dir / "video.round_offsets.json"
        body_sidecar = self.youtube_dir / "video.body.round_offsets.json"
        if not body_sidecar.is_file():
            body_sidecar = self.render_dir / "combined.round_offsets.json"
        try:
            data = json.loads(body_sidecar.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            fail(5, "ASSEMBLY_SIDECAR_UNREADABLE", f"{body_sidecar.name}: {e}")
            return
        hook_dur = self._probe_duration(hook) if hook else 0.0
        intro_dur = self._probe_duration(intro) if intro else 0.0
        outro_dur = self._probe_duration(outro) if outro else 0.0
        lead = hook_dur + intro_dur
        data["round_offsets"] = {k: float(v) + lead
                                 for k, v in (data.get("round_offsets") or {}).items()}
        data["total_duration_seconds"] = (
            float(data.get("total_duration_seconds", 0) or 0) + lead + outro_dur)
        data["hook_seconds"] = hook_dur
        data["intro_seconds"] = intro_dur
        data["outro_seconds"] = outro_dur
        if hook_cfg_hash:
            data["hook_cfg_hash"] = hook_cfg_hash
        fps = self._probe_fps(self.youtube_dir / "video.mp4") or 60.0
        if isinstance(data.get("freeze_windows"), list):
            for w in data["freeze_windows"]:
                try:
                    w["frame"] = float(w.get("frame", 0)) + lead * fps
                except Exception:
                    pass
        sidecar.write_text(json.dumps(data, indent=2), encoding="utf-8")
        print(f"  [OK] sidecar rebuilt (hook {hook_dur:.2f}s, intro "
              f"{intro_dur:.2f}s, outro {outro_dur:.2f}s)")

    @staticmethod
    def _probe_duration(video: Path) -> float:
        try:
            r = subprocess.run(
                [settings.ffprobe_exe, "-v", "error", "-show_entries", "format=duration",
                 "-of", "default=noprint_wrappers=1:nokey=1", str(video)],
                capture_output=True, text=True, timeout=60,
            )
            return float(r.stdout.strip()) if r.returncode == 0 else 0.0
        except Exception:
            return 0.0

    @staticmethod
    def _probe_fps(video: Path) -> float:
        try:
            r = subprocess.run(
                [settings.ffprobe_exe, "-v", "error", "-select_streams", "v:0",
                 "-show_entries", "stream=r_frame_rate", "-of", "csv=p=0", str(video)],
                capture_output=True, text=True, timeout=60,
            )
            num, _, den = r.stdout.strip().partition("/")
            return float(num) / float(den or 1)
        except Exception:
            return 60.0

    def step_outro(self) -> None:
        """Assemble hook + intro + POV body + outro in ONE pass.

        Component generation stays independent and resumable (each helper
        renders only what is missing); this step only decides the delivered
        order — hook -> intro card + buy phase -> POV -> outro — and joins once.
        The old flow ran three separate full-file passes over the multi-GB body
        (intro prepend, hook prepend, outro append), each reading and rewriting
        the whole file.
        """
        body = self._resolve_body()
        if body is None:
            # A directory assembled by the old three-pass flow has no
            # un-assembled body, so the components cannot be re-joined from
            # scratch. Fall back to the incremental path rather than guessing.
            print("  [assemble] no un-assembled body — using the incremental "
                  "prepend/append path")
            self._prepend_intro(self.youtube_dir, step_num=5)
            self._prepend_hook(self.youtube_dir, step_num=5)
            self._append_outro(self.youtube_dir, step_num=5)
            return

        hook, hook_cfg_hash = self._ensure_hook(body)
        intro = self._ensure_intro_segment(body)
        outro = self._ensure_outro(body)

        parts = [p for p in (hook, intro, body, outro) if p is not None]
        stamp = self._assembly_stamp(parts, hook_cfg_hash)
        if self._assembly_matches(stamp):
            print("  [skip] final assembly already matches its components")
            return

        from cs2archive.pov.assemble_final import concat_parts
        out = self.youtube_dir / "video.assembled.mp4"
        concat_parts(parts, out)
        out.replace(self.youtube_dir / "video.mp4")
        self._write_assembly_sidecar(body, hook, intro, outro, hook_cfg_hash)
        try:
            (self.youtube_dir / ".assembly.json").write_text(
                json.dumps(stamp, indent=2), encoding="utf-8")
        except OSError as e:
            print(f"  [warn] could not record assembly stamp ({e})")
        print(f"  [OK] Assembled {len(parts)} part(s) in {self.youtube_dir.name}/")

    # ── Step 6: Thumbnail ────────────────────────────────────────────────

    def _find_overlay_video(self, *, include_youtube: bool = True) -> Path | None:
        """Locate a pre-rendered overlay video.

        Search order:
          1. ``youtube/{run_id}_overlay/video.mp4`` (finished variant; for
             thumbnail bg only — NOT for step-4 resume, or a re-run would
             circularly "recover" the bad/stale youtube file and skip
             overlay_pov.py)
          2. ``renders/.../.overlay_work/video.overlay.mp4``
          3. ``renders/.../combined.overlay.mp4`` (+ legacy render-dir names)
        """
        candidates: list[Path] = []
        if include_youtube and not self.skip_overlay:
            candidates.append(self.youtube_dir / "video.mp4")
        if self.render_dir:
            candidates.append(self.render_dir / ".overlay_work" / "video.overlay.mp4")
            candidates.append(self.render_dir / "combined.overlay.mp4")
        demo_path = getattr(self, "demo_path", None)
        steam_id = getattr(self, "steam_id", None)
        if demo_path and steam_id:
            dem_stem = demo_path.stem
            player_slug = run_id_from_name(self.player)
            candidates.extend([
                PROJECT_ROOT / "renders" / f"pov-{dem_stem}_{steam_id}_full" / "combined.overlay.mp4",
                PROJECT_ROOT / "renders" / f"pov-{dem_stem}_{self.player}_full" / "combined.overlay.mp4",
                PROJECT_ROOT / "renders" / f"pov-{dem_stem}_{player_slug}" / "combined.overlay.mp4",
            ])
        for c in candidates:
            if c.is_file() and c.stat().st_size > 1024 * 1024:
                return c
        return None

    def _extract_overlay_frame(self, overlay_video: Path) -> Path | None:
        """Extract a single frame from the overlay video at ~40% of duration.

        Returns a temp JPEG path. Returns None on ffmpeg failure.
        """
        try:
            probe = subprocess.run(
                [settings.ffprobe_exe, "-v", "error", "-show_entries", "format=duration",
                 "-of", "default=noprint_wrappers=1:nokey=1", str(overlay_video)],
                capture_output=True, text=True, timeout=60,
            )
            if probe.returncode != 0:
                return None
            duration = float(probe.stdout.strip())
            seek_t = max(0.5, duration * 0.40)
            fd, name = tempfile.mkstemp(prefix="thumb_overlay_", suffix=".jpg")
            os.close(fd)
            tmp = Path(name)
            r = subprocess.run(
                [settings.ffmpeg_exe, "-y", "-loglevel", "error",
                 "-ss", f"{seek_t:.3f}", "-i", str(overlay_video),
                 "-frames:v", "1",
                 "-vf", "scale=1920:1080:force_original_aspect_ratio=increase,"
                        "crop=1920:1080",
                 str(tmp)],
                capture_output=True, text=True, timeout=120,
            )
            if r.returncode != 0 or not tmp.exists() or tmp.stat().st_size < 1024:
                tmp.unlink(missing_ok=True)
                return None
            return tmp
        except Exception as e:
            print(f"  [warn] overlay frame extraction failed: {e}")
            return None

    def _extract_kill_frame(self, video_path: Path) -> Path | None:
        """Frame from the finished POV/overlay video at the densest killfeed
        tick. Tick → seconds via the concat sidecar. No CS2.
        """
        from thumbnail.utils import extract_killfeed_frame

        extra: list[Path] = []
        analysis: Path | None = None
        if self.render_dir:
            extra.extend([
                self.render_dir / "combined.round_offsets.json",
                self.render_dir / f"{self.render_dir.name}.round_offsets.json",
            ])
            analysis_p = self.render_dir / "csdm_analysis.json"
            if analysis_p.is_file():
                analysis = analysis_p
        try:
            return extract_killfeed_frame(
                video_path, self.steam_id,
                demo_path=self.demo_path,
                extra_sidecars=extra,
                analysis_path=analysis,
            )
        except Exception as e:
            print(f"  [warn] kill-frame extraction failed: {e}")
            return None

    def _generate_thumbnail(self, youtube_dir: Path, variant: str, step_num: int = 6) -> None:
        """Generate a 1280x720 thumbnail in ``youtube_dir`` and write the
        corresponding upload_meta.json. ``variant`` is 'raw' (default) or
        'overlay' (adds the W/ UTIL CAMS badge, plus W/ INPUT OVERLAY with
        --keyboard).

        For ``variant='overlay'``, the background is a frame from the finished
        overlay ``video.mp4`` (util-cam PiPs already baked in)
        at the densest POV killfeed tick, mapped via the concat sidecar. No CS2.
        """
        _minimize_cs2()

        youtube_dir.mkdir(parents=True, exist_ok=True)
        thumb = youtube_dir / "thumbnail.jpg"

        if self.is_faceit:
            # FACEIT thumbs are style-01 only (proof_01 HTML via
            # faceit_thumbnail.py). Name + K/D; ELO/map live in the title.
            # Background: kill-moment frame from the finished youtube video.
            faceit_bg: Path | None = None
            pov_vid = youtube_dir / "video.mp4"
            if pov_vid.is_file():
                faceit_bg = self._extract_kill_frame(pov_vid)
            cmd = [
                "cs2archive/faceit/faceit_thumbnail.py", str(self.demo_path),
                "--player", self.player,
                "--map", self.map_name,
                "--variant", variant,
            ]
            if faceit_bg is not None:
                cmd += ["--background", str(faceit_bg)]
            elif pov_vid.is_file():
                cmd += ["--video", str(pov_vid)]
            if self.steam_id:
                cmd += ["--steam-id", self.steam_id]
            if bool(getattr(self.args, "keyboard", True)):
                cmd += ["--keyboard"]
            kd = self._faceit_kd()
            if kd is not None:
                kills, deaths = kd
                cmd += ["--kd", f"{kills}/{deaths}"]
            cmd += ["--output", str(youtube_dir)]
            r = self._run_py(cmd, timeout=900)
            if faceit_bg is not None:
                faceit_bg.unlink(missing_ok=True)
            if r.returncode != 0:
                fail(step_num, "THUMBNAIL_FAILED",
                     f"faceit thumbnail exited {r.returncode} for variant={variant}")
            if not thumb.exists():
                fail(step_num, "THUMBNAIL_MISSING", f"thumbnail not created at {thumb}")
            if thumb.stat().st_size < 1000:
                fail(step_num, "THUMBNAIL_TOO_SMALL", f"thumbnail too small: {thumb.stat().st_size}")
            print(f"  [OK] FACEIT Thumbnail [{variant}]: {thumb.name}")
            self._write_upload_meta(youtube_dir, variant=variant, step_num=step_num)
            return

        bg_override: Path | None = None
        bg_cleanup: Path | None = None
        pov_vid = youtube_dir / "video.mp4"
        if not pov_vid.is_file() and variant == "overlay":
            found = self._find_overlay_video()
            if found is not None:
                pov_vid = found
        if pov_vid.is_file():
            bg_override = self._extract_kill_frame(pov_vid)
            if bg_override is not None:
                print(f"  [bg] kill frame from {pov_vid.name}")
            elif variant == "overlay":
                print(f"  [bg] no sidecar/kill match — mid-video frame")
                bg_override = self._extract_overlay_frame(pov_vid)
            bg_cleanup = bg_override
        else:
            print(f"  [bg] finished video not found — thumbnail needs --background")

        cmd = [
            "-m", "thumbnail",
            self.hltv_url,
            "--player", self.player,
            "--map", self.map_name,
            "--variant", variant,
        ]
        if bg_override is not None:
            cmd += ["--background", str(bg_override)]
        if bool(getattr(self.args, "keyboard", True)):
            cmd += ["--keyboard"]
        if self.steam_id:
            cmd += ["--steam-id", self.steam_id]
        if self.tournament:
            cmd += ["--tournament", self.tournament]
        ewc_logo = _tournament_logo_path(self.tournament, self.hf_root)
        if ewc_logo:
            cmd += ["--tournament-logo", str(ewc_logo)]
        else:
            tlabel = _tournament_label(self.tournament, self.hf_root)
            if tlabel:
                cmd += ["--tournament-label", tlabel]
        cmd += ["--output", str(youtube_dir)]

        r = self._run_py(cmd, timeout=900)
        if r.returncode != 0:
            if bg_cleanup:
                bg_cleanup.unlink(missing_ok=True)
            fail(step_num, "THUMBNAIL_FAILED",
                 f"thumbnail generator exited {r.returncode} for variant={variant}")

        if not thumb.exists():
            if bg_cleanup:
                bg_cleanup.unlink(missing_ok=True)
            fail(step_num, "THUMBNAIL_MISSING", f"thumbnail not created at {thumb}")
        if thumb.stat().st_size < 1000:
            if bg_cleanup:
                bg_cleanup.unlink(missing_ok=True)
            fail(step_num, "THUMBNAIL_TOO_SMALL",
                 f"thumbnail too small: {thumb.stat().st_size} bytes")

        try:
            from PIL import Image
            im = Image.open(thumb)
            if im.size != (1280, 720):
                if bg_cleanup:
                    bg_cleanup.unlink(missing_ok=True)
                fail(step_num, "THUMBNAIL_BAD_SIZE",
                     f"thumbnail dimensions {im.size} != expected 1280x720")
        except ImportError:
            fail(step_num, "THUMBNAIL_PIL_MISSING",
                 "PIL/Pillow not installed — required for thumbnail dimension validation")

        if bg_cleanup:
            try:
                bg_cleanup.unlink(missing_ok=True)
            except OSError:
                pass  # Windows file lock — temp file is small, harmless to leave

        print(f"  [OK] Thumbnail [{variant}]: {thumb.name}")
        self._write_upload_meta(youtube_dir, variant=variant, step_num=step_num)

    def step_thumbnail(self) -> None:
        variant = "raw" if self.skip_overlay else "overlay"
        self._generate_thumbnail(self.youtube_dir, variant=variant, step_num=6)

    # ── Upload meta writer (runs inside thumbnail step) ────────────────

    def _write_upload_meta(
        self,
        youtube_dir: Path,
        variant: str = "raw",
        step_num: int = 5,
    ) -> None:
        """Generate title/desc/tags via generate_title.py and write the
        resulting upload_meta.json into ``youtube_dir``. Pass
        ``variant='overlay'`` to suffix title/desc/tags for the overlay product."""
        video = youtube_dir / "video.mp4"
        thumb = youtube_dir / "thumbnail.jpg"

        titlize_args = [
            "cs2archive/pov/generate_title.py", str(self.ratings_json),
            "--player", self.player,
            "--map", self.map_name,
            "--variant", variant,
        ]
        if self.is_faceit:
            titlize_args = [
                "cs2archive/faceit/faceit_title.py", str(self.demo_path),
                "--player", self.player,
                "--map", self.map_name,
            ]
            if self.steam_id:
                titlize_args += ["--steam-id", self.steam_id]
            elo = self.meta.get("elo")
            opp_elo = self.meta.get("opp_avg_elo")
            if elo is not None and opp_elo is not None:
                titlize_args += ["--elo", str(elo), "--opp-elo", str(opp_elo)]
            mid = self.meta.get("faceit_match_id")
            if mid:
                titlize_args += ["--match-id", str(mid)]
            kd = self._faceit_kd()
            if kd is not None:
                kills, deaths = kd
                titlize_args += ["--kd", f"{kills}/{deaths}"]
            # FACEIT POVs mix in team voice comms when voice is enabled
            # (auto-detected by team-voice volume, or explicit flag).
            if self._voice_enabled():
                titlize_args += ["--voice-comms"]

        # Crosshair + viewmodel + video settings are added to BOTH the HLTV and
        # FACEIT title paths (prosettings-driven "Settings (as rendered)").
        # Prefer the crosshair source render_pov actually used (recorded in
        # crosshair_used.json); fall back to the demo share code.
        xhair_label = self._rendered_crosshair_label()
        if xhair_label:
            titlize_args += ["--crosshair-label", xhair_label]
        else:
            code = self._pov_crosshair_code()
            if code:
                titlize_args += ["--crosshair-code", code]
        for flag, key in (
            ("--viewmodel-fov", "viewmodel_fov"),
            ("--viewmodel-offset-x", "viewmodel_offset_x"),
            ("--viewmodel-offset-y", "viewmodel_offset_y"),
            ("--viewmodel-offset-z", "viewmodel_offset_z"),
            ("--viewmodel-presetpos", "viewmodel_presetpos"),
            ("--resolution", "resolution"),
            ("--aspect-ratio", "aspect_ratio"),
            ("--scaling-mode", "scaling_mode"),
            ("--video-settings-source", "video_settings_source"),
        ):
            val = self.meta.get(key)
            if val is not None and val != "":
                titlize_args += [flag, str(val)]
        if self.tournament and not self.is_faceit:
            titlize_args += ["--tournament", self.tournament]
        if not self.is_faceit and variant == "overlay" \
                and bool(getattr(self.args, "keyboard", True)):
            titlize_args += ["--keyboard"]

        r = self._run_py(titlize_args, capture_output=True, text=True, timeout=15)

        meta = {}
        if r.returncode == 0 and r.stdout.strip():
            try:
                meta = json.loads(r.stdout.strip())
            except json.JSONDecodeError:
                pass

        upload_meta = {
            "title": meta.get("title") or f"{self.player} | {self.map_name}",
            "description": meta.get("description", ""),
            "tags": meta.get("tags", []),
            "video_path": str(video),
            "thumbnail_path": str(thumb) if thumb.exists() else None,
            "privacy": "private",
            "playlist_name": normalize_playlist_name(self.tournament),
            "youtube_id": None,
            "upload_status": "pending",
            "variant": variant,
        }

        meta_path = youtube_dir / "upload_meta.json"
        existing = None
        if meta_path.is_file():
            try:
                existing = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                existing = None
        upload_meta = merge_upload_meta(existing, upload_meta)
        meta_path.write_text(json.dumps(upload_meta, indent=2))
        print(f"  [OK] upload_meta.json written [{variant}]")
        if upload_meta.get("rebuilt_after_upload"):
            # Re-running step 6 rewrites this file. Without the merge above it
            # hard-coded youtube_id=None and the uploader re-uploaded an already
            # published POV (sh1ro Anubis went up twice, 2026-10-25).
            print(f"  [WARN] {youtube_dir.name} was already uploaded as "
                  f"https://youtu.be/{upload_meta['youtube_id']} — the meta keeps "
                  f"that id so this rebuild cannot re-upload it; clear "
                  f"youtube_id to publish the new render.")

    # ── Step 7: Cleanup ────────────────────────────────────────────────

    def step_cleanup(self) -> None:
        removed = []
        if self.render_dir.exists():
            shutil.rmtree(self.render_dir)
            removed.append(str(self.render_dir))
            print(f"  Removed: {self.render_dir.name}")

        state_path = STATE_DIR / f"{self.run_id}.json"
        if state_path.exists():
            state_path.unlink()
            removed.append(f".pipeline/{self.run_id}.json")

        if self.render_dir.exists():
            fail(8, "CLEANUP_RENDER_DIR_FAILED", f"render dir still exists after rmtree: {self.render_dir}")
        if state_path.exists():
            fail(8, "CLEANUP_STATE_FAILED", f"pipeline state file still exists: {state_path}")
        if not removed:
            print("  Nothing to clean up")
        else:
            print(f"  [OK] Removed {len(removed)} item(s)")


def main() -> None:
    parser = argparse.ArgumentParser(description="E2E Pipeline: backlog .md -> render -> thumbnail -> upload")
    parser.add_argument("--backlog", required=True, help="Path to backlog markdown file with BACKLOG_META")
    parser.add_argument("--step", type=int, default=None, choices=range(1, 8),
                        help="Start from step N (1=analyze..7=cleanup). "
                             "Default: auto-resume from last completed step.")
    parser.add_argument("--until", type=int, default=None, choices=range(1, 8),
                        help="Stop after step N (default: 6 = thumbnail, before cleanup)")
    parser.add_argument(
        "--raw-only",
        action="store_true",
        dest="raw_only",
        help="Produce only the raw variant (no overlay).",
    )
    parser.add_argument(
        "--overlay-only",
        action="store_true",
        help="Deprecated no-op: overlay-only is the default.",
    )
    parser.add_argument(
        "--width",
        type=int,
        default=None,
        help="HLAE + concat export width (default: player capture width, concat 2560).",
    )
    parser.add_argument(
        "--height",
        type=int,
        default=None,
        help="HLAE + concat export height (default: player capture height, concat 1440).",
    )
    parser.add_argument(
        "--batches",
        type=int,
        default=1,
        help="Number of render batches (default: 1). Rounds are divided equally across batches "
             "and rendered in N separate CSDM calls. Each call launches a fresh CS2 (HLAE hook), "
             "so keep 1 to minimize the flaky vanilla-viewer hook failure.",
    )
    parser.add_argument(
        "--hook-timeout",
        type=float,
        default=150.0,
        help="Seconds to wait for a new >=1 MB sequence file before declaring a failed HLAE "
             "hook (default: 150). The vanilla-viewer failure produces nothing.",
    )
    parser.add_argument(
        "--screen",
        choices=("keep", "off"),
        default="keep",
        help="keep (default): leave the display alone. off: hold the display dark "
             "for the whole run (Windows DPMS, re-asserted every "
             "--screen-interval seconds, restored at the end). DDC standby is "
             "deliberately NOT used — it wedges this panel's DDC channel.",
    )
    parser.add_argument(
        "--screen-interval",
        type=float,
        default=15.0,
        help="Seconds between display-off re-assertions (default 15).",
    )
    parser.add_argument(
        "--resource-log",
        dest="resource_log",
        action="store_true",
        default=True,
        help="Record GPU/CPU/RAM/disk/top-process samples for the whole run into "
             "renders/<pov>/resource_log.jsonl plus resource_summary.json "
             "(throttle reasons, peaks, busiest processes). Default: on.",
    )
    parser.add_argument(
        "--no-resource-log",
        dest="resource_log",
        action="store_false",
        help="Disable the per-render resource recording.",
    )
    parser.add_argument(
        "--resource-interval",
        type=float,
        default=5.0,
        help="Seconds between resource samples (default: 5). GPU/CPU samples are "
             "~2 ms via NVML; the expensive part is the process scan.",
    )
    parser.add_argument(
        "--resource-process-interval",
        type=float,
        default=60.0,
        help="Seconds between process scans (default: 60). A full scan opens a "
             "handle per process (~1.3 s with 370 processes), so it runs on a "
             "slower cadence than the other metrics.",
    )
    parser.add_argument(
        "--hook-retries",
        type=int,
        default=2,
        help="Times to kill + relaunch a batch when the HLAE hook fails to engage "
             "(default: 2). 0 disables hook detection.",
    )
    parser.add_argument(
        "--overlay-batches",
        type=int,
        default=10,
        help="Rounds per overlay batch (default: 10). Splits overlay ffmpeg "
             "composite into per-batch segments for ~2-3x speedup and crash "
             "resume. Set 0 for single-pass (original behavior).",
    )
    parser.add_argument(
        "--keyboard",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Overlay real-time keyboard/mouse input sprites in step 4 "
             "(default: on — util-cam PiPs plus input overlay; --no-keyboard "
             "for PiPs only).",
    )
    parser.add_argument(
        "--overlay-style",
        default=None,
        help="Button preset for --keyboard: classic, broadcast, ghost, or auto "
             "(default: auto picks by map contrast — amber on Nuke, ghost-cyan "
             "on warm sand maps). Passing it explicitly re-renders the overlay.",
    )
    parser.add_argument(
        "--overlay-anim",
        default="instant",
        choices=("instant", "decay", "soft"),
        help="Press animation for --keyboard (default: instant cut; decay/soft "
             "add a short release tail). Non-default forces overlay re-render.",
    )
    parser.add_argument(
        "--straightforward-filter",
        dest="straightforward_filter",
        action="store_true",
        default=False,
        help="Re-enable the straightforward-toss gate in step 4 (only lineup "
             "throws get PiPs). Default off — every throw counts as a lineup "
             "while the gate is fragile.",
    )
    parser.add_argument(
        "--no-straightforward-filter",
        dest="straightforward_filter",
        action="store_false",
        help="Deprecated alias for the default (gate off).",
    )
    parser.add_argument(
        "--no-hook",
        action="store_true",
        default=False,
        help="Skip the hook cold open in step 5 (no highlight prepended to "
             "the video).",
    )
    parser.add_argument(
        "--hook-tiers",
        default=None,
        help="Qualifying hook tiers, best first (default: the builder's list, "
             "clutch/5k/punch-up/4k/punch-up-single/insta/duel/clutch-attempt/"
             "opener/trade).",
    )
    parser.add_argument(
        "--hook-max-moments",
        type=int,
        default=8,
        help="Most moments a hook may use (default: 8).",
    )
    parser.add_argument(
        "--hook-max-seconds",
        type=float,
        default=60.0,
        help="Hook footage budget in seconds (default: 60). Weakest moments "
             "are dropped to fit.",
    )
    parser.add_argument(
        "--hook-min-seconds",
        type=float,
        default=10.0,
        help="Minimum planned hook footage in seconds (default: 10). The "
             "builder accumulates best-first until the hook reaches this — "
             "the minimum segments to fill it. Short of the bar, no hook "
             "ships at all.",
    )
    parser.add_argument(
        "--hook-min-round",
        type=int,
        default=2,
        help="Earliest round a hook may use (default: 2). Round 1 sits ~30s into "
             "the finished video, so replaying it as a cold open is wasted.",
    )
    parser.add_argument(
        "--hook-fade",
        type=float,
        default=0.5,
        help="Dip-to-black duration in seconds between the hook cold open and "
             "the intro (baked as a fade-out at the hook tail plus a fade-in "
             "at the intro head; hook moments themselves join with jump cuts). "
             "(default: 0.5).",
    )
    parser.add_argument(
        "--enable-voice-comms",
        action="store_true",
        default=False,
        help="Enable POV-team voice comms and the Swift speaker HUD "
             "(native in-game rows, baked into the captured frames).",
    )
    parser.add_argument(
        "--no-upload",
        dest="auto_upload",
        action="store_false",
        default=True,
        help="Do not spawn upload_pending.py after step 6. Default ON: the "
             "finished video is handed to a resumable YouTube upload in a new "
             "console (the listener passes this flag — it owns the spawn so it "
             "can charge its daily-slot ledger).",
    )
    parser.add_argument(
        "--voice-indicators", choices=("swift", "off"), default="swift",
        help="Speaker display when voice comms are enabled (default: swift, native HUD). "
             "Use off to capture without the speaker HUD.",
    )
    parser.add_argument(
        "--skip-failed-rounds",
        action="store_true",
        default=False,
        help="[DANGER] Skip round batches that fail during rendering instead of aborting. "
             "NEVER set by default. Only use when a specific demo file is corrupted/incompatible "
             "and CS2 crashes on certain rounds. Silently drops failed batches, producing "
             "incomplete POV videos. Set per-invocation for problematic demos only. "
             "See AGENTS.md for details.",
    )
    parser.add_argument(
        "--keep-intermediates",
        dest="keep_intermediates",
        action="store_true",
        default=False,
        help="Keep renders/ intermediates (default: kept until upload_pending.py "
             "purges renders/pov-* after every variant is uploaded; per-round "
             "clips + native source are still freed after overlay unless this "
             "is passed).",
    )
    parser.add_argument(
        "--cleanup",
        dest="no_cleanup",
        action="store_false",
        default=True,
        help="Run step 7 cleanup (delete renders/ + state file). "
             "Default: cleanup OFF (renders/ + pipeline state kept for "
             "re-runs). Pass --cleanup to opt in.",
    )
    args = parser.parse_args()

    meta = _parse_backlog(args.backlog)
    print(f"{'='*60}")
    print(f"  CS2Archive Pipeline")
    print(f"  Player: {meta.get('player', '?')} | Map: {meta.get('map', '?')}")
    print(f"  Demo:   {meta.get('demo_path', '(unknown)')}")
    print(f"  Step:   {args.step}" + (f" -> {args.until}" if args.until else f" -> 6 (thumbnail; upload handled by upload_pending.py)"))
    print(f"{'='*60}")

    Pipeline(args).run()


if __name__ == "__main__":
    main()
