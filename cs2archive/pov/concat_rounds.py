from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys

# 2560x1440 NVENC p7 mezzanine of a full 21-round map legitimately exceeds
# 2 h on slower encodes — a too-tight cap kills only the python wrapper while
# ffmpeg finishes detached, surfacing as a confusing CONCAT_FAILED.
SCALE_TIMEOUT_S = 6 * 3600
import tempfile
import time
from pathlib import Path

from cs2archive.config import settings
from cs2archive.pov.round_windows import load_round_windows, load_voided_rounds
from cs2archive.pov.save_transition import (
    FADE_SECONDS as DISSOLVE_FADE_SECONDS,
    dissolve_junctions,
)
from cs2archive import encode

FFMPEG = settings.ffmpeg_exe
FFPROBE = settings.ffprobe_exe

_BATCH_RE = re.compile(r"batch-(\d+)-(\d+)\.mp4$")
_ROUND_SEQ_RE = re.compile(r"round-(\d+)-tick-(\d+)-to-(\d+)\.mp4$")


def _batch_range(f: Path) -> tuple[int, int]:
    """Return (start_round, end_round) for a batch or per-round sequence file."""
    m = _ROUND_SEQ_RE.match(f.name)
    if m:
        rn = int(m.group(1))
        return (rn, rn)
    m = _BATCH_RE.match(f.name)
    return (int(m.group(1)), int(m.group(2)))


def _picture_duration(path: Path) -> float:
    """Frame-exact picture length (``nb_frames / fps``), 0.0 when unknown.

    This — not the container duration — is the sync reference: the audio of
    every segment is trimmed/padded to it so the joined track cannot slip
    against the picture.
    """
    try:
        r = subprocess.run(
            [FFPROBE, "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=nb_frames,r_frame_rate,avg_frame_rate",
             "-of", "json", str(path)],
            capture_output=True, text=True, timeout=60,
        )
        if r.returncode != 0:
            return 0.0
        streams = (json.loads(r.stdout or "{}").get("streams") or [])
        if not streams:
            return 0.0
        s = streams[0]
        fps_raw = s.get("avg_frame_rate") or s.get("r_frame_rate") or "0/1"
        num, _, den = str(fps_raw).partition("/")
        fps = float(num) / float(den or 1) if float(den or 1) else 0.0
        frames = int(s.get("nb_frames") or 0)
        if fps <= 0 or frames <= 0:
            return 0.0
        return frames / fps
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return 0.0


def _has_audio_stream(path: Path) -> bool:
    try:
        r = subprocess.run(
            [FFPROBE, "-v", "error", "-select_streams", "a:0",
             "-show_entries", "stream=codec_type", "-of", "json", str(path)],
            capture_output=True, text=True, timeout=60,
        )
        if r.returncode != 0:
            return False
        return bool((json.loads(r.stdout or "{}").get("streams") or []))
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def _audio_join_graph(parts: list[Path], durations: list[float],
                      has_audio: list[bool]) -> str:
    """Filter graph that rebuilds the joined audio on the PICTURE timeline.

    Every part's audio is decoded on its own (a standalone decode honours that
    file's AAC edit list, i.e. its encoder delay is trimmed), trimmed/padded to
    that part's exact picture length, then joined with the concat FILTER and
    encoded once. Stream-copying AAC packets instead — what ``-c copy`` on the
    concat demuxer does — re-inserts one primed AAC frame per join and lets each
    clip's audio tail overhang do the same: measured +29.3 ms per join on
    synthetic clips, and +26 ms per round here (18 rounds → the audio ends
    ~0.44 s after the picture). That accumulation IS the recurring
    "audio drifts later as the video goes on" report.
    """
    bits: list[str] = []
    labels: list[str] = []
    for i, dur in enumerate(durations):
        label = f"[aj{i}]"
        chain = (f"aresample=48000,aformat=sample_fmts=fltp:sample_rates=48000:"
                 f"channel_layouts=stereo,atrim=end={dur:.6f},asetpts=PTS-STARTPTS,"
                 f"apad=whole_dur={dur:.6f},atrim=end={dur:.6f}")
        if has_audio[i]:
            bits.append(f"[{i + 1}:a]{chain}{label}")
        else:
            # A silent part still has to occupy its own picture length.
            bits.append(f"anullsrc=channel_layout=stereo:sample_rate=48000,"
                        f"atrim=end={dur:.6f},asetpts=PTS-STARTPTS{label}")
        labels.append(label)
    bits.append(f"{''.join(labels)}concat=n={len(parts)}:v=0:a=1[aout]")
    return ";".join(bits)


def _concat_many(parts: list[Path], out: Path) -> None:
    """Concat N files in ONE ffmpeg demuxer pass: video copied, audio rebuilt.

    The old pairwise loop rewrote the growing combined.mp4 once per batch
    (quadratic disk I/O — hundreds of GB rewritten on a full map). One
    pass reads + writes the total bytes exactly once. Resume-safe: callers
    pass [existing combined.mp4, *leftover batch files].

    VIDEO is still a stream copy (no re-encode, frame timestamps untouched).
    AUDIO is NOT: see ``_audio_join_graph``. Copying each clip's AAC packets
    onto the next clip's timeline shifts the audio later by one encoder delay
    per join, which compounds over a map — the recurring late-audio report.
    """
    total_mb = sum(p.stat().st_size for p in parts) / 1024 / 1024
    print(f"\n  [Concat] {len(parts)} file(s), {total_mb:.0f} MB total "
          f"(single pass, video copy + audio rejoin)...", end=" ", flush=True)
    durations = [_picture_duration(p) for p in parts]
    has_audio = [_has_audio_stream(p) for p in parts]
    with tempfile.TemporaryDirectory() as tmp:
        lst = Path(tmp) / "files.txt"
        with open(lst, "w") as f:
            for p in parts:
                f.write(f"file '{p.resolve().as_posix()}'\n")
        if not any(has_audio):
            # Silent parts cannot drift: nothing to rebuild, keep the plain copy.
            cmd = [FFMPEG, "-y", "-f", "concat", "-safe", "0", "-i", str(lst),
                   "-c", "copy", str(out)]
        else:
            unprobed = [p.name for p, d in zip(parts, durations) if d <= 0]
            if unprobed:
                # Never fall back to the stream-copy join here: it accumulates
                # one encoder delay of audio lag per join (the drift bug).
                raise SystemExit(
                    "CONCAT_AUDIO_UNPROBED: cannot read nb_frames/fps for "
                    + ", ".join(unprobed)
                    + " — refusing the stream-copy audio join, which adds "
                      "~21 ms of audio lag per part."
                )
            graph = _audio_join_graph(parts, durations, has_audio)
            cmd = [FFMPEG, "-y", "-f", "concat", "-safe", "0", "-i", str(lst)]
            for p in parts:
                cmd += ["-i", str(p)]
            cmd += [
                "-filter_complex", graph,
                "-map", "0:v", "-map", "[aout]",
                "-c:v", "copy",
                "-c:a", "aac", "-b:a", "256k", "-ar", "48000", "-ac", "2",
                str(out),
            ]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=36000)
        if r.returncode != 0:
            print(f"\n  [CONCAT FAILED] {r.stderr[-300:]}")
            sys.exit(1)
    out_mb = out.stat().st_size / 1024 / 1024
    print(f"OK ({out_mb:.0f} MB)")


def _probe_durations_strict(files: list[Path], probe=None) -> list[float]:
    """Duration per clip, HARD-FAILING on anything unprobeable or <= 0.

    A truncated clip (the render was killed mid-write) probes as 0s. The old
    code warned and appended nothing, so the run still claimed "N rounds
    concat'd" while that round contributed zero seconds — a whole round silently
    missing from the POV (wicadia r24, 2026-11-08). Missing footage is not a
    warning: re-render the round.
    """
    probe = probe or _probe_duration
    out: list[float] = []
    bad: list[str] = []
    for f in files:
        dur = probe(f)
        if dur is None or dur <= 0:
            bad.append(f.name)
        else:
            out.append(float(dur))
    if bad:
        print("[ERROR] CONCAT_CLIP_UNREADABLE: " + ", ".join(bad)
              + " — clip is truncated/empty (usually a render killed mid-write). "
                "Delete those clips and re-render those rounds; refusing to "
                "concat a POV with missing footage.")
        raise SystemExit(1)
    return out


def repair_round_spans(per_round_ticks: dict, per_round_durations: dict,
                       shortened_rounds, *, tickrate: int = 64,
                       tolerance: float = 0.15) -> tuple[dict, list[int]]:
    """Make every round's tick span agree with its video duration (pure).

    A junction dissolve deepens the join by ``DISSOLVE_FADE_SECONDS``: the round
    loses that much footage from its tail. Older sidecars were written with the
    duration shortened but the span untouched, so the overlay mapped N ticks of
    input over N-fade seconds of video and every key press inside that round ran
    early. Repair trims the span tail instead of touching the (already baked)
    video, which makes existing renders correct without a re-concat.

    Returns ``(fixed_ticks, [rounds repaired])``.
    """
    out = {k: tuple(v) for k, v in (per_round_ticks or {}).items()}
    fixed: list[int] = []
    for raw_rn in shortened_rounds or []:
        try:
            rn = int(raw_rn)
            a, b = out[rn]
            dur = float(per_round_durations.get(rn) or per_round_durations.get(str(rn)) or 0.0)
        except (KeyError, TypeError, ValueError):
            continue
        if dur <= 0:
            continue
        implied = (b - a) / float(tickrate or 64)
        excess = implied - dur                      # positive when the span is too long
        if abs(excess) <= tolerance:
            continue
        trim = int(round(excess * tickrate))
        if trim <= 0:
            continue
        out[rn] = (a, max(a + 1, b - trim))
        fixed.append(rn)
    return out, fixed


def _parse_batches(
    folder: Path,
    combined_exists: bool = False,
    allow_gaps: bool = False,
) -> tuple[list[Path], int]:
    batch_files = sorted(
        [f for f in folder.glob("batch-*.mp4") if _BATCH_RE.match(f.name)],
        key=lambda f: int(_BATCH_RE.match(f.name).group(1)),
    )
    round_files = sorted(
        [f for f in folder.glob("round-*.mp4") if _ROUND_SEQ_RE.match(f.name)],
        key=lambda f: int(_ROUND_SEQ_RE.match(f.name).group(1)),
    )
    files = sorted(batch_files + round_files, key=lambda f: _batch_range(f)[0])
    if not files:
        raise FileNotFoundError(f"No batch-*.mp4 / round-*.mp4 files in {folder}")
    expected_start = _batch_range(files[0])[0]
    for f in files:
        start, end = _batch_range(f)
        if start > end:
            raise ValueError(f"Invalid batch range (start > end): {f.name}")
        if start < expected_start:
            raise ValueError(
                f"CONCAT_BATCH_OVERLAP: batch {f.name} starts at round {start} "
                f"but expected round {expected_start} (overlap with previous batch)"
            )
        if start > expected_start:
            if allow_gaps:
                print(
                    f"  [GAP] rounds {expected_start}-{start - 1} missing "
                    f"(--skip-failed-rounds); continuing with {f.name}"
                )
            else:
                msg = (
                    f"remaining batches not contiguous (expected {expected_start}, "
                    f"got {f.name})"
                ) if combined_exists else (
                    f"expected batch starting at round {expected_start}, "
                    f"got {f.name} (check for missing or overlapping batches)"
                )
                raise ValueError(f"CONCAT_BATCH_GAP: {msg}")
        expected_start = end + 1
    return files, _batch_range(files[0])[0]


_SEQ_RE = re.compile(r"sequence-(\d+)-tick-(\d+)-to-(\d+)\.mp4$")


def _parse_sequence_files(folder: Path, batch_files: list[Path] | None = None) -> dict | None:
    """Parse round-*-tick-START-to-END.mp4 (preferred) or legacy
    sequence-*-tick-START-to-END.mp4 files left by CSDM.

    Round number is encoded in the filename for round-* files (authoritative);
    legacy sequence-* files are paired in order with batch_files. Returns
    {per_round_ticks, per_round_durations} or None if no sequence/round files.
    """
    # Preferred: round-{rn:03d}-tick-A-to-B.mp4 (round encoded in filename)
    items = []
    for f in folder.rglob("round-*-tick-*-to-*.mp4"):
        m = _ROUND_SEQ_RE.match(f.name)
        if m:
            items.append((int(m.group(1)), int(m.group(2)), int(m.group(3)), f))
    if items:
        per_round_ticks: dict[int, tuple[int, int]] = {}
        per_round_durations: dict[int, float] = {}
        for rn, a, b, f in items:
            per_round_ticks[rn] = (a, b)
            per_round_durations[rn] = _probe_duration(f)
        print(
            f"  [seq] {len(items)} round files parsed: "
            f"{sum(per_round_durations.values()):.2f}s total across rounds"
        )
        return {"per_round_ticks": per_round_ticks, "per_round_durations": per_round_durations}

    # Legacy: sequence-{i}-tick-*.mp4 paired by order with batch_files
    seqs = []
    for f in folder.rglob("sequence-*-tick-*-to-*.mp4"):
        m = _SEQ_RE.match(f.name)
        if not m:
            continue
        seqs.append((int(m.group(1)), int(m.group(2)), int(m.group(3)), f))
    if not seqs:
        return None
    seqs.sort(key=lambda x: x[0])
    round_nums: list[int] = []
    if batch_files:
        for b in batch_files:
            m = _BATCH_RE.match(b.name)
            if not m:
                continue
            for rn in range(int(m.group(1)), int(m.group(2)) + 1):
                round_nums.append(rn)
    if not round_nums or len(seqs) != len(round_nums):
        print(
            f"  [warn] legacy sequence files ({len(seqs)}) != rounds in batches "
            f"({len(round_nums)}); keeping even-split durations"
        )
        return None
    per_round_ticks = {}
    per_round_durations = {}
    for (si, a, b, f), rn in zip(seqs, round_nums):
        per_round_ticks[rn] = (a, b)
        per_round_durations[rn] = _probe_duration(f)
    print(
        f"  [seq] {len(seqs)} legacy sequence files parsed: "
        f"{sum(per_round_durations.values()):.2f}s total across rounds"
    )
    return {"per_round_ticks": per_round_ticks, "per_round_durations": per_round_durations}


def _probe_duration(path: Path) -> float:
    r = subprocess.run(
        [FFPROBE, "-v", "quiet", "-print_format", "json",
         "-show_format", str(path)],
        capture_output=True, text=True, timeout=30,
    )
    if r.returncode != 0:
        return 0.0
    data = json.loads(r.stdout)
    return float(data.get("format", {}).get("duration", 0))


def validate_round_offsets_sidecar(
    data: dict,
    *,
    video_duration_seconds: float | None = None,
    allow_gaps: bool = False,
) -> list[str]:
    """Validate a ``*.round_offsets.json`` payload.

    Returns a list of error strings (empty = PASS). Catches the class of bugs
    where batch durations were probed from cumulative ``combined.mp4`` after
    append — sidecar claimed ~1× the real video duration and late round
    offsets landed past EOF (e.g. total 4195s / round 22 at 3093s on a
    2202s POV).
    """
    errors: list[str] = []
    if not isinstance(data, dict):
        return ["sidecar is not a JSON object"]

    try:
        total_rounds = int(data.get("total_rounds") or 0)
        total_dur = float(data.get("total_duration_seconds") or 0)
    except (TypeError, ValueError):
        return ["sidecar total_rounds/total_duration_seconds not numeric"]

    raw_offsets = data.get("round_offsets") or {}
    if not isinstance(raw_offsets, dict) or not raw_offsets:
        errors.append("round_offsets missing or empty")
        return errors

    try:
        offsets = {int(k): float(v) for k, v in raw_offsets.items()}
    except (TypeError, ValueError):
        return ["round_offsets keys/values not numeric"]

    if total_rounds and total_rounds != len(offsets):
        errors.append(
            f"total_rounds={total_rounds} but round_offsets has {len(offsets)} entries"
        )

    sorted_rns = sorted(offsets)
    if sorted_rns[0] != 1:
        msg = f"round_offsets starts at round {sorted_rns[0]} (not 1)"
        if allow_gaps:
            return errors  # expected with --skip-failed-rounds, not an error
        errors.append(msg)
    # Non-contiguous gaps (e.g. 2,4,5 where 3 is missing) are valid under --skip-failed-rounds.
    # Just check monotonic timestamps below.

    if offsets[sorted_rns[0]] < -0.01:
        errors.append(f"first round offset is negative: {offsets[sorted_rns[0]]}")
    for prev, rn in zip(sorted_rns, sorted_rns[1:]):
        if offsets[rn] + 1e-6 < offsets[prev]:
            errors.append(
                f"round_offsets not monotonic: r{prev}={offsets[prev]:.3f} > "
                f"r{rn}={offsets[rn]:.3f}"
            )

    batches = data.get("batches") or []
    if batches:
        try:
            batch_sum = sum(float(b["duration_seconds"]) for b in batches)
        except (KeyError, TypeError, ValueError):
            errors.append("batches[].duration_seconds missing or not numeric")
            batch_sum = None
        if batch_sum is not None and total_dur > 0:
            if abs(batch_sum - total_dur) > 0.5:
                errors.append(
                    f"sum(batch durations)={batch_sum:.3f}s != "
                    f"total_duration_seconds={total_dur:.3f}s"
                )

    per_durs = data.get("per_round_durations") or {}
    if per_durs and total_dur > 0:
        try:
            pr_sum = sum(float(v) for v in per_durs.values())
        except (TypeError, ValueError):
            errors.append("per_round_durations values not numeric")
            pr_sum = None
        if pr_sum is not None and abs(pr_sum - total_dur) > 0.5:
            errors.append(
                f"sum(per_round_durations)={pr_sum:.3f}s != "
                f"total_duration_seconds={total_dur:.3f}s"
            )

    # Hard gate vs the real video — this is the check that would have caught
    # the Twistzz Cache 4195s-vs-2202s sidecar corruption.
    if video_duration_seconds is not None and video_duration_seconds > 0:
        tol = max(2.0, video_duration_seconds * 0.02)
        if total_dur <= 0:
            errors.append("total_duration_seconds missing/zero while video was probed")
        elif abs(total_dur - video_duration_seconds) > tol:
            errors.append(
                f"total_duration_seconds={total_dur:.3f}s does not match video "
                f"duration={video_duration_seconds:.3f}s (tol ±{tol:.1f}s) — "
                f"sidecar is corrupt or from a different concat"
            )
        last_off = offsets[sorted_rns[-1]]
        if last_off >= video_duration_seconds:
            errors.append(
                f"last round (r{sorted_rns[-1]}) offset {last_off:.3f}s is past "
                f"video end {video_duration_seconds:.3f}s"
            )
        for rn, off in offsets.items():
            if off >= video_duration_seconds:
                errors.append(
                    f"round {rn} offset {off:.3f}s is past video end "
                    f"{video_duration_seconds:.3f}s"
                )
                break

    return errors


def concat_rounds(folder: Path, allow_gaps: bool = False) -> Path:
    voided = load_voided_rounds(folder)
    if voided and not allow_gaps:
        print(f"  [voided] rounds {sorted(voided)} skipped (tech/draw); allowing gaps")
        allow_gaps = True
    combined = folder / "combined.mp4"
    offset_path = folder / "combined.round_offsets.json"
    resuming = combined.exists()
    files, _ = _parse_batches(folder, combined_exists=resuming, allow_gaps=allow_gaps)
    new_rounds = sum(
        _batch_range(f)[1] - _batch_range(f)[0] + 1
        for f in files
    )

    print(f"Concatenating {len(files)} batch(es) ({new_rounds} rounds) -> {combined}")

    # Parse sequence/round tick spans BEFORE consuming files: the per-round
    # round-*.mp4 files get deleted as they are concatenated into combined.mp4,
    # so their tick spans must be read first.
    seq_fields = _parse_sequence_files(folder, files)
    if seq_fields:
        print(f"  [seq] per-round tick spans available ({len(seq_fields['per_round_ticks'])} rounds)")
        # Persist HLAE filename ticks before concat deletes round-*.mp4. Overlay
        # mapping must use these play windows, not analysis freeze-inclusive
        # startTick/endTick (that shift keyboard + PiPs by ~20s).
        tick_cache = folder / "combined.sequence_ticks.json"
        tick_cache.write_text(
            json.dumps(
                {
                    "per_round_ticks": {
                        str(k): list(v)
                        for k, v in seq_fields["per_round_ticks"].items()
                    },
                    "per_round_durations": {
                        str(k): round(v, 3)
                        for k, v in seq_fields["per_round_durations"].items()
                    },
                },
                indent=2,
            ),
            encoding="utf-8",
        )

    round_offsets: dict[int, float] = {}
    batch_offsets: list[dict] = []
    cumulative = 0.0

    # Resume: seed offsets/batches from the existing sidecar and set
    # cumulative from the probed combined duration so newly appended batches
    # continue the timeline instead of rewriting a partial sidecar.
    if resuming:
        cumulative = _probe_duration(combined)
        if offset_path.is_file():
            prev = json.loads(offset_path.read_text(encoding="utf-8"))
            round_offsets = {
                int(k): float(v) for k, v in (prev.get("round_offsets") or {}).items()
            }
            batch_offsets = list(prev.get("batches") or [])
            print(
                f"  [resume] seeded {len(round_offsets)} rounds from sidecar; "
                f"combined={cumulative:.2f}s"
            )
        elif cumulative > 0:
            print(
                "  [warn] resume without sidecar — cannot reconstruct offsets "
                "for rounds already inside combined.mp4"
            )

    # Probe EVERY batch before consuming any file. After rename/unlink,
    # probing `combined` would return the cumulative duration so far — which
    # for batch N>1 double-counts earlier batches into total_duration_seconds
    # and pushes later round_offsets past the end of the video
    # (e.g. round 22 at 3093s in a 2202s POV).
    durations = _probe_durations_strict(files)

    for f, dur in zip(files, durations):
        s, e = _batch_range(f)
        # Distribute this batch's duration evenly across its rounds
        per_round = dur / (e - s + 1)
        for r in range(s, e + 1):
            offset = cumulative + (r - s) * per_round
            round_offsets[r] = offset
        cumulative += dur
        batch_offsets.append({
            "batch": f.name,
            "round_start": s,
            "round_end": e,
            "duration_seconds": dur,
        })

    # Single concat-demuxer pass (stream copy). First file renames into
    # place (zero-copy); everything else appends in one ffmpeg invocation.
    # On resume combined.mp4 already holds the consumed batches (deleted
    # from disk), so only the leftover files are appended.
    if combined.exists():
        parts = [combined, *files]
        consumed = list(files)
    else:
        first, rest = files[0], files[1:]
        first.rename(combined)
        mb = combined.stat().st_size / 1024 / 1024
        print(f"  {first.name} -> {combined.name} ({mb:.0f} MB)")
        parts = [combined, *rest]
        consumed = list(rest)
    if len(parts) > 1:
        tmp = folder / "_tmp.mp4"
        _concat_many(parts, tmp)
        tmp.replace(combined)
        for f in consumed:
            f.unlink()  # consumed into combined; remaining batch-*.mp4 = not-yet-concatted (resume signal)
        mb = combined.stat().st_size / 1024 / 1024
        print(f"  {len(consumed)} file(s) appended ({mb:.0f} MB)")

    # Write round offset sidecar. When CSDM sequence files are present, parse
    # the actual per-round tick ranges and probed video durations from them —
    # this is ground truth (avoids concat's even-split approximation when
    # rounds have unequal freeze + play + death spans). Falls back to the
    # even-split `per_round` estimate above when sequences are absent.
    if seq_fields:
        per_round_ticks = seq_fields["per_round_ticks"]
        per_round_durations = seq_fields["per_round_durations"]
        seq_rounds = sorted(per_round_durations.keys())
        # On resume, only trust sequences when they cover a contiguous 1..N
        # that includes every round we already tracked — otherwise keep the
        # seeded even-split offsets for prior rounds.
        # Check if sequence files cover a contiguous range (ideal case:
        # all rounds present). With --skip-failed-rounds, early/late rounds
        # may be missing—that's OK, we still write the per-round data.
        covers_all = (
            len(seq_rounds) > 0
            and (
                seq_rounds == list(range(seq_rounds[0], seq_rounds[-1] + 1))
                or allow_gaps
            )
            and (not round_offsets or seq_rounds[-1] >= max(round_offsets))
        )
        if covers_all:
            cumulative = 0.0
            round_offsets = {}
            for rn in seq_rounds:
                round_offsets[rn] = cumulative
                cumulative += per_round_durations[rn]
            for b in batch_offsets:
                rn_start, rn_end = b["round_start"], b["round_end"]
                b["duration_seconds"] = sum(
                    per_round_durations[r] for r in range(rn_start, rn_end + 1)
                    if r in per_round_durations
                )
        else:
            print(
                "  [warn] sequence files don't cover all rounds on resume; "
                "keeping even-split / seeded offsets"
            )
            # Do NOT set seq_fields=None — still write per-round data
            # for whatever rounds we have (critical for --skip-failed-rounds)

    total_rounds = len(round_offsets)

    # Dissolve obvious-defuse round ends (crossfade into the next round).
    # Single uniform NVENC re-encode pre-scale — no stream-copy seams — so each
    # dissolve shortens the timeline by the fade and later offsets shift.
    # Marker-idempotent: concat resume reuses baked dissolves, only new
    # junctions are processed (times are always read from current offsets).
    if seq_fields:
        final_prd: dict[int, float] = dict(seq_fields["per_round_durations"])
    else:
        final_prd = {}
    if not final_prd:
        _srs = sorted(round_offsets)
        for _i, _rn in enumerate(_srs):
            _nx = _srs[_i + 1] if _i + 1 < len(_srs) else None
            final_prd[_rn] = (
                round_offsets[_nx] - round_offsets[_rn]
                if _nx is not None else cumulative - round_offsets[_rn]
            )
    _windows = load_round_windows(folder / "round_windows.json")
    _requested = sorted(
        w.number for w in _windows
        if w.trimmed and "obvious defuse trim" in (w.reason or "")
        and w.number in round_offsets
    )
    _marker_path = folder / "combined.dissolves.json"
    try:
        _raw_marker = json.loads(_marker_path.read_text(encoding="utf-8"))
        if not isinstance(_raw_marker, dict):
            raise ValueError("marker is not a JSON object")
        _done = {int(x) for x in _raw_marker.get("rounds", [])}
    except FileNotFoundError:
        _done = set()
    except (OSError, TypeError, ValueError):
        raise RuntimeError(
            f"DISSOLVE_MARKER_CORRUPT: {_marker_path} unreadable — delete it "
            f"and {combined.name} to redo concat from clips"
        )
    if not resuming:
        # A fresh build from clips cannot have baked any dissolve yet: the
        # marker belongs to a combined.mp4 that was deleted (re-render). Keeping
        # it would silently skip the dissolve on the new file.
        _done = set()
    if _requested and not set(_requested) >= _done:
        raise RuntimeError(
            f"DISSOLVE_MISMATCH: round_windows.json wants dissolves for "
            f"{_requested} but {combined.name} already dissolved {sorted(_done)}; "
            f"delete {combined.name} and {_marker_path.name} to redo concat from clips"
        )
    _new_rounds = [r for r in _requested if r not in _done]
    if _new_rounds:
        _srs = sorted(round_offsets)
        _times = []
        for r in _new_rounds:
            _nx = next((x for x in _srs if x > r), None)
            _times.append(round_offsets[_nx] if _nx is not None else cumulative)
        _tmp = folder / "_dissolve.mp4"
        _kept = dissolve_junctions(
            combined, _times, _tmp, fade_seconds=DISSOLVE_FADE_SECONDS)
        _tmp.replace(combined)
        _kept_rounds = [_new_rounds[_times.index(t)] for t in _kept]
        for r in _kept_rounds:
            final_prd[r] -= DISSOLVE_FADE_SECONDS
            # The xfade removed DISSOLVE_FADE_SECONDS from this round's tail, so
            # its playable tick span shrinks by the same amount. Leaving the span
            # untouched made the overlay map N ticks of input over N-fade seconds
            # of video: every key press inside the round ran early (up to 1.2 s),
            # which is what "the input overlay is not synced" was (2026-11-13,
            # rounds 1 and 5 of YEKINDAR Cache).
            if seq_fields:
                try:
                    a, b = seq_fields["per_round_ticks"][r]
                    # 64 tick/s is the CS2 demo rate; the span trim only needs
                    # to match the fade in ticks.
                    trim = int(round(DISSOLVE_FADE_SECONDS * 64))
                    seq_fields["per_round_ticks"][r] = (a, max(a + 1, b - trim))
                except (KeyError, TypeError, ValueError):
                    pass
        cumulative = 0.0
        for _rn in _srs:
            round_offsets[_rn] = cumulative
            cumulative += final_prd[_rn]
        for b in batch_offsets:
            _rng = list(range(b["round_start"], b["round_end"] + 1))
            if all(x in final_prd for x in _rng):
                b["duration_seconds"] = sum(final_prd[x] for x in _rng)
        _marker_path.write_text(json.dumps({
            "rounds": sorted(_done | set(_kept_rounds)),
            "fade": DISSOLVE_FADE_SECONDS,
            "total": round(cumulative, 3),
        }, indent=2), encoding="utf-8")

    payload = {
        "total_rounds": total_rounds,
        "total_duration_seconds": cumulative,
        "round_offsets": {str(k): round(v, 3) for k, v in round_offsets.items()},
        "batches": batch_offsets,
    }
    if seq_fields:
        payload["per_round_ticks"] = {
            str(k): list(v) for k, v in seq_fields["per_round_ticks"].items()
        }
        payload["per_round_durations"] = {
            str(k): round(v, 3) for k, v in final_prd.items() if k in seq_fields["per_round_durations"]
        }
    with open(offset_path, "w") as f:
        json.dump(payload, f, indent=2)
    print(f"\nRound offsets: {offset_path} ({len(round_offsets)} rounds)")

    video_dur = _probe_duration(combined)
    sidecar_errs = validate_round_offsets_sidecar(
        payload, video_duration_seconds=video_dur, allow_gaps=allow_gaps,
    )
    if sidecar_errs:
        for err in sidecar_errs:
            print(f"  [SIDECAR_INVALID] {err}")
        sys.exit(1)
    print(
        f"  [OK] sidecar validated against combined.mp4 "
        f"({video_dur:.2f}s, {len(round_offsets)} rounds)"
    )

    print(f"\nDone. {combined} ({combined.stat().st_size // 1024 // 1024} MB)")
    return combined


def _get_resolution(path: Path) -> tuple[int, int]:
    r = subprocess.run(
        [FFPROBE, "-v", "quiet", "-print_format", "json",
         "-show_streams", "-select_streams", "v:0", str(path)],
        capture_output=True, text=True, timeout=30,
    )
    if r.returncode != 0:
        return 0, 0
    data = json.loads(r.stdout)
    s = data.get("streams", [])
    return (s[0]["width"], s[0]["height"]) if s else (0, 0)


def _is_valid_video(path: Path) -> bool:
    r = subprocess.run(
        [FFPROBE, "-v", "error", "-select_streams", "v:0", str(path)],
        capture_output=True, text=True, timeout=10,
    )
    return r.returncode == 0


def _check_gpu_available() -> bool:
    """Check if GPU is available for CUDA upscaling via nvidia-smi."""
    try:
        result = subprocess.run(
            ["nvidia-smi", "--query-compute-apps=pid,process_name", "--format=csv,noheader"],
            capture_output=True, text=True, timeout=5
        )
        for line in result.stdout.strip().split('\n'):
            if 'ffmpeg' in line.lower():
                return False
        return True
    except Exception:
        # Deliberate: this is a *scheduling* hint ("is another ffmpeg using the
        # GPU?"), not a correctness gate. The encode fails loudly on its own if
        # the GPU is really unavailable, and the old silent CPU fallback is gone.
        return True


def _scale_vf_gpu(w: int, h: int) -> str:
    """GPU (CUDA) one-pass scale to target WxH, then hand frames to nvenc.

    decode (hwaccel cuda) -> scale_cuda -> hwdownload -> nvenc. The expensive
    upscale runs on the GPU (scale_cuda, lanczos — equal-or-better than spline),
    so the CPU isn't pegged by the resizer. A trailing ``hwdownload,format=nv12``
    moves the scaled frames to system memory *explicitly* before nvenc: ffmpeg's
    implicit ``auto_scale`` cannot convert CUDA->sw, so without it ffmpeg randomly
    inserts a CPU ``auto_scale`` (error -40) and the GPU path falls back to
    libx264, pegging the CPU. Scaling to an exact WxH already yields SAR 1:1, so
    no ``setsar`` filter.
    """
    return f"scale_cuda={w}:{h}:interp_algo=lanczos:format=nv12,hwdownload,format=nv12,fps=60"



def _write_filter_script(filter_complex: str) -> str:
    """Write a filter_complex string to a temp script file, return its path."""
    fd, path = tempfile.mkstemp(suffix=".txt", prefix="fcs_")
    with open(fd, "w", encoding="utf-8") as f:
        f.write(filter_complex)
    return path


def _encode_scaled(src: Path, dst: Path, w: int, h: int, scaling_mode: str) -> None:
    """Single encode: resample straight to target WxH (explicit --width/--height only).

    Never reached on the default path — the master is delivered at its capture
    resolution unless a caller asks for a specific size.
    """
    src_mb = src.stat().st_size / 1024 / 1024
    gpu_vf = _scale_vf_gpu(w, h)

    if not _check_gpu_available():
        print("\n[ERROR] GPU not available — another ffmpeg process may be holding CUDA")
        print("  Kill stale ffmpeg processes with: taskkill /f /im ffmpeg.exe")
        sys.exit(1)

    temp = dst.with_suffix(".temp.mp4")
    t0 = time.time()

    # Plain path: GPU decode -> scale_cuda -> nvenc, all in GPU memory.
    # No -pix_fmt: forcing it inserts a CPU auto_scale that can't convert
    # from the CUDA frames scale_cuda hands to nvenc.
    _how = "GPU scale_cuda lanczos + NVENC" if encode.IS_WINDOWS else "lanczos + VAAPI"
    print(f"\n  [Scale] {src_mb:.0f} MB -> {w}x{h} ({_how})...",
          end=" ", flush=True)
    if encode.IS_WINDOWS:
        cmd = [
            FFMPEG, "-y", "-hwaccel", "cuda", "-hwaccel_output_format", "cuda",
            "-i", str(src),
            "-vf", gpu_vf,
        ]
    else:
        # AMD/Intel: same resample, done on the CPU then uploaded for the VAAPI
        # encoder (there is no scale_cuda on this host and no CUDA decode).
        cmd = [
            FFMPEG, "-y", "-i", str(src),
            "-vf", f"scale={w}:{h}:flags=lanczos,setsar=1"
                   f"{encode.hw_upload()},fps=60",
        ]
    pix_args = []
    cmd += [
        # p5 not p7: scale output is mezzanine (overlay re-encodes final at
        # p7 CQ15). Same frames, faster NVENC pass.
        *encode.codec_args(encode.SCALE),
        "-profile:v", "high", *pix_args, "-level", "5.1",
        "-color_range", "tv", "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709",
        "-movflags", "+faststart",
        "-c:a", "copy", str(temp),
    ]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=SCALE_TIMEOUT_S)
    if r.returncode != 0:
        # Transient CUDA init failures are common (another process grabbing the
        # context, VRAM pressure); one retry is cheap next to giving up.
        temp.unlink(missing_ok=True)
        print(f"\n[ERROR] GPU scale failed (rc={r.returncode}): {r.stderr[-300:]}")
        print("  [Retry] second GPU attempt in 10s...", flush=True)
        time.sleep(10)
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=SCALE_TIMEOUT_S)
    if r.returncode != 0:
        temp.unlink(missing_ok=True)
        # NEVER fall back to libx264. A CPU Lanczos + libx264 -preset slow pass
        # over a 32 GB mezzanine runs at ~2 MB/s: the 2026-10-23 Senzu Dust2
        # run burned 115,000 s of CPU and would have needed ~2.5 h for a pass
        # the GPU does in ~18 min. Fail loudly so the daemon surfaces it
        # instead of silently spending an afternoon of CPU.
        print(f"\n[ERROR] GPU scale failed twice (rc={r.returncode}): {r.stderr[-400:]}")
        print("  No CPU fallback by design — check nvidia-smi / close GPU-holding apps.")
        print(f"  elapsed {time.time() - t0:.0f}s")
        sys.exit(1)
    temp.replace(dst)
    mb = dst.stat().st_size / 1024 / 1024
    print(f"OK ({time.time() - t0:.0f}s, {mb:.0f} MB)")


def ensure_round_offsets_sidecar(folder: Path) -> Path | None:
    """Write combined.round_offsets.json if it is missing but reconstructible.

    The resume path (combined.mp4 present, no clips left) used to scale and
    return *without* writing the sidecar. A run that died between building
    combined.mp4 and writing the sidecar therefore left the render permanently
    unresumable: overlay_pov needs per-round tick spans to map ticks to frames,
    refuses to guess without them, and HARD FAILs in a loop — 709 failures on
    the ZywOo ESL Pro League grand final (2026-10-12), with a combined.mp4 that
    was provably complete.

    The per-round durations cached in combined.sequence_ticks.json are written
    *before* the clips are consumed, so they are authoritative for the rounds
    now inside combined.mp4: rebuild the timeline instead of losing the render.
    """
    combined = folder / "combined.mp4"
    offset_path = folder / "combined.round_offsets.json"
    if offset_path.is_file():
        return offset_path
    if not combined.is_file():
        return None
    cache = folder / "combined.sequence_ticks.json"
    if not cache.is_file():
        return None
    try:
        data = json.loads(cache.read_text(encoding="utf-8"))
        durs = {int(k): float(v)
                for k, v in (data.get("per_round_durations") or {}).items()}
        ticks = {int(k): [int(v[0]), int(v[1])]
                 for k, v in (data.get("per_round_ticks") or {}).items()}
    except (OSError, json.JSONDecodeError, TypeError, ValueError, IndexError):
        return None
    if not durs:
        return None
    round_offsets: dict[int, float] = {}
    cumulative = 0.0
    for rn in sorted(durs):
        round_offsets[rn] = round(cumulative, 3)
        cumulative += durs[rn]
    payload = {
        "total_rounds": len(round_offsets),
        "total_duration_seconds": round(_probe_duration(combined), 3),
        "round_offsets": {str(k): v for k, v in round_offsets.items()},
        "batches": [],
        "per_round_ticks": {str(k): v for k, v in sorted(ticks.items())},
        "per_round_durations": {str(k): round(v, 3)
                                for k, v in sorted(durs.items())},
    }
    offset_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(f"  [sidecar] reconstructed {offset_path.name} from the tick cache "
          f"({len(round_offsets)} rounds, {cumulative:.1f}s)")
    return offset_path


def main() -> None:
    parser = argparse.ArgumentParser(description="Concatenate round clips into one video")
    parser.add_argument("folder", help="Folder containing batch-*.mp4 files")
    parser.add_argument("--output", "-o", help="Output path (default: folder/combined.mp4)")
    parser.add_argument(
        "--width", type=int, default=None,
        help="Target width. Omit (default) to keep the capture resolution — "
             "the master is never upscaled or stretched implicitly.",
    )
    parser.add_argument(
        "--height", type=int, default=None,
        help="Target height. Omit (default) to keep the capture resolution.",
    )
    parser.add_argument(
        "--scaling-mode",
        default="Stretched",
        help="Ignored for encode. Kept for backlog/CLI compat.",
    )
    parser.add_argument(
        "--allow-gaps",
        action="store_true",
        default=False,
        help="Allow non-contiguous round ranges (for --skip-failed-rounds). "
             "Gaps in round numbers are logged but do not abort.",
    )
    parser.add_argument(
        "--defer-scale",
        action="store_true",
        default=False,
        help="DEPRECATED no-op. combined.mp4 always stays at the capture "
             "resolution now; nothing downstream upscales it.",
    )
    args = parser.parse_args()
    if args.defer_scale:
        print("  [note] --defer-scale is a no-op: the master is never scaled")
    # A scale only happens when the caller asks for one explicitly. Both
    # dimensions are required — a single axis would silently distort.
    target = (args.width, args.height) if (args.width and args.height) else None

    folder = Path(args.folder)
    if not folder.is_dir():
        print(f"[ERROR] Folder not found: {folder}")
        sys.exit(1)

    combined = folder / "combined.mp4"
    has_clips = any(folder.glob("batch-*.mp4")) or any(folder.glob("round-*.mp4"))
    if combined.exists() and combined.stat().st_size >= 1_000_000 and not has_clips:
        # Resume path: never leave without the tick->frame sidecar. Rebuild it
        # from the tick cache when the run that built combined.mp4 died before
        # writing it (otherwise the overlay refuses and the pipeline loops).
        ensure_round_offsets_sidecar(folder)
        vid_w, vid_h = _get_resolution(combined)
        if target is None or (vid_w, vid_h) == target:
            print(f"  [Skip] combined.mp4 already {vid_w}x{vid_h}, no clips left")
            mb = combined.stat().st_size / 1024 / 1024
            print(f"\nDone. {combined} ({mb:.0f} MB)")
            return
        print(f"  [Resume scale] combined.mp4 is {vid_w}x{vid_h}, scaling to "
              f"{target[0]}x{target[1]}...")
        scaled = folder / "_scaled.mp4"
        for p in folder.glob("_scaled*"):
            if not _is_valid_video(p):
                p.unlink(missing_ok=True)
        if not scaled.exists():
            _encode_scaled(combined, scaled, target[0], target[1], args.scaling_mode)
        scaled.replace(combined)
        mb = combined.stat().st_size / 1024 / 1024
        print(f"\nDone. {combined} ({mb:.0f} MB)")
        return

    try:
        combined = concat_rounds(folder, allow_gaps=args.allow_gaps)
    except FileNotFoundError as e:
        print(f"[ERROR] {e}")
        sys.exit(1)

    # No scale unless the caller explicitly asked for a target size: the master
    # is delivered at whatever CS2 rendered. Resampling it here bought nothing
    # the game had not already done and cost a full GPU encode of the mezzanine.
    vid_w, vid_h = _get_resolution(combined)
    if target is None:
        print(f"\n  [No scale] Master kept at capture resolution {vid_w}x{vid_h}")
    elif (vid_w, vid_h) == target:
        print(f"\n  [Skip scale] Already {vid_w}x{vid_h}")
    else:
        scaled = folder / "_scaled.mp4"
        if scaled.exists() and not _is_valid_video(scaled):
            print(f"\n  [Cleanup] Removing corrupt {scaled.name}")
            scaled.unlink()
        if not scaled.exists():
            _encode_scaled(combined, scaled, target[0], target[1], args.scaling_mode)
        scaled.replace(combined)

    if args.output:
        output = Path(args.output)
        output.parent.mkdir(parents=True, exist_ok=True)
        combined.replace(output)

    mb = combined.stat().st_size / 1024 / 1024
    print(f"\nDone. {combined} ({mb:.0f} MB)")


if __name__ == "__main__":
    main()
