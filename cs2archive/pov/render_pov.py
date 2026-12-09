from __future__ import annotations

import argparse
from contextlib import contextmanager, nullcontext
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parents[2]

from cs2archive.cs2_minimizer import CS2Park
from cs2archive.config import settings, apply_runtime_env
from cs2archive.csdm_segments import linux_video, sequence, tick_range_config
from cs2archive.render.hook_aware import (
    kill_stale_processes as _kill_stale_processes,
    prepare_steam_hlae as _prepare_steam_hlae,
)
from cs2archive.pov.round_windows import (
    load_voided_rounds,
    plan_round_windows,
    write_voided_rounds,
)
from cs2archive.pov.verify_pov import death_ticks_by_round, verify_round_clip

apply_runtime_env()

CSDM = settings.csdm_cmd
FFMPEG_PATH = settings.ffmpeg_exe
GAME_CFG = Path(settings.cs2_cfg_dir)
CFG_BACKUP_DIR = Path(settings.cs2util_root) / "cs2_config_backup"

# Source-of-truth personal cfgs live OUTSIDE Steam folder (Steam flags them).
# Render writes to GAME_CFG/autoexec.cfg during rendering; finally restores from backup.
AUTOEXEC_RENDER = GAME_CFG / "autoexec_render.cfg"  # pre-render render-crosshair template
AUTOEXEC_PERSONAL = CFG_BACKUP_DIR / "autoexec_personal.cfg"
AUTOEXEC_PERSONAL_BACKUP = CFG_BACKUP_DIR / "autoexec_personal_backup.cfg"
AUTOEXEC_MAIN = GAME_CFG / "autoexec.cfg"  # active cfg CS2 reads on startup
RENDER_CROSSHAIR_CFG = GAME_CFG / "render_crosshair.cfg"

HF_REPO_DEFAULT = "cs2povarchive/cs2-demos"
HF_CACHE_DIR = Path(settings.hf_home)


def _ensure_demo(demo_path_str: str, hf_root: str = "",
                 hf_repo: str = HF_REPO_DEFAULT,
                 match_slug: str | None = None,
                 match_id: str = "") -> str:
    """Return resolved demo path, downloading from HuggingFace if missing locally.

    match_slug: remote folder name on HF. Derives from parent folder if omitted.
    match_id:   HLTV match ID, prefixed to slug for HF remote path (e.g. "2395002").
    """
    path = Path(demo_path_str)
    if path.exists():
        return str(path.resolve())

    if not hf_root:
        print(f"[ERROR] Demo not found: {path}")
        print(f"[HINT]  Use --hf-root <root> (e.g. iem_cologne_major_2026) to auto-download from HF.")
        sys.exit(1)

    slug = match_slug if match_slug else path.parent.name
    folder = f"{match_id}-{slug}" if match_id else slug
    dem_filename = path.name
    hf_remote = f"{hf_root}/{folder}/{dem_filename}"
    path.parent.mkdir(parents=True, exist_ok=True)

    print(f"  [HF] Demo not found locally. Downloading from {hf_repo}...")
    print(f"       hf://{hf_repo}/{hf_remote}")
    print(f"       cache: {HF_CACHE_DIR / 'hub'}")
    try:
        from huggingface_hub import hf_hub_download
        cached = hf_hub_download(
            repo_id=hf_repo,
            filename=hf_remote,
            repo_type="dataset",
        )
        shutil.copy2(cached, path)
    except Exception as e:
        print(f"[ERROR] HF download failed: {e}")
        sys.exit(1)

    if not path.exists():
        print(f"[ERROR] Download said success but file not found: {path}")
        sys.exit(1)

    mb = path.stat().st_size / 1024 / 1024
    print(f"  [OK] Demo downloaded ({mb:.0f} MB): {path}")
    return str(path.resolve())


if os.name == "nt":
    _VIDEO_CODEC = "h264_nvenc"
    _VIDEO_OUTPUT = "-cq 10 -preset p5 -maxrate 200M -bufsize 400M -profile:v high -pix_fmt yuv420p -level 5.1"
    _RECORDING_SYSTEM = "HLAE"
else:
    # Linux CSDM drives native CS2 with startmovie + FFmpeg; HLAE is Windows-only.
    _VIDEO_CODEC, _VIDEO_OUTPUT = linux_video()
    _RECORDING_SYSTEM = "CS"

BASE_FLAGS = [
    "--mode", "player",
    "--perspective", "player",
    "--no-show-x-ray",
    "--no-show-only-death-notices",
    "--show-assists",
    "--record-audio",
    # CSDM's CS2 voice setting controls playback masks, not speaker HUD state.
    # Swift's display-only HUD is mounted separately when requested.
    "--player-voices",
    # NOTE: --concatenate-sequences intentionally omitted. Without it CSDM
    # emits one sequence-{i}-tick-{A}-to-{B}.mp4 per round. We keep those files
    # so concat_rounds.py can read the real per-round tick spans and write
    # per_round_ticks (required for a synced overlay). The batch file is no
    # longer produced by CSDM; concat consumes the round-* files directly.
    "--ffmpeg-executable-path", FFMPEG_PATH,
    "--ffmpeg-video-codec", _VIDEO_CODEC,
    "--ffmpeg-video-container", "mp4",
    "--ffmpeg-crf", "10",
    f"--ffmpeg-output-parameters={_VIDEO_OUTPUT}",
    "--recording-system", _RECORDING_SYSTEM,
    "--close-game-after-recording",
]

# CSDM per-round sequence output (no --concatenate-sequences) and our renamed
# per-round file (round number encoded, unique + deterministic for resume).
_SEQ_RENDER_RE = re.compile(r"^sequence-(\d+)-tick-(\d+)-to-(\d+)\.mp4$")
_ROUND_RENDER_RE = re.compile(r"^round-(\d+)-tick-(\d+)-to-(\d+)\.mp4$")


def _copy_and_verify(src: Path, dst: Path) -> bool:
    """Copy src -> dst, then delete src only if dst exists and size matches."""
    if not src.exists():
        return False
    src_size = src.stat().st_size
    try:
        shutil.copy2(str(src), str(dst))
    except OSError:
        return False
    if not dst.exists():
        return False
    if dst.stat().st_size != src_size:
        try:
            dst.unlink()
        except OSError:
            pass
        return False
    try:
        if src.is_dir():
            shutil.rmtree(src, ignore_errors=True)
        else:
            src.unlink()
    except OSError:
        pass
    return True


def _seq_num(p: Path) -> int:
    """Numeric sequence index for a CSDM old-format sequence file.

    NEVER sort these lexicographically: 'sequence-10-...' < 'sequence-2-...'.
    Lexicographic fallback pairing silently mislabels rounds 2-9 with
    rounds 10+ content after any crash-resume (seen 2026-09-07, m3 ancient).
    """
    m = _SEQ_RENDER_RE.match(p.name)
    return int(m.group(1)) if m else 10 ** 9


def _spans_overlap(a0: int, a1: int, b0: int, b1: int) -> int:
    """Length of tick overlap between spans [a0, a1] and [b0, b1]."""
    try:
        return max(0, min(int(a1), int(b1)) - max(int(a0), int(b0)))
    except (TypeError, ValueError):
        return 0


def rendered_rounds(output_dir: Path) -> set[int]:
    """Round numbers with a usable (>=1 MB) round-*.mp4 clip.

    Undersized files (crashed encodes) and non-matching names are ignored
    so resume re-renders them instead of treating them as done.
    """
    done: set[int] = set()
    for p in output_dir.glob("round-*-tick-*-to-*.mp4"):
        m = _ROUND_RENDER_RE.match(p.name)
        if not m:
            continue
        try:
            if p.stat().st_size >= 1_048_576:
                done.add(int(m.group(1)))
        except OSError:
            continue
    return done


def _clear_stale_sequences(output_dir: Path) -> int:
    """Delete crash-debris sequence outputs before a (re-)render.

    Successful outputs are renamed to round-*.mp4 immediately after each
    batch, so anything still named sequence-*/sequence-*.mp4 is debris from
    a dead attempt. Left in place it collides with the next run's positional
    mapping (seq_num -> global_rounds[seq_num-1]) and can silently mislabel
    rounds. Returns the number of entries removed.
    """
    removed = 0
    for p in sorted(output_dir.glob("*-sequence")):
        if p.is_dir():
            shutil.rmtree(p, ignore_errors=True)
            removed += 1
    for p in sorted(output_dir.glob("sequence-*-tick-*-to-*.mp4")):
        try:
            p.unlink()
            removed += 1
        except OSError:
            pass
    if removed:
        print(f"  [resume] cleared {removed} stale sequence output(s)")
    return removed


def _rename_sequence_files(output_dir: Path, global_rounds: list[int],
                           tick_overrides: dict[int, tuple[int, int]] | None = None) -> set[int]:
    """Rename per-round CSDM outputs to round-{global:03d}-tick-{A}-to-{B}.mp4.

    Handles two CSDM output formats:
      Old (pre-3.20): sequence-{i}-tick-{A}-to-{B}.mp4 files in output_dir root.
      New (3.20+):    N-sequence/video.mp4 directories (tick info from analysis JSON).

    Returns the set of global round numbers successfully renamed. Best-effort
    salvage on partial success — when csdm emitted fewer outputs than requested
    (e.g. round 1 crashed but 2-7 rendered), surviving outputs are matched to
    rounds via tick spans in csdm_analysis.json (positional fallback if no
    analysis), and only unmapped rounds are left un-renamed. Won't sys.exit."""
    salvaged: set[int] = set()

    # Load tick map from analysis JSON
    analysis_path = output_dir / "csdm_analysis.json"
    tick_map: dict[int, tuple[int, int]] = {}
    if analysis_path.exists():
        try:
            data = json.loads(analysis_path.read_text(encoding="utf-8"))
            for r in data.get("rounds", []):
                rn = r.get("number")
                if rn is not None:
                    tick_map[rn] = (r.get("startTick", 0), r.get("endTick", 0))
        except Exception:
            pass
    if tick_overrides:
        tick_map.update(tick_overrides)

    # --- Old format: sequence-{i}-tick-{A}-to-{B}.mp4 ---
    seqs = sorted(
        (p for p in output_dir.glob("sequence-*-tick-*-to-*.mp4")),
        key=lambda p: int(_SEQ_RENDER_RE.match(p.name).group(1)),
    )
    if not seqs:
        # Linux CSDM drops each sequence into a video-id subfolder:
        # <uuid>/sequence-1-tick-A-to-B.mp4. Hoist those into the render root
        # so the same round-naming/tick-matching path works on both platforms.
        nested = sorted(
            (p for p in output_dir.rglob("sequence-*-tick-*-to-*.mp4")
             if p.parent != output_dir),
            key=_seq_num,
        )
        for src in nested:
            dst = output_dir / src.name
            if not dst.exists():
                try:
                    shutil.copy2(str(src), str(dst))
                except OSError:
                    pass
        seqs = sorted(
            (p for p in output_dir.glob("sequence-*-tick-*-to-*.mp4")),
            key=lambda p: int(_SEQ_RENDER_RE.match(p.name).group(1)),
        )
    if seqs:
        if len(seqs) == len(global_rounds):
            for i, p in enumerate(seqs):
                m = _SEQ_RENDER_RE.match(p.name)
                gr = global_rounds[i]
                dst = output_dir / f"round-{gr:03d}-tick-{m.group(2)}-to-{m.group(3)}.mp4"
                if _copy_and_verify(p, dst):
                    salvaged.add(gr)
            return salvaged

        # Partial match: fewer seq files than rounds. Map by tick overlap
        # against analysis spans. Exact-start match alone is too brittle:
        # CSDM native windows start at freeze-128, not analysis startTick,
        # so a total miss used to fall through to lexicographic pairing
        # ('sequence-10' < 'sequence-2') and silently scramble rounds.
        span_by_rn: dict[int, tuple[int, int]] = {
            rn: (a, b) for rn, (a, b) in tick_map.items()
            if rn in set(global_rounds) and a is not None and b is not None
            and int(b) > int(a)
        }
        tick_start_to_rn: dict[int, int] = {
            int(a): rn for rn, (a, _b) in span_by_rn.items()
        }
        ordered_seqs = sorted(seqs, key=_seq_num)
        pending: list[Path] = []
        for seq in ordered_seqs:
            m = _SEQ_RENDER_RE.match(seq.name)
            tick_s = int(m.group(2))
            rn = tick_start_to_rn.get(tick_s)
            if rn is not None and rn in set(global_rounds) \
                    and rn not in salvaged:
                dst = output_dir / \
                    f"round-{rn:03d}-tick-{m.group(2)}-to-{m.group(3)}.mp4"
                if _copy_and_verify(seq, dst):
                    salvaged.add(rn)
                continue
            pending.append(seq)
        # Overlap match: each surviving seq belongs to the requested round
        # whose analysis span it overlaps most (CSDM windows sit inside).
        unmatched: list[Path] = []
        for seq in pending:
            m = _SEQ_RENDER_RE.match(seq.name)
            a, b = int(m.group(2)), int(m.group(3))
            best_rn, best_ov = None, 0
            for rn in sorted(set(global_rounds) - salvaged):
                sa, sb = span_by_rn.get(rn, (0, 0))
                ov = _spans_overlap(a, b, int(sa), int(sb))
                if ov > best_ov:
                    best_rn, best_ov = rn, ov
            if best_rn is not None:
                dst = output_dir / \
                    f"round-{best_rn:03d}-tick-{m.group(2)}-to-{m.group(3)}.mp4"
                if _copy_and_verify(seq, dst):
                    salvaged.add(best_rn)
                    continue
            unmatched.append(seq)
        # Last resort: positional pairing in NUMERIC (never lexicographic)
        # order, and say so loudly.
        unmapped_gr = sorted(set(global_rounds) - salvaged)
        for seq, gr in zip(sorted(unmatched, key=_seq_num),
                            unmapped_gr):
            m = _SEQ_RENDER_RE.match(seq.name)
            a, b = m.group(2), m.group(3)
            print(f"  [WARN] tick-unmatched {seq.name} -> round {gr} "
                  f"(positional guess, VERIFY)")
            dst = output_dir / f"round-{gr:03d}-tick-{a}-to-{b}.mp4"
            if _copy_and_verify(seq, dst):
                salvaged.add(gr)
        return salvaged

    # --- New format (CSDM 3.20+): N-sequence/video.mp4 ---
    seq_dirs = sorted(
        (p for p in output_dir.glob("*-sequence") if p.is_dir()),
        key=lambda p: int(p.name.split("-")[0]),
    )
    if not seq_dirs:
        print(f"  [WARN] No sequence outputs found for batch {global_rounds}")
        return salvaged

    # CSDM numbers sequence dirs from 1 within each batch, starting at the first
    # round it was asked to render. seq_num → global_rounds[seq_num - 1].

    for seq_dir in seq_dirs:
        video = seq_dir / "video.mp4"
        if not video.exists():
            print(f"  [WARN] {video} not found in {seq_dir.name}")
            continue
        seq_num = int(seq_dir.name.split("-")[0])
        gr = global_rounds[seq_num - 1] if seq_num - 1 < len(global_rounds) else None
        if gr is None:
            continue
        a, b = tick_map.get(gr, (0, 0))
        dst = output_dir / f"round-{gr:03d}-tick-{a}-to-{b}.mp4"
        if _copy_and_verify(video, dst):
            salvaged.add(gr)

    return salvaged


def resolve_output_dir(output: str | None, first_demo_path: str, steam_id: str) -> Path:
    if output:
        path = Path(output)
    else:
        stem = Path(first_demo_path).stem.replace("-p1", "").replace(".dem", "")
        path = _PROJECT_ROOT / "renders" / f"pov-{stem}_{steam_id}"
    return path.resolve()


def abs_cfg_path() -> Path:
    return (_PROJECT_ROOT / "assets" / "cs2_pov.cfg").resolve()


def _load_analysis(output_dir: Path, demo_path: str | None = None) -> dict:
    p = output_dir / "csdm_analysis.json"
    if p.exists():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if data.get("rounds"):
                return data
        except (OSError, json.JSONDecodeError):
            pass
    if not demo_path:
        return {}
    with tempfile.TemporaryDirectory() as tmp:
        cmd = [CSDM, "json", demo_path, "--output-folder", tmp]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        err = (r.stderr or "") + (r.stdout or "")
        if "unknown demo source" in err.lower():
            cmd += ["--source", "challengermode"]
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        jf = list(Path(tmp).glob("*.json"))
        if not jf:
            return {}
        data = json.loads(jf[0].read_text(encoding="utf-8"))
        p.write_text(json.dumps(data), encoding="utf-8")
        return data


def _cfg_without_comments() -> str:
    lines = []
    for line in abs_cfg_path().read_text(encoding="utf-8").splitlines():
        stripped = line.split("//", 1)[0].strip()
        if stripped:
            lines.append(stripped)
    return "\n".join(lines) + "\n"


def hud_sequence_cfg(hud_lines: list[str], player_cvars: list[str] | None = None,
                     rename_map: dict[str, str] | None = None) -> str:
    """Sequence cfg for every POV-based renderer (POV, hook, shorts, highlights).

    ONE cfg system: the shared base (`assets/cs2_pov.cfg`, which carries
    `cl_show_observer_crosshair 0`) + the player's cvars inlined last so they win.
    A renderer may only prepend its own HUD delta. Hand-rolled cfgs (hook, shorts,
    highlights) skipped the base, so CS2 drew the observer crosshair during demo
    playback and those renders showed a crosshair the POV render did not.
    """
    pov_cfg = _sequence_cfg(player_cvars, rename_map).rstrip("\n")
    return "\n".join([*hud_lines, pov_cfg]) + "\n"


def _sequence_cfg(player_cvars: list[str] | None = None,
                  rename_map: dict[str, str] | None = None,
                  voice_hud: bool = False) -> str:
    """POV base cfg + inlined player crosshair/viewmodel (last wins).

    CSDM runs the sequence ``cfg`` string as console commands. Nested
    ``exec render_crosshair`` is unreliable there — hooks already inline
    cvars for that reason. Player cvars must be literal lines at the end.
    mirv_replace_name overrides ride the same exec (proven in the hook
    path): launch-time autoexec alone does not apply them, the per-round
    sequence cfg does.
    """
    base = _cfg_without_comments()
    skip = (
        "cl_crosshairstyle ", "cl_crosshaircolor ", "cl_crosshairsize ",
        "cl_crosshairthickness ", "cl_crosshairgap ", "cl_crosshairdot ",
        "cl_crosshair_drawoutline ", "cl_crosshair_outlinethickness ",
        "cl_crosshair_length ", "cl_crosshair_thickness ",
        "cl_crosshaircolor_r ", "cl_crosshaircolor_g ", "cl_crosshaircolor_b ",
        "cl_crosshaircolor_a ", "cl_crosshairalpha ", "cl_crosshairusealpha ",
        "cl_crosshair_recoil ", "cl_crosshair_t ",
        "cl_crosshairgap_useweaponvalue ", "cl_fixedcrosshairgap ",
        "cl_crosshair_sniper_width ", "cl_crosshair_dynamic_",
        "exec render_crosshair",
        "viewmodel_fov ", "viewmodel_offset_", "viewmodel_presetpos ",
        "hud_scaling ",
    )
    lines = [
        ln for ln in base.splitlines()
        if ln and not any(ln.startswith(p) for p in skip)
    ]
    if voice_hud:
        # hidehud 128 is HIDEHUD_DEMO: it hides the CSGOHudDemoController
        # subtree, and Swift's speaker rows are mounted INSIDE that panel —
        # with the bit set the HUD captures without a single speaker row.
        # Chat stays hidden via the rest of CHAT_HIDE_CFG
        # (screenmessage_show 0 / cl_showtextmsg 0 /
        # cl_screenmessage_notifytime 0), which are separate subsystems.
        lines = [ln for ln in lines
                 if ln.strip() not in ("hidehud 128", "mirv_cvar_hack hidehud 128")]
        # DemoControllerHidden: the native demo UI (seek bar, settings, the
        # interactive Swift DEMO VOICE dock + its toggle) is CSS-gated on the
        # controller state, while Swift's speaking rows are not — so this one
        # cvar is what makes a render show ONLY the speaker rows.
        lines.append("demo_ui_mode 0")
    for cv in player_cvars or []:
        cv = (cv or "").strip()
        if cv:
            lines.append(cv)
    for rl in rename_cfg_lines(rename_map):
        rl = (rl or "").strip()
        if rl:
            lines.append(rl)
    return "\n".join(lines) + "\n"


def _pov_ffmpeg_settings() -> dict:
    """CSDM ffmpeg settings for the trimmed-round config file.

    Same codec + output parameters as ``BASE_FLAGS``: a config-file render must
    not fall back to the Windows NVENC flags on a VAAPI host (``-cq``/``-profile:v``
    are not encoder options there). ``constantRateFactor`` is carried for schema
    parity only — CSDM does not emit ``-crf`` from it; ``outputParameters`` is the
    whole rate control.
    """
    return {
        "constantRateFactor": 10,
        "videoContainer": "mp4",
        "videoCodec": _VIDEO_CODEC,
        "audioCodec": "aac",
        "audioBitrate": 256,
        "inputParameters": "",
        # p5 not p7: mezzanine never ships (final overlay export re-encodes at
        # p7 CQ15). Preset sets NVENC speed, CQ sets quality — p5 is faster
        # for identical input frames at this bitrate.
        "outputParameters": _VIDEO_OUTPUT,
        "customLocationEnabled": True,
        "customExecutableLocation": FFMPEG_PATH,
    }


@contextmanager
def _streamed_capture(output_dir: Path, cfg_path: Path | None, args):
    """Encode CS2's frames while the capture runs instead of after it.

    Two backends, same contract (``start()`` before CSDM, ``stop()`` after):

    ``framecap`` (default on Linux) takes the frame CS2 just rendered, in the
    game process, and pipes it into ffmpeg — HLAE ``mirv_streams``' behaviour.
    startmovie still runs because it delimits sequences and writes the audio
    WAV, but its TGA frame writes are redirected to /dev/null by an LD_PRELOAD
    shim, so nothing lands on a disk at all. ``CS2ARCHIVE_NO_FRAMECAP=1`` falls
    back to the older TGA drainer.

    The TGA drainer reads startmovie's uncompressed frames out of tmpfs and
    deletes each one as ffmpeg takes it; it needs the staging space because
    CSDM otherwise keeps every TGA until batch end (40 fps capture to tmpfs is
    fine for one round, but it would overflow 32 GB for a whole match).
    """
    cap = None
    restore_env: dict[str, str | None] = {}
    # --config-file renders already know their windows; CLI --event rounds
    # gets them from the .cs2archive-sequences.json CSDM publishes.
    sequences = None
    if cfg_path is not None:
        sequences = json.loads(cfg_path.read_text(encoding="utf-8"))["sequences"]

    from cs2archive.render import framecap

    # The shim is preloaded into every launch by the render launcher and goes
    # inert only when no config exists. A config left by a killed framecap run
    # would send this launch's TGAs to /dev/null while the drainer waits forever,
    # so it is cleared for any render that is not itself using framecap.
    if not framecap.enabled():
        stale = framecap.clear_stale_conf(GAME_CFG.parent)
        if stale:
            print(f"  [capture] removed stale frame-capture config "
                  f"({', '.join(p.name for p in stale)}) — a previous run was "
                  f"killed after arming it", flush=True)

    if framecap.enabled():
        cap = framecap.FrameCapture(
            output_dir,
            sequences,
            fps=args.framerate,
            width=args.width,
            height=args.height,
            csgo=GAME_CFG.parent,
            capture_root=GAME_CFG.parent / "csdm" / "movie",
        )
        # CSDM spawns the game with {...process.env}, so the layer/fifo/shim
        # wiring rides the environment of this render process.
        for key, value in cap.env(GAME_CFG.parent).items():
            restore_env[key] = os.environ.get(key)
            os.environ[key] = value
    elif os.name != "nt" and not os.environ.get("CS2ARCHIVE_NO_STREAM_ENCODE"):
        from cs2archive.render.stream_encoder import StreamCapture

        cap = StreamCapture(
            output_dir,
            sequences,
            fps=args.framerate,
            width=args.width,
            height=args.height,
            capture_root=GAME_CFG.parent / "csdm" / "movie",
        )
    if cap is not None:
        cap.start()
    try:
        yield
    finally:
        try:
            if cap is not None:
                cap.stop()
        finally:
            for key, value in restore_env.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value


def _render_trimmed_windows(
    demo_path: str,
    output_dir: Path,
    steam_id: str,
    items: list[tuple[int, object]],
    args,
) -> None:
    """Record trimmed round tick windows via CSDM --config-file (not --event rounds)."""
    cfg_text = _sequence_cfg(getattr(args, "player_cvars", None),
                             getattr(args, "rename_map", None),
                             voice_hud=getattr(args, "voice_indicators", "off") == "swift")
    sequences = []
    global_rounds = []
    overrides: dict[int, tuple[int, int]] = {}
    for i, (gr, window) in enumerate(items, start=1):
        sequences.append(sequence(
            i, window.start_tick, window.end_tick, steam_id, cfg_text,
            player_voices=True,
        ))
        global_rounds.append(gr)
        overrides[gr] = (window.start_tick, window.end_tick)
        print(f"  [trim] round {gr}: ticks {window.start_tick}-{window.end_tick} "
              f"({window.reason})")
    payload = tick_range_config(
        Path(demo_path), output_dir, sequences,
        width=args.width, height=args.height, framerate=args.framerate,
        ffmpeg_settings=_pov_ffmpeg_settings(),
    )
    cfg_path = output_dir / "_trimmed_rounds.json"
    cfg_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    cmd = [CSDM, "video", "--config-file", str(cfg_path)]
    with _voice_hud_session(demo_path, output_dir, steam_id, args), \
            _streamed_capture(output_dir, cfg_path, args):
        run_csdm(cmd, f"trimmed rounds {global_rounds[0]}-{global_rounds[-1]}",
                 expected=None,
                 hook_timeout=args.hook_timeout,
                 hook_retries=args.hook_retries,
                 output_dir=output_dir)
    _rename_sequence_files(output_dir, global_rounds, tick_overrides=overrides)


_DEMO_NAMES_CACHE: dict[str, dict[str, str]] = {}


def _demo_player_names(demo_path: str) -> dict[str, str]:
    """{steamid: demo-recorded name} via demoparser2 (no game needed).

    Swift speaker rows must never depend on the client's runtime name
    resolution (which can return live/mangled strings); the demo file is
    the deterministic source of truth. Cached per path: player info is
    global to the demo, so one parse covers split parts too.
    """
    key = str(Path(demo_path).resolve())
    if key not in _DEMO_NAMES_CACHE:
        out: dict[str, str] = {}
        try:
            import demoparser2 as dp
            info = dp.DemoParser(key).parse_player_info()
            for _, row in info.iterrows():
                sid = str(row.get("steamid", "")).strip()
                nm = str(row.get("name", "")).strip()
                if sid and nm:
                    out[sid] = nm
        except Exception as e:
            # Rename map drives the in-HUD name AND the hooks' crosshair/nick
            # canon: an empty map renders the raw demo nick (or nothing) and the
            # video silently ships with a wrong name. Fail instead.
            print(f"[PIPELINE_ERROR] {{\"error\": true, \"step\": 2, "
                  f"\"step_name\": \"render\", \"code\": "
                  f"\"RENDER_DEMO_NAMES_UNAVAILABLE\", \"message\": "
                  f"\"demo name lookup failed ({str(e).replace(chr(34), chr(39))}); "
                  "the POV would render without a verified player name\"}")
            sys.exit(1)
        _DEMO_NAMES_CACHE[key] = out
    return _DEMO_NAMES_CACHE[key]


def _merge_voice_names(rename_map: dict[str, str] | None,
                       demo_names: dict[str, str]) -> dict[str, str]:
    """Canonical pro names win; everyone else keeps the demo-recorded name."""
    merged = {sid: nm for sid, nm in demo_names.items() if nm}
    for sid, name in (rename_map or {}).items():
        if name:
            merged[str(sid)] = name
    return merged


def _voice_hud_session(demo_path: str, output_dir: Path, steam_id: str, args):
    style = getattr(args, "voice_indicators", "off")
    if style != "swift":
        return nullcontext()
    from cs2archive.overlay.swift_demoui import prepare, mounted_hud
    rename = json.loads(args.rename) if getattr(args, "rename", "") else {}
    names = _merge_voice_names(rename, _demo_player_names(demo_path))
    # native=True: the in-game HUD restyle — the shipped look the user
    # asked for (pipeline --voice-indicators help documents "native HUD").
    menu, session = prepare(Path(demo_path), steam_id, output_dir, names, native=True)
    return mounted_hud(GAME_CFG.parent, menu, session)


def _render_event_rounds_cli(demo_part: str, output_dir: Path, steam_id: str,
                             missing_local: list[int], missing_global: list[int],
                             args) -> None:
    """One CLI --event rounds attempt. Raises SystemExit via run_csdm on failure."""
    seq_cfg = output_dir / "pov_sequence.cfg"
    seq_cfg.write_text(_sequence_cfg(getattr(args, "player_cvars", None),
                                       getattr(args, "rename_map", None),
                                       voice_hud=getattr(args, "voice_indicators", "off") == "swift"),
                       encoding="utf-8")
    cmd = [
        CSDM, "video", str(Path(demo_part).resolve()),
        "--steamids", steam_id,
        "--event", "rounds",
        "--rounds", ",".join(str(r) for r in missing_local),
        "--output", str(output_dir),
        "--framerate", str(args.framerate),
        "--width", str(args.width),
        "--height", str(args.height),
        "--cfg", str(seq_cfg.resolve()),
    ] + BASE_FLAGS + [
        # BASE_FLAGS pins the video codec but not audio: CSDM's default audio
        # is MP3 44.1k, so a mixed MP3/AAC container hits the stream-copy
        # concat and the overlay's audio decode dies at the seam — r9 went
        # voice-only on kyousuke/Mirage. Same audio codec family as the
        # trimmed-round config (_pov_ffmpeg_settings): one codec across
        # every round clip.
        "--ffmpeg-audio-codec", "aac",
        "--ffmpeg-audio-bitrate", "256",
    ]
    # csdm writes per-round sequence files; caller renames them below.
    with _voice_hud_session(demo_part, output_dir, steam_id, args), \
            _streamed_capture(output_dir, None, args):
        run_csdm(cmd, f"rounds {missing_global[0]}-{missing_global[-1]}",
                 expected=None,
                 hook_timeout=args.hook_timeout,
                 hook_retries=args.hook_retries,
                 output_dir=output_dir)


def _verify_round_clips(output_dir: Path, round_nums: list[int],
                        analysis: dict, steam_id: str,
                        global_offset: int) -> list[int]:
    """POV-check freshly rendered round clips. Returns bad global rounds.

    Only the POV-ALIVE window is checked (death tick from analysis) —
    post-death director footage is out of scope (tier 2). Missing/small
    files are skipped here (the missing-file path handles those).
    """
    if not round_nums:
        return []
    tickrate = int(analysis.get("tickrate") or 64)
    deaths = death_ticks_by_round(analysis, steam_id)
    bad: list[int] = []
    for gr in sorted(set(round_nums)):
        clips = sorted(
            (p for p in output_dir.glob(f"round-{gr:03d}-tick-*-to-*.mp4")
             if p.stat().st_size >= 1_048_576),
            key=lambda p: p.stat().st_mtime,
        )
        if not clips:
            continue
        m = _ROUND_RENDER_RE.match(clips[-1].name)
        if not m:
            continue
        v = verify_round_clip(clips[-1], int(m.group(2)), int(m.group(3)),
                              deaths.get(gr - global_offset), tickrate)
        print(f"  [{'VERIFY-OK' if v.ok else 'VERIFY-BAD'}] round {gr}: "
              f"{v.reason} (weapon {v.weapon_rate:.0%}, "
              f"frozen {v.frozen_share:.0%}, n={v.n_samples})")
        if not v.ok:
            bad.append(gr)
    return bad


def find_demo_parts(demo_path: str) -> list[str]:
    path = Path(demo_path)
    if not path.exists():
        print(f"[ERROR] Demo not found: {path}")
        sys.exit(1)
    parts: list[Path] = [path]
    m = re.search(r"(.*)-p(\d+)(\.dem)$", path.name, re.IGNORECASE)
    if m:
        base = m.group(1)
        ext = m.group(3)
        folder = path.parent
        for f in sorted(folder.glob(f"{base}-p*{ext}")):
            if f not in parts:
                parts.append(f)
        parts.sort(key=lambda p: int(re.search(r"-p(\d+)", p.stem).group(1)))
    return [str(p) for p in parts]


def get_round_count(demo_path: str) -> int:
    with tempfile.TemporaryDirectory() as tmp:
        cmd = [CSDM, "json", demo_path, "--output-folder", tmp]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if "unknown demo source" in (r.stderr or "").lower():
            cmd += ["--source", "challengermode"]
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if r.returncode != 0:
            return 0
        jf = list(Path(tmp).glob("*.json"))
        if not jf:
            return 0
        data = json.loads(jf[0].read_text(encoding="utf-8"))
        return len(data.get("rounds", []))


def run_csdm(cmd: list[str], label: str, expected: Path | None = None,
             hook_timeout: float = 0.0, hook_retries: int = 0,
             output_dir: Path | None = None) -> Path | None:
    """Run a CSDM render command.

    When hook_timeout > 0 and output_dir is set, run in hook-detection mode:
    csdm runs in the background while we watch output_dir for a new >=1 MB
    `sequence-*.mp4` file (the "Raw files" / encoded sequence). That file only
    appears once HLAE actually hooks CS2 and starts encoding; the flaky
    vanilla-viewer failure produces nothing. If no new sequence appears within
    hook_timeout seconds, the CS2/HLAE tree is killed and the batch retried up
    to hook_retries times. Otherwise (or when hook_timeout is 0) the command
    blocks synchronously as before.
    """
    if (os.name == "nt" and hook_timeout > 0 and hook_retries > 0
            and output_dir is not None):
        return _run_csdm_hook_aware(cmd, label, expected,
                                    output_dir, hook_timeout, hook_retries)

    # Linux CSDM startmovie renders don't have an HLAE hook to detect. Let the
    # command run to completion instead of killing it after a Windows-era
    # 150s "hook" window; native CS encoding can take several minutes.

    _prepare_steam_hlae()
    print(f"  [{label}]...", end=" ", flush=True)
    t0 = time.time()
    with _mute_sink_during_render():
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=14400)
    err = (result.stderr or "") + (result.stdout or "")

    if "unknown demo source" in err.lower() and "--source" not in cmd:
        cmd += ["--source", "challengermode"]
        return run_csdm(cmd, f"{label} (challengermode)", expected)

    return _finish_csdm(cmd, label, expected, time.time() - t0,
                        result.returncode, err, output_dir=output_dir)


def _finish_csdm(cmd: list[str], label: str, expected: Path | None,
                 elapsed: float, returncode: int, err: str,
                 *, output_dir: Path | None = None) -> Path | None:
    """Post-process a completed CSDM run. Returns the produced video Path, or
    the string "RETRY_CHALLENGERMODE" when the demo needs a challengermode
    source re-run, or exits on failure."""
    if "unknown demo source" in err.lower() and "--source" not in cmd:
        return "RETRY_CHALLENGERMODE"

    if "Steam is not running" in err:
        print("FAILED - Steam is not running.")
        sys.exit(1)

    out_dir: Path | None = output_dir
    if out_dir is None:
        for i, a in enumerate(cmd):
            if a == "--output" and i + 1 < len(cmd):
                out_dir = Path(cmd[i + 1])
                break

    def _fresh_videos() -> list[Path]:
        if out_dir is None or not out_dir.is_dir():
            return []
        return [
            p for p in out_dir.rglob("*")
            if p.suffix.lower() in {".mp4", ".avi", ".mkv", ".mov"}
            and p.name != "combined.mp4" and p.stat().st_size >= 1_048_576
        ]

    if "Raw files not found" in err:
        # On Linux the streaming encoder consumes/deletes the raw TGAs as
        # CS2 writes them, so CSDM's own batch-end encode often reports
        # "Raw files not found" *after* our streamed MP4s landed. Only fail
        # when there is no real output — otherwise trust the streamed video.
        if not (expected is not None and expected.is_file()
                and expected.stat().st_size >= 1_048_576) and not _fresh_videos():
            print("FAILED - HLAE produced no video (check absolute --output; see AGENTS.md).")
            sys.exit(1)
        print("  [WARN] CSDM reported 'Raw files not found' but streamed video exists")

    if returncode != 0:
        # Native Linux CSDM sometimes exits non-zero after reporting a game
        # error even though its FFmpeg conversion produced the sequence. Only
        # treat that as success when a real MP4 exists.
        produced = (
            [p for p in out_dir.rglob("*")
             if p.suffix.lower() in {".mp4", ".avi", ".mkv", ".mov"}
             and p.name != "combined.mp4"]
            if os.name != "nt" and out_dir is not None else []
        )
        if not produced:
            print(f"FAILED ({elapsed:.0f}s, exit {returncode})")
            print(err[-500:])
            sys.exit(1)
        print(f"  [WARN] CSDM exited {returncode} but produced video; continuing on Linux")

    if expected is not None and expected.exists():
        mb = expected.stat().st_size / 1024 / 1024
        if mb < 1:
            print("[ERROR] Video too small")
            sys.exit(1)
        print(f"OK ({elapsed:.0f}s, {mb:.0f} MB)")
        return expected

    if out_dir is None:
        print("FAILED (no output dir in cmd)")
        sys.exit(1)

    mp4s = [p for p in out_dir.rglob("*")
            if p.suffix.lower() in {".mp4", ".avi", ".mkv", ".mov"}
            and p.name != "combined.mp4"]
    if mp4s:
        vid = max(mp4s, key=lambda p: p.stat().st_mtime)
        if expected is not None and vid != expected:
            for _ in range(10):
                try:
                    shutil.copy2(str(vid), str(expected))
                    vid = expected
                    break
                except PermissionError:
                    time.sleep(1)
            else:
                print("FAILED (could not copy video, file locked)")
                sys.exit(1)
        mb = vid.stat().st_size / 1024 / 1024
        print(f"OK ({elapsed:.0f}s, {mb:.0f} MB)")
        if mb < 1:
            print("[ERROR] Video too small")
            sys.exit(1)
        return vid

    print(f"FAILED ({elapsed:.0f}s, no video)")
    if err.strip():
        print(err[-800:])
    sys.exit(1)


def _run_csdm_hook_aware(cmd: list[str], label: str, expected: Path | None,
                         output_dir: Path, hook_timeout: float,
                         hook_retries: int) -> Path | None:
    """Wrap ``hook_aware.run_csdm_hook_aware``; keep challengermode + expected copy."""
    from cs2archive.render.hook_aware import list_videos, run_csdm_hook_aware

    extra = max(0, int(hook_retries) - 1)

    def pick_output(od: Path, before: set[str]):
        if expected is not None and expected.is_file() and expected.stat().st_size >= 1_048_576:
            return expected
        videos = list_videos(od) - before
        if not videos:
            return None
        return max((od / v for v in videos), key=lambda p: p.stat().st_mtime)

    def _once(c: list[str], lab: str) -> Path | None:
        return run_csdm_hook_aware(
            c, lab, output_dir,
            hook_timeout=hook_timeout,
            hook_retries=extra,
            pick_output=pick_output,
        )

    newest = _once(cmd, label)
    if newest is None and "--source" not in cmd:
        tail = ""
        logs = sorted(output_dir.glob(".csdm_hook_attempt_*.log"))
        if logs:
            try:
                tail = logs[-1].read_text(encoding="utf-8", errors="replace")
            except OSError:
                pass
        low = tail.lower()
        if "unknown demo source" in low:
            cmd = cmd + ["--source", "challengermode"]
            newest = _once(cmd, f"{label} (challengermode)")
        elif "steam is not running" in low:
            print("FAILED - Steam is not running.")
            sys.exit(1)
        elif "raw files not found" in low:
            print("FAILED - HLAE produced no video (check absolute --output; see AGENTS.md).")
            sys.exit(1)
    if newest is None:
        print(f"[ERROR] CS2 failed to hook after {hook_retries} attempt(s) "
              f"(no sequence produced in {hook_timeout:.0f}s).")
        sys.exit(1)
    if expected is not None and newest != expected:
        for _ in range(10):
            try:
                shutil.copy2(str(newest), str(expected))
                newest = expected
                break
            except PermissionError:
                time.sleep(1)
        else:
            print("FAILED (could not copy video, file locked)")
            sys.exit(1)
    if newest.stat().st_size < 1_048_576:
        print("[ERROR] Video too small")
        sys.exit(1)
    return newest


SPEC_LOCK_SNIPPET = "mirv_script_spec_lock_name.js"


def _hlae_snippets_dirs() -> list[Path]:
    """All known HLAE snippet dirs (CSDM-managed versions + standalone)."""
    dirs = sorted(Path.home().glob(".csdm/hlae-versions/*/resources/AfxHookSource2/snippets"))
    standalone = Path("C:/Program Files (x86)/HLAE/resources/AfxHookSource2/snippets")
    if standalone.is_dir():
        dirs.append(standalone)
    return [d for d in dirs if d.is_dir()]


def _ensure_spec_lock_snippet() -> int:
    """Install our name-based spec-lock snippet into every HLAE install.

    Returns the number of installs updated. Idempotent (copies only when
    content differs) so HLAE updates don't silently drop the fix.
    """
    src = _PROJECT_ROOT / "assets" / SPEC_LOCK_SNIPPET
    if not src.is_file():
        print(f"  [WARN] spec-lock snippet missing: {src}")
        return 0
    want = src.read_bytes()
    updated = 0
    for d in _hlae_snippets_dirs():
        dst = d / SPEC_LOCK_SNIPPET
        try:
            if dst.is_file() and dst.read_bytes() == want:
                continue
            dst.write_bytes(want)
            updated += 1
        except OSError:
            continue
    if updated:
        print(f"  [spec-lock] installed snippet into {updated} HLAE dir(s)")
    return updated


def _write_spec_lock_cfg(player_name: str | None) -> None:
    """Write game csgo/cfg/spec_lock.cfg (exec'd from cs2_pov.cfg per sequence).

    Launch-time autoexec mirv_* lines don't take effect; the per-sequence
    cfg under CSDM/HLAE is the live path. Empty target releases the lock.
    """
    if player_name:
        safe = player_name.replace('"', '')
        content = (f'mirv_script_load "{SPEC_LOCK_SNIPPET}"\n'
                   f'mirv_script_spec_lock_name "{safe}"\n'
                   'spec_mode 1\n')
    else:
        content = 'mirv_script_spec_lock_name off\n'
    try:
        (GAME_CFG / "spec_lock.cfg").write_text(content, encoding="utf-8")
    except OSError as e:
        # A missing spec_lock means CS2's camera is free to cut away from the POV
        # (the director takes over on POV death), so the delivered video is not a
        # POV any more. Not a warning.
        print(f"[PIPELINE_ERROR] {{\"error\": true, \"step\": 2, "
              f"\"step_name\": \"render\", \"code\": "
              f"\"RENDER_SPEC_LOCK_WRITE_FAILED\", \"message\": "
              f"\"could not write spec_lock.cfg ({str(e).replace(chr(34), chr(39))}); "
              "the spectator camera would follow the director, not the POV\"}")
        sys.exit(1)


def _demo_player_name(steam_id: str, demo_parts: list[str]) -> str | None:
    """In-demo nickname for a steam_id (may differ from canonical pro name)."""
    for p in demo_parts:
        with tempfile.TemporaryDirectory() as tmp:
            cmd = [CSDM, "json", p, "--output-folder", tmp]
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
            if r.returncode != 0:
                continue
            jf = list(Path(tmp).glob("*.json"))
            if not jf:
                continue
            data = json.loads(jf[0].read_text(encoding="utf-8"))
            for pl in data.get("players", []):
                if str(pl.get("steamId")) == str(steam_id):
                    name = (pl.get("name") or "").strip()
                    if name:
                        return name
    return None


def rename_cfg_lines(rename_map: dict[str, str] | None) -> list[str]:
    """HLAE HUD name overrides. Same lines for POV and intro.

    byXuid is stable per player (unlike byUserId). Chat is not replaced.
    """
    from cs2archive.overlay.swift_demoui import _strip_markup
    lines = []
    for steamid, name in (rename_map or {}).items():
        xuid = f"x{steamid}" if not str(steamid).startswith("x") else str(steamid)
        safe_name = _strip_markup(name).replace('"', '')
        if safe_name:
            lines.append(f'mirv_replace_name byXuid add {xuid} "{safe_name}"')
    return lines


def _write_render_autoexec(cvars: list[str], rename_map: dict[str, str] | None = None,
                           player_name: str | None = None,
                           hide_avatars: bool = False) -> None:
    # Chat/console text: cs2archive.chat_hide owns the cvar list (best-effort
    # only — VERDICT 2026-10-07: the panel is ungovernable by cvar on the CSDM
    # path, and the launch autoexec provably never reaches the render session;
    # per explicit user decision there is no pixel cover-up — cfg or nothing).
    # cl_chatfilters/tv_relaytextchat do NOT exist in CS2 and were no-ops.
    # Voice stays fully ON during render. tv_listen_voice_indices -1 (both halves =
    # 64-slot bitmask all-set) enables hearing every recorded player.
    # It does not repair the native speaker HUD; Swift handles that separately.
    from cs2archive.chat_hide import CHAT_HIDE_CFG
    # `cl_show_observer_crosshair 0` belongs to BOTH renderers' launch cfg: with
    # it on during demo playback CS2 draws the observer crosshair, not the
    # player's cvars (the hook shipped without it and showed the wrong crosshair).
    lines = ["crosshair 1", "cl_show_observer_crosshair 0",
              *CHAT_HIDE_CFG, "snd_mvp_volume 0",
              "engine_no_focus_sleep 0", "fps_max 0",
              "fps_max_tools 0", "fps_max_ui 0",
              "snd_mute_losefocus 0", "voice_enable 1", "voice_modenable 1",
              "tv_listen_voice_indices -1",
              "tv_listen_voice_indices_h -1",
              "spec_autodirector 0"]
    # Auto-team FACEIT lobbies (no tournament, team Unknown) have no
    # resolvable Steam avatars — the scoreboard avatar panels render as
    # missing-texture checkers. Hide them there; keep them for real rosters.
    if hide_avatars:
        lines += ["cl_hide_avatar_images 1",
                  "cl_teamcounter_playercount_instead_of_avatars 1"]
    else:
        # Reset the compact-bar cvars here, in the LAUNCH cfg. CS2 latches
        # them in the client config, and a hook/shorts render sets them to 1
        # (`cs2archive.hud_score_blur.COMPACT_PLAYERCOUNT_CFG`); nothing reset
        # them for a normal POV, so the next POV render inherited the hook's
        # compact N-vs-N bar with no avatar row (caught 2026-10-10 on the
        # flameZ EPL POV, right after the kyousuke hook render).
        #
        # Do NOT move this into the sequence cfg: `cs2_pov.cfg` runs
        # `exec autoexec` mid-sequence, so a 0 there stomps the compact bar
        # that hook/shorts sequence cfgs set for their own product (caught on
        # the flameZ 4K short: avatars + overlapping score blur). Order is
        # safe here — `lines += cvars` below lets a hook render re-assert 1.
        lines += ["cl_hide_avatar_images 0",
                  "cl_teamcounter_playercount_instead_of_avatars 0",
                  "cl_hud_playercount_showcount 0"]
    lines += cvars
    lines.extend(rename_cfg_lines(rename_map))

    # Escape hatch for one-off render probes: extra console lines appended to
    # the launch cfg. Never set in production; used to test game-side cvars
    # (e.g. r_aspectratio) without editing the pipeline.
    extra_cvars = os.environ.get("CS2ARCHIVE_RENDER_EXTRA_CVARS", "").strip()
    if extra_cvars:
        lines.extend(ln for ln in extra_cvars.splitlines() if ln.strip())

    # Spec lock (mirv_script_spec_lock_name): re-issues spec_player for the
    # POV player EVERY frame, so the camera stays on their deathcam after
    # they die instead of the auto-director cutting to a teammate's clutch.
    # Console spec commands are broken in cs2 1.41.6.2+ and spec_autodirector
    # is ignored during demo playback (advancedfx#1172); this HLAE-side lock
    # is the only working primitive. Name must be the IN-DEMO nickname.
    if player_name:
        safe = player_name.replace('"', '')
        lines.append(f'mirv_script_load "{SPEC_LOCK_SNIPPET}"')
        lines.append(f'mirv_script_spec_lock_name "{safe}"')
        lines.append("spec_mode 1")

    content = "\n".join(lines) + "\n"
    AUTOEXEC_RENDER.write_text(content, encoding="utf-8")
    RENDER_CROSSHAIR_CFG.write_text(content, encoding="utf-8")


def _viewmodel_cvars_from_args(args: argparse.Namespace) -> list[str]:
    """Build viewmodel convars from CLI flags or prosettings nickname lookup."""
    from scrapers.prosettings import VideoSettingsUnresolved, resolve_video_settings, viewmodel_convars

    settings: dict = {}
    if getattr(args, "viewmodel_fov", None) is not None:
        settings["viewmodel_fov"] = args.viewmodel_fov
    if getattr(args, "viewmodel_offset_x", None) is not None:
        settings["viewmodel_offset_x"] = args.viewmodel_offset_x
    if getattr(args, "viewmodel_offset_y", None) is not None:
        settings["viewmodel_offset_y"] = args.viewmodel_offset_y
    if getattr(args, "viewmodel_offset_z", None) is not None:
        settings["viewmodel_offset_z"] = args.viewmodel_offset_z
    if getattr(args, "viewmodel_presetpos", None) is not None:
        settings["viewmodel_presetpos"] = args.viewmodel_presetpos

    if not settings and getattr(args, "player", None):
        try:
            settings = resolve_video_settings(args.player, refresh_if_missing=True)
        except VideoSettingsUnresolved as e:
            # No silent empty cfg: viewmodel_convars({}) falls back to the GAME
            # default viewmodel, so a lookup failure shipped a POV with the wrong
            # viewmodel/FOV and nothing said so.
            print(f"[PIPELINE_ERROR] {{\"error\": true, \"step\": 2, "
                  f"\"step_name\": \"render\", \"code\": "
                  f"\"RENDER_VIDEO_SETTINGS_UNRESOLVED\", "
                  f"\"message\": \"{str(e).replace(chr(34), chr(39))}\"}}")
            sys.exit(1)
    return viewmodel_convars(settings)


def _resolve_player_nick(cli_nick: str, steam_id: str) -> str:
    """Player nickname for prosettings lookups, with a steam_id fallback.

    Manual ``render_pov`` runs often omit ``--player``; feeding the blank
    nick to the crosshair lookup skips prosettings and drops the render onto
    the demo share-code fallback — which is undecodable for current 46-char
    codes (checksum mismatch on every code in the NiKo Mirage demo,
    2026-10-07), so the render silently ships the game-default crosshair.
    Resolve the canonical (prosettings) nickname from player_accounts.json by
    steam_id instead.
    """
    from cs2archive.crosshair_resolve import canonical_nick

    nick = (cli_nick or "").strip()
    if nick:
        return nick
    canon = canonical_nick(steam_id, fallback="")
    if canon:
        print(f"  [crosshair] --player empty, resolved '{canon}' by steam_id")
    return canon


def _ensure_pro_crosshair(cvars: list[str], steam_id: str, player_nick: str) -> None:
    """Abort loudly when a Recognised Pro ends up with no crosshair cvars.

    A transient prosettings failure combined with the undecodable demo
    share-code fallback used to burn a multi-hour render on the game-default
    crosshair with only a WARN (NiKo Mirage 2026-10-07). Refuse instead;
    unknown players keep the old warn-and-proceed behaviour.
    """
    if any(c.startswith("cl_crosshair") for c in cvars):
        return
    from cs2archive.crosshair_resolve import canonical_nick

    if canonical_nick(steam_id, fallback=""):
        sys.exit(
            "[ERROR] No crosshair cvars resolved for recognised pro "
            f"'{player_nick or steam_id}' (prosettings miss + demo "
            "share-code fallback failed). Refusing to render with the "
            "game-default crosshair — retry (transient lookup failure) or fix "
            "the lookup, then re-run."
        )
    print("  [WARN] No crosshair cvars resolved — using game-default crosshair")


def _swap_autoexec(src: Path) -> None:
    if src == AUTOEXEC_PERSONAL and not AUTOEXEC_PERSONAL.exists():
        if AUTOEXEC_PERSONAL_BACKUP.exists():
            src = AUTOEXEC_PERSONAL_BACKUP
        else:
            print(f"  [ERROR] No personal autoexec found at {AUTOEXEC_PERSONAL} or {AUTOEXEC_PERSONAL_BACKUP}")
            print(f"          CS2 will keep using the last-rendered crosshair cfg until you fix this.")
            return
    if src.exists():
        shutil.copy2(str(src), str(AUTOEXEC_MAIN))
    else:
        print(f"  [ERROR] Swap source missing: {src}")


def _check_nvenc() -> None:
    if os.name != "nt":
        print("  [OK] NVENC check skipped (Linux uses libx264)")
        return
    import subprocess, time
    cmd = [FFMPEG_PATH, "-y", "-f", "lavfi", "-i", "color=c=red:s=2560x1440:d=1",
           "-c:v", "h264_nvenc", "-rc", "vbr_hq", "-b:v", "0", "-cq", "15",
           "-preset", "p7", "-f", "null", "-"]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    if r.returncode != 0:
        err = r.stderr.lower()
        if "unknown encoder" in err or "h264_nvenc" in err:
            print("[FATAL] h264_nvenc not available in ffmpeg. Install NVIDIA GPU drivers + NVENC ffmpeg.")
        elif "driver" in err or "cuda" in err:
            print("[FATAL] NVIDIA driver issue. Update GPU drivers.")
        else:
            print(f"[FATAL] NVENC test failed: {r.stderr[-300:]}")
        sys.exit(1)
    print("  [OK] NVENC encoder verified")


def _cs2_sink_inputs() -> list[tuple[str, bool]]:
    """(index, muted) for PipeWire/Pulse sink inputs belonging to CS2."""
    try:
        out = subprocess.run(["pactl", "list", "sink-inputs"],
                             capture_output=True, text=True, timeout=10).stdout
    except Exception:
        return []
    found: list[tuple[str, bool]] = []
    index: str | None = None
    lines: list[str] = []
    muted = False

    def flush():
        if index is None:
            return
        blob = "\n".join(lines).lower()
        if "cs2" in blob or "counter-strike" in blob:
            found.append((index, muted))

    for line in out.splitlines() + [""]:
        if line.startswith("Sink Input #"):
            flush()
            index = line.split("#", 1)[1].strip()
            lines = []
            muted = False
        elif index is not None and line.strip().startswith("Mute:"):
            muted = line.split(":", 1)[1].strip().lower() == "yes"
        elif index is not None:
            lines.append(line)
    return found


@contextmanager
def _mute_sink_during_render():
    """Mute only CS2's audio stream while CSDM renders; restore afterwards.

    CS2 starts after the render command launches, so poll briefly and mute each
    matching sink-input as it appears instead of muting the whole speaker sink.
    Does not touch other apps (Firefox/Discord/Steam UI). Recorded startmovie
    WAV is unaffected — this only mutes the live PipeWire playback path.
    """
    if os.name == "nt":
        yield
        return
    stop = threading.Event()
    original: dict[str, bool] = {}
    announced: set[str] = set()

    def watcher():
        while not stop.wait(0.2):
            for index, muted in _cs2_sink_inputs():
                original.setdefault(index, muted)
                if muted:
                    continue
                r = subprocess.run(
                    ["pactl", "set-sink-input-mute", index, "1"],
                    capture_output=True, text=True, timeout=5,
                )
                # Also slam volume to 0 in case mute is ignored by a clientside mixer.
                subprocess.run(
                    ["pactl", "set-sink-input-volume", index, "0"],
                    capture_output=True, text=True, timeout=5,
                )
                if index not in announced:
                    announced.add(index)
                    ok = "ok" if r.returncode == 0 else f"fail:{r.stderr.strip()}"
                    print(f"  [audio] muted CS2 sink-input #{index} ({ok})", flush=True)

    thread = threading.Thread(target=watcher, name="cs2-audio-mute", daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join(timeout=2)
        for index, was_muted in original.items():
            subprocess.run(
                ["pactl", "set-sink-input-mute", index, "1" if was_muted else "0"],
                capture_output=True, text=True, timeout=5,
            )


def main() -> None:
    from cs2archive.safe_stdio import safe_stdio
    from cs2archive.keep_awake import assert_awake

    safe_stdio()
    # The machine must not enter Modern Standby mid-render: a suspended session
    # froze CS2/the encoder and killed a 3-hour run (2026-11-13). Away mode keeps
    # the system awake while still allowing the display to be off.
    assert_awake()
    parser = argparse.ArgumentParser(description="Render POV rounds in batches")
    parser.add_argument("demo", help="Path to .dem file")
    parser.add_argument("steam_id", help="Steam64 ID")
    parser.add_argument("--output", "-o", help="Output folder")
    parser.add_argument("--framerate", type=int, default=60)
    parser.add_argument("--width", type=int, default=None,
                        help="Render width (default: machine max for the POV's aspect ratio).")
    parser.add_argument("--height", type=int, default=None,
                        help="Render height (default: machine max for the POV's aspect ratio).")
    parser.add_argument("--batches", type=int, default=1,
                        help="Number of render batches (default: 1). Rounds are divided equally across batches. "
                             "E.g. --batches 3 with 30 rounds produces 3 batches of 10 rounds each. "
                             "Keep 1 by default: each batch launches a fresh CS2 (HLAE hook), and "
                             "extra launches raise the odds of the flaky vanilla-viewer hook failure.")
    parser.add_argument("--hook-timeout", type=float, default=150.0,
                        help="Seconds to wait for a new >=1 MB sequence file before declaring a "
                             "failed HLAE hook (default: 150). A hooked CS2 encodes a sequence within "
                             "about a round's duration; the vanilla-viewer failure produces nothing.")
    parser.add_argument("--hook-retries", type=int, default=2,
                        help="Times to kill + relaunch a batch when the HLAE hook fails to engage "
                             "(default: 2). 0 disables hook detection entirely.")
    parser.add_argument("--rounds", type=str, default="",
                    help="Comma-separated list of specific rounds to render, e.g. '1,3,5' or '2-4,7'. If omitted, all rounds are rendered.")
    parser.add_argument("--voice-indicators", choices=("swift", "off"), default="off",
                        help="Mount Swift DemoUI Pro speaker HUD during capture "
                             "(Swift's own speaker-row format).")

    parser.add_argument("--no-minimize-cs2", action="store_true",
                        help="Disable auto-minimize CS2 when it launches (default: enabled)")
    parser.add_argument("--hf-root", default="",
                        help="HuggingFace dataset folder root (e.g. iem_cologne_major_2026). Auto-downloads demo if missing.")
    parser.add_argument("--hf-repo", default=HF_REPO_DEFAULT,
                        help=f"HuggingFace dataset repo (default: {HF_REPO_DEFAULT})")
    parser.add_argument("--match-slug", default=None,
                        help="Remote folder name on HF (derived from demo path parent if omitted).")
    parser.add_argument("--match-id", default="",
                        help="HLTV match ID for HF path prefix (e.g. 2395002). Required when hf_root set and local demo missing.")
    parser.add_argument("--player", default="",
                        help="Player nickname for prosettings viewmodel lookup.")
    parser.add_argument("--rename", default="",
                    help="Overwrite player names in the rendered HUD via HLAE mirv_replace_name. "
                         "Pass a JSON object mapping SteamID64 -> display name, e.g. "
                         "'{\"76561198012345678\":\"kyousuke\"}'. Injects "
                         "'mirv_replace_name byXuid add x<steamid> \"name\"' into the render cfg. "
                         "Applies to the in-game scoreboard/killfeed/observer HUD; chat is NOT "
                         "replaced (chat/console text is hidden outright via cs2archive.chat_hide).")
    parser.add_argument("--hide-avatars", action="store_true", default=False,
                        help="Hide scoreboard avatar images (auto-team lobbies with no "
                             "resolvable Steam avatars render them as missing-texture "
                             "checkers).")
    parser.add_argument("--viewmodel-fov", type=float, default=None)
    parser.add_argument("--viewmodel-offset-x", type=float, default=None)
    parser.add_argument("--viewmodel-offset-y", type=float, default=None)
    parser.add_argument("--viewmodel-offset-z", type=float, default=None)
    parser.add_argument("--viewmodel-presetpos", type=int, default=None)
    parser.add_argument("--no-verify", action="store_true", default=False,
                        help="Skip post-render POV verification (viewmodel + motion "
                             "check per round clip with one auto re-render). "
                             "Verification is cheap (~1 min/batch) and refuses to "
                             "ship freecam/third-person rounds silently.")
    parser.add_argument("--skip-failed-rounds", action="store_true", default=False,
                        help="[DANGER] Skip round batches that fail instead of aborting the entire "
                             "render. Only use when a specific demo file is broken and you want to "
                             "render whatever rounds survive. NEVER enable by default. "
                             "Documented in AGENTS.md: this flag exists for corrupted/incompatible demos "
                             "where CS2 crashes on specific rounds. It silently drops failures, which "
                             "can produce incomplete POV videos. Only turn on per-invocation for "
                             "specifically problematic demos.")
    args = parser.parse_args()

    # Capture resolution: the POV's aspect ratio at this machine's maximum
    # (2026-12), capped by the desktop and the 2560x1440 export target. The
    # aspect MUST be known: falling back to 16:9 silently rendered a 4:3
    # player (dem0n, 2026-11-07) into a 16:9 frame — wrong FOV, wrong framing,
    # hours wasted. Unknown aspect is a hard fail.
    from cs2archive.capture_res import capture_size_for_aspect, capture_size_for_player

    _acct = None
    _acct_error = ""
    if args.width is None or args.height is None:
        try:
            _accounts_path = _PROJECT_ROOT / ".data" / "player_accounts.json"
            if _accounts_path.exists():
                _accounts = json.loads(_accounts_path.read_text(encoding="utf-8"))
                _acct = next(
                    (a for a in _accounts if a.get("steam_id") == args.steam_id),
                    None,
                )
        except (OSError, json.JSONDecodeError) as exc:
            _acct_error = f"player_accounts.json unreadable: {exc}"

    if args.width is not None and args.height is not None:
        _cap_w, _cap_h = args.width, args.height
    else:
        _size = capture_size_for_player(_acct)
        if _size is None:
            reason = _acct_error or (
                "no account record for steam_id " + str(args.steam_id)
                if not _acct else
                "account has no usable aspect_ratio/resolution"
            )
            print("[PIPELINE_ERROR] {\"error\": true, \"step\": 2, "
                  "\"step_name\": \"render\", \"code\": "
                  "\"RENDER_CAPTURE_ASPECT_UNKNOWN\", \"message\": "
                  f"\"cannot determine the POV aspect ratio ({reason}); refusing to "
                  "guess 16:9. Set resolution/aspect_ratio on the player account or "
                  "pass --width/--height\"}")
            sys.exit(1)
        _cap_w, _cap_h = _size

    if args.width is None:
        args.width = _cap_w
    if args.height is None:
        args.height = _cap_h

    _kill_stale_processes()
    _check_nvenc()

    demo_path = _ensure_demo(args.demo, args.hf_root, args.hf_repo, args.match_slug, args.match_id)

    if os.name == "nt":
        from cs2archive.pov.render_version_check import (
            RenderVersionError,
            assert_render_versions,
            ensure_hlae_for_cs2,
        )

        # HLAE adapts to the running CS2: pick the right installed HLAE and repoint
        # CSDM before the version gate reads it (Steam updates AND rollbacks both
        # used to invalidate the one hard-coded path).
        if ensure_hlae_for_cs2() is None:
            print("[PIPELINE_ERROR] {\"error\": true, \"step\": 2, \"step_name\": \"render\", "
                  "\"code\": \"RENDER_NO_HLAE_INSTALLED\", \"message\": \"No HLAE found under "
                  "~/.csdm/hlae-versions — install one from "
                  "https://github.com/advancedfx/advancedfx/releases\"}")
            sys.exit(1)
        try:
            vers = assert_render_versions(demo_path)
            print(
                f"  [OK] versions demo={vers.get('demo')} cs2={vers.get('cs2')} "
                f"hlae={vers.get('hlae')} csdm={vers.get('csdm')}"
            )
            if vers.get("hlae_path"):
                print(f"  [OK] HLAE path: {vers['hlae_path']}")
        except RenderVersionError as e:
            payload = json.dumps({
                "error": True,
                "step": 2,
                "step_name": "render",
                "code": e.code,
                "message": e.message,
            })
            print(f"[PIPELINE_ERROR] {payload}")
            sys.exit(1)
    else:
        # Linux uses CSDM's native CS2 startmovie + FFmpeg path. HLAE/PE version
        # gates are Windows-only and would hard-fail with a false mismatch.
        print("  [OK] render mode: Linux CS + libx264 (HLAE/PE gates skipped)")
    parts = find_demo_parts(demo_path)
    print(f"Found {len(parts)} demo part(s):")
    for p in parts:
        print(f"  {Path(p).name}")

    output_dir = resolve_output_dir(args.output, parts[0], args.steam_id)
    output_dir.mkdir(parents=True, exist_ok=True)
    from cs2archive.overlay.swift_demoui import validate_render_profile
    validate_render_profile(output_dir, args.voice_indicators, args.steam_id)

    from cs2archive.crosshair_code import effective_crosshair_height
    from cs2archive.crosshair_resolve import resolve_crosshair_cvars
    player_nick = _resolve_player_nick(
        (getattr(args, "player", "") or "").strip(), args.steam_id)
    xhair_h = effective_crosshair_height(args.height)
    if xhair_h != args.height:
        print(f"  [crosshair] pixel convert at {xhair_h}p "
              f"(HLAE capped by desktop; requested {args.height})")
    cvars, xhair_info = resolve_crosshair_cvars(
        player_nick, args.steam_id, parts[0],
        csdm_cmd=CSDM, screen_height=xhair_h, demo_paths=parts,
    )
    _ensure_pro_crosshair(cvars, args.steam_id, player_nick)
    xhair_info = {**xhair_info, "screen_height": xhair_h}
    try:
        (output_dir / "crosshair_used.json").write_text(
            json.dumps(xhair_info, indent=2), encoding="utf-8")
    except OSError as e:
        print(f"  [WARN] could not write crosshair_used.json: {e}")
    vm_cvars = _viewmodel_cvars_from_args(args)
    if vm_cvars:
        print(f"  Viewmodel: {' | '.join(vm_cvars)}")
        cvars = list(cvars) + vm_cvars

    # Parse --rename JSON map (SteamID64 -> display name) for mirv_replace_name.
    rename_map: dict[str, str] = {}
    if args.rename:
        try:
            rename_map = json.loads(args.rename)
        except json.JSONDecodeError:
            sys.exit(f"[ERROR] --rename must be a JSON object of SteamID64 -> name, got: {args.rename!r}")
        if not isinstance(rename_map, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in rename_map.items()
        ):
            sys.exit(f"[ERROR] --rename must be a JSON object mapping SteamID64 strings to name strings.")
        print(f"  Name overrides ({len(rename_map)}): " + ", ".join(
            f"{sid} -> {name}" for sid, name in rename_map.items()
        ))

    _ensure_spec_lock_snippet()
    demo_name = _demo_player_name(args.steam_id, parts)
    if demo_name:
        print(f"  [spec-lock] POV target: {demo_name}")
    else:
        print("  [WARN] could not resolve in-demo nickname — no spec lock")
    _write_spec_lock_cfg(demo_name)

    # Stashed for sequence cfg inlining (trimmed + --event rounds paths).
    args.player_cvars = list(cvars)
    args.rename_map = dict(rename_map)

    if cvars or rename_map or demo_name:
        print(f"  Player crosshair/viewmodel ({len(cvars)} cvars)"
              + (f", {len(rename_map)} name override(s)" if rename_map else ""))
        _write_render_autoexec(cvars, rename_map, demo_name,
                               hide_avatars=bool(getattr(args, "hide_avatars", False)))
        _swap_autoexec(AUTOEXEC_RENDER)
        print(f"  Swapped {AUTOEXEC_RENDER.name} -> {AUTOEXEC_MAIN.name}")
        if any(
            c.startswith(p) for c in cvars
            for p in ("cl_crosshairsize ", "cl_crosshair_length ",
                      "cl_crosshairthickness ", "cl_crosshair_thickness ")
        ):
            print(f"  [crosshair] inlined into sequence cfg: "
                  + ", ".join(c for c in cvars if c.startswith("cl_crosshair")
                              or c.startswith("cl_fixedcrosshair")))
    else:
        print("  [WARN] No crosshair/viewmodel, no --rename, no spec target — keeping current autoexec.cfg")

    print(f"Output:  {output_dir}")
    total_rounds = sum(get_round_count(p) for p in parts)
    print(f"  {args.batches} batch(es) across {total_rounds} round(s)")
    print(f"  Resolution: {args.width}x{args.height} "
          f"(capture size; the delivery canvas is always 2560x1440)")
    # Linux capture staging: TGA to tmpfs sustains ~40fps (vs 8-13fps on
    # either SSD), but 32GB cannot hold a whole match. The streaming encoder
    # deletes each frame as it is encoded, so only a small buffer needs RAM;
    # without it (or on Windows) the full-job TGA estimate still applies.
    streaming = (os.name != "nt"
                 and not os.environ.get("CS2ARCHIVE_NO_STREAM_ENCODE"))
    from cs2archive.render.capture_tmpfs import ensure_capture_tmpfs, tga_burst_bytes
    analysis = _load_analysis(output_dir, parts[0])
    tickrate = int(analysis.get("tickrate") or 64)
    # --rounds selects a subset; only the rendered rounds count toward the
    # staging budget (rendering round 3 alone is ~3GB of JPEGs, all 24 are
    # ~70GB — different staging targets).
    wanted: set[int] | None = None
    if getattr(args, "rounds", ""):
        wanted = set()
        for part in str(args.rounds).split(","):
            part = part.strip()
            if not part:
                continue
            lo, _, hi = part.partition("-")
            wanted.update(range(int(lo), int(hi or lo) + 1))
    total_rounds_s = sum(
        ((r.get("endTick", 0) - r.get("freezetimeEndTick", 0)) / tickrate
         for i, r in enumerate(analysis.get("rounds", []), start=1)
         if wanted is None or i in wanted), start=0.0)
    burst = (4_000_000_000 if streaming else
             tga_burst_bytes(total_rounds_s, args.width, args.height, args.framerate))
    ensure_capture_tmpfs(GAME_CFG.parent, burst)

    if args.batches < 1:
        print("[ERROR] --batches must be >= 1")
        sys.exit(1)

    # Persistent skip list: rounds that failed with --skip-failed-rounds
    # so resume doesn't re-attempt them forever.
    SKIP_FILE = output_dir / ".skip_failed_rounds.json"
    skipped_rounds: set[int] = set()
    if args.skip_failed_rounds and SKIP_FILE.exists():
        try:
            skipped_rounds = set(json.loads(SKIP_FILE.read_text(encoding="utf-8")))
            if skipped_rounds:
                print(f"  [SKIP-FAILED] Loaded {len(skipped_rounds)} previously skipped round(s): "
                      f"{sorted(skipped_rounds)}")
        except Exception:
            pass

    try:
        minimizer = None
        if not args.no_minimize_cs2:
            # Park-behind: bring CS2 to the foreground for a beat on launch (so it
            # renders at full speed instead of being throttled while unactivated),
            # then keep it restored behind other windows. The sequence cfg
            # disables engine background sleep and separate FPS limiters.
            minimizer = CS2Park()
            minimizer.start()
            print("CS2 park-behind enabled (restored; background sleep disabled by cfg)")

        global_round = 0
        total_rendered = 0

        # Parse optional round selection
        if args.rounds:
            try:
                wanted = set()
                for part in args.rounds.split(','):
                    part = part.strip()
                    if not part:
                        continue
                    if '-' in part:
                        a, b = part.split('-')
                        start, end = int(a), int(b)
                        if start > end:
                            start, end = end, start
                        for v in range(start, end + 1):
                            if v >= 1:
                                wanted.add(v)
                    else:
                        v = int(part)
                        if v >= 1:
                            wanted.add(v)
            except Exception:
                sys.exit("[ERROR] Invalid --rounds format. Use comma-separated numbers or ranges like '1,3-5,7'.")
        else:
            wanted = None  # None means all rounds

        for part in parts:
            n_rounds = get_round_count(part)
            part_name = Path(part).name
            print(f"\n--- {part_name}: {n_rounds} round(s) ---")
            if n_rounds == 0:
                continue

            # Determine which local rounds (1-indexed within this part) are wanted
            all_local = list(range(1, n_rounds + 1))
            if wanted is not None:
                desired_local = [lr for lr in all_local if (global_round + lr) in wanted]
            else:
                desired_local = all_local

            if not desired_local:
                print(f"  [INFO] No requested rounds in this part.")
                global_round += n_rounds
                continue

            num_batches = args.batches
            n_desired = len(desired_local)
            if num_batches > n_desired:
                num_batches = n_desired

            # Divide rounds into num_batches roughly equal chunks.
            base, remainder = divmod(n_desired, num_batches)
            chunks: list[list[int]] = []
            offset = 0
            for b in range(num_batches):
                size = base + (1 if b < remainder else 0)
                chunks.append(desired_local[offset:offset + size])
                offset += size

            for batch in chunks:
                local_start = batch[0]
                local_end = batch[-1]
                global_start = global_round + local_start
                global_end = global_round + local_end

                # Per-round sequence files (no --concatenate-sequences): csdm
                # emits sequence-{i}-tick-{A}-to-{B}.mp4 per round. Rename to
                # round-{global:03d}-tick-A-to-B.mp4 so concat + resume can
                # address each round deterministically, and concat_rounds.py can
                # read the real per-round tick spans for per_round_ticks.
                global_rounds = [global_round + r for r in batch]
                already = rendered_rounds(output_dir)
                # --skip-failed-rounds: treat previously failed rounds as "done"
                already |= skipped_rounds
                missing_global = [gr for gr in global_rounds if gr not in already]
                if not missing_global:
                    wanted = set(global_rounds)
                    existing = [
                        p for p in output_dir.glob("round-*-tick-*-to-*.mp4")
                        if (m := _ROUND_RENDER_RE.match(p.name)) and int(m.group(1)) in wanted
                    ]
                    mb_total = sum(p.stat().st_size for p in existing) / 1024 / 1024
                    all_via_skip = set(global_rounds) <= skipped_rounds and not existing
                    if all_via_skip:
                        print(f"  [SKIP] rounds {global_rounds} previously failed (skip file)")
                    else:
                        print(f"  [SKIP] rounds {global_rounds} already rendered ({mb_total:.0f} MB)")
                        total_rendered += len(batch)
                    continue

                analysis = _load_analysis(output_dir, part)
                planned = (
                    plan_round_windows(analysis, steam_id=str(args.steam_id or ""))
                    if analysis else []
                )
                by_local = {w.number: w for w in planned}
                voided_g: set[int] = set()
                trimmed_items: list[tuple[int, object]] = []
                event_g: list[int] = []
                for gr in missing_global:
                    window = by_local.get(gr - global_round)
                    if window is not None and window.skip:
                        voided_g.add(gr)
                    elif window is not None and window.trimmed:
                        trimmed_items.append((gr, window))
                    else:
                        event_g.append(gr)
                if voided_g:
                    write_voided_rounds(
                        output_dir, load_voided_rounds(output_dir) | voided_g)
                    print(f"  [skip] voided tech/draw rounds: {sorted(voided_g)}")
                missing_global = event_g
                if not missing_global and not trimmed_items:
                    if voided_g:
                        print(f"  [SKIP] rounds {sorted(voided_g)} voided (no winner)")
                    continue

                # Resume: only ask csdm for the missing local rounds in this batch.
                # Clear crash debris first so stale sequence dirs can't collide
                # with this run's positional seq_num -> round mapping.
                _clear_stale_sequences(output_dir)
                failed_this_batch: list[int] = []
                csdm_crashed = False
                if missing_global:
                    missing_local = [gr - global_round for gr in missing_global]
                    try:
                        _render_event_rounds_cli(part, output_dir, args.steam_id,
                                               missing_local, missing_global, args)
                    except SystemExit:
                        csdm_crashed = True
                        if not args.skip_failed_rounds:
                            raise

                    # Always attempt salvage: even after a csdm crash, partial
                    # sequence outputs may exist. Best-effort rename by tick span;
                    # any round with no >=1 MB round-*.mp4 goes to the skip list.
                    salvaged = _rename_sequence_files(output_dir, missing_global)
                    if csdm_crashed:
                        print(f"  [WARN] csdm crashed (rounds {missing_global}); "
                              f"salvaged {len(salvaged)} rounds after crash")

                if trimmed_items:
                    _clear_stale_sequences(output_dir)
                    try:
                        _render_trimmed_windows(
                            part, output_dir, args.steam_id, trimmed_items, args)
                    except SystemExit:
                        csdm_crashed = True
                        if not args.skip_failed_rounds:
                            raise
                    missing_global = missing_global + [gr for gr, _ in trimmed_items]

                if missing_global and not args.no_verify and not args.skip_failed_rounds:
                    bad = _verify_round_clips(output_dir, missing_global,
                                              analysis, args.steam_id, global_round)
                    if bad:
                        print(f"  [VERIFY] {len(bad)} round(s) failed POV check: "
                              f"{bad} — deleting + re-rendering once")
                        for gr in bad:
                            for p in output_dir.glob(f"round-{gr:03d}-tick-*-to-*.mp4"):
                                try:
                                    p.unlink()
                                except OSError:
                                    pass
                        bad_event = [gr for gr in bad if gr in event_g]
                        bad_trimmed = [(gr, w) for (gr, w) in trimmed_items if gr in bad]
                        try:
                            if bad_event:
                                _clear_stale_sequences(output_dir)
                                _render_event_rounds_cli(
                                    part, output_dir, args.steam_id,
                                    [gr - global_round for gr in bad_event],
                                    bad_event, args)
                                _rename_sequence_files(output_dir, bad_event)
                            if bad_trimmed:
                                _clear_stale_sequences(output_dir)
                                _render_trimmed_windows(part, output_dir,
                                                        args.steam_id, bad_trimmed, args)
                        except SystemExit:
                            csdm_crashed = True
                            raise
                        bad2 = _verify_round_clips(output_dir, bad, analysis,
                                                   args.steam_id, global_round)
                        if bad2:
                            print(f"[ERROR] VERIFY_ROUNDS_FAILED rounds {bad2} "
                                  f"failed the POV check twice; refusing to ship "
                                  f"broken footage")
                            sys.exit(1)
                        print(f"  [VERIFY] retry healed: {bad}")

                still = [
                    gr for gr in missing_global
                    if not any(
                        p.stat().st_size >= 1_048_576
                        for p in output_dir.glob(f"round-{gr:03d}-tick-*-to-*.mp4")
                    )
                ]
                if still:
                    if not args.skip_failed_rounds:
                        msg = f"[ERROR] After render, still missing rounds: {still}"
                        print(msg)
                        sys.exit(1)
                    failed_this_batch = still

                rendered_count = len(missing_global) - len(failed_this_batch)
                if rendered_count > 0:
                    total_rendered += rendered_count
                    print(f"  [OK] {rendered_count}/{len(missing_global)} rounds rendered "
                          f"for this batch")

                if args.skip_failed_rounds and failed_this_batch:
                    print(f"  [SKIP-FAILED] Dropped {len(failed_this_batch)} failed round(s): "
                          f"{failed_this_batch}")
                    skipped_rounds.update(failed_this_batch)
                    try:
                        SKIP_FILE.write_text(
                            json.dumps(sorted(skipped_rounds)),
                            encoding="utf-8",
                        )
                    except Exception:
                        pass
                    # Kill stale CS2/HLAE processes after a failed batch to
                    # prevent cascade failures on subsequent batches.
                    _kill_stale_processes()

            global_round += n_rounds

        if minimizer:
            minimizer.stop()

        if total_rendered == 0:
            print("[ERROR] No rounds rendered")
            sys.exit(1)

        print(f"\nDone. {total_rendered} round(s) in {num_batches} batch(es) at {output_dir}")
    finally:
        _swap_autoexec(AUTOEXEC_PERSONAL)
        print(f"  Swapped {AUTOEXEC_PERSONAL.name} -> {AUTOEXEC_MAIN.name} (restored)")


if __name__ == "__main__":
    main()
