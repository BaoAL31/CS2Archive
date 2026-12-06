"""Stream CS2 startmovie TGA frames into a GPU encoder while capture runs.

Why this exists (measured 2026-12-04 on the Arch/RX 9060 XT box):

* TGA capture to either SSD collapses to 8-13 fps once the drive's write cache
  fills; a 24-round job would write ~600 GB of 14.7 MB uncompressed frames.
* TGA capture to /dev/shm sustains ~40 fps, but 32 GB of RAM cannot hold more
  than one round's frames.
* JPEG capture is flat 11 fps on *any* target: the engine's JPEG encoder is the
  wall, so it is not a fix.

This module consumes frames as CS2 writes them: each TGA is a fixed 18-byte
header followed by raw BGRA pixels, so the header is dropped and the remaining
bytes go straight into ffmpeg's ``rawvideo`` input. ffmpeg encodes with VAAPI
(~138 fps at 1440p, measured) and the source frame is unlinked immediately.
Peak staging footprint is a few seconds of frames, not a whole match.

No fallback: a dropped frame, a failed encode or a missing WAV is a hard
failure. The CSDM-side patch in ``capture_tmpfs.py`` skips CSDM's own batch-end
encode of any sequence whose streamed mp4 already exists, and waits for the
``.cs2archive-streaming-done`` marker before its raw-file cleanup runs.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from cs2archive.config import settings
from cs2archive.csdm_segments import linux_video, stream_output_params

# CSDM writes <n>-sequence%08d.tga (starting at 00000000) into a timestamped
# directory under csgo/csdm/movie, and <n>-sequence.wav under csgo/movie/<ts>.
FRAME_RE = re.compile(r"^(?P<seq>\d+)-sequence(?P<index>\d{8})\.tga$")
TGA_HEADER = 18
# Payload copy buffer: one allocation reused for every frame instead of a fresh
# ~5-15 MB bytes object per frame (400+ MB/s of churn at 1440p).
_COPY_BUF = bytearray(1 << 20)
# ``os.splice`` moves the payload from the TGA's page cache straight into
# ffmpeg's stdin pipe — no user-space copy at all. It is the whole point of the
# drainer being fast: at 1280x960 that is 4.9 MB/frame, 55+ frames/s.
# Probed once; if the kernel refuses, the buffered loop below is used instead
# (logged, never silent).
_SPLICE_OK: bool | None = None
SENTINEL = ".cs2archive-streaming"
DONE = ".cs2archive-streaming-done"
# A complete encode is judged by playability, not by size: PiP flight clips are
# rendered at the *displayed* PiP size (540x304 for a 960-tall POV), where 200
# frames of gameplay legitimately land under 1 MB. A fixed 1 MB floor marked
# those "encode failed (rc=0)" and aborted the whole flight batch (2026-12-06).
MIN_MP4 = 16_384
POLL = 0.2
QUIET_SECONDS = 20.0
ENCODE_TIMEOUT = 900


def _mp4_playable(path: Path) -> bool:
    """A cached streamed MP4 must be complete, not just non-empty.

    A killed ffmpeg leaves a large MP4 with no moov atom. Reusing that file
    makes concat fail much later, after the render folder has been marked done.
    """
    try:
        r = subprocess.run(
            [settings.ffprobe_exe, "-v", "error", "-show_entries",
             "format=duration", "-of", "default=nw=1:nk=1", str(path)],
            capture_output=True, text=True, timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0 and bool((r.stdout or "").strip())


def _copy_to_pipe(src_fd: int, dst_fd: int, count: int) -> None:
    """Move ``count`` bytes from ``src_fd`` into pipe ``dst_fd``.

    ``os.splice`` takes the payload straight from the TGA's page cache into
    ffmpeg's stdin with no user-space copy — the whole reason this drainer is
    fast (4.9 MB/frame, 55+ frames/s at 1280x960). The buffered loop is the
    fallback when the kernel refuses (probed once, logged, never silent).
    """
    global _SPLICE_OK
    remaining = int(count)
    if _SPLICE_OK is not False:
        try:
            while remaining > 0:
                n = os.splice(src_fd, dst_fd, remaining)
                if n == 0:
                    raise RuntimeError(
                        f"splice short copy: {remaining} bytes left")
                remaining -= n
            _SPLICE_OK = True
            return
        except (OSError, AttributeError) as exc:
            if _SPLICE_OK:
                raise
            print(f"  [stream] splice unavailable ({exc}); using read/write",
                  flush=True)
            _SPLICE_OK = False
    _copy_via_buffer(src_fd, dst_fd, remaining)


def _copy_via_buffer(src_fd: int, dst_fd: int, count: int) -> None:
    view = memoryview(_COPY_BUF)
    remaining = int(count)
    while remaining > 0:
        want = min(len(view), remaining)
        # readv() fills the reused buffer directly; no per-frame bytes object.
        got = os.readv(src_fd, [view[:want]])
        if not got:
            raise RuntimeError(f"short read: {remaining} bytes left")
        chunk = view[:got]
        while chunk:
            chunk = chunk[os.write(dst_fd, chunk):]
        remaining -= got


@dataclass
class _SeqState:
    number: int
    start_tick: int
    end_tick: int
    proc: subprocess.Popen | None = None
    next_index: int = 0
    # Wall clock of the first and last frame CS2 handed us. Capture rate is then
    # MEASURED (frames/s over the capture window) instead of inferred from the
    # job's wall time, which is dominated by Steam/CS2 launch and demo load.
    first_frame_at: float | None = None
    last_frame_at: float | None = None
    last_new: float = field(default_factory=time.monotonic)
    log: Path | None = None
    done: bool = False
    wav_path: Path | None = None
    wav_bytes_at_open: int = 0

    @property
    def output_name(self) -> str:
        return f"sequence-{self.number}-tick-{self.start_tick}-to-{self.end_tick}.mp4"

    @property
    def expected_frames(self) -> int:
        """Frames startmovie emits for an inclusive start/end tick window."""
        return max(0, int(self.end_tick) - int(self.start_tick) + 1)


class StreamCapture:
    """Background TGA-drainer for one CSDM render job.

    ``sequences`` is the list of CSDM sequence dicts (number/startTick/endTick)
    from the ``--config-file`` payload, so output names match CSDM's own
    ``sequence-N-tick-A-to-B.mp4`` exactly and the existing round renamer works
    unchanged.
    """

    def __init__(
        self,
        output_dir: Path,
        sequences: list[dict] | None,
        *,
        fps: int,
        width: int,
        height: int,
        capture_root: Path,
    ) -> None:
        self.output_dir = Path(output_dir).resolve()
        # The CLI --event rounds path has no local config file: CSDM publishes
        # its own resolved windows to this file when it sees our sentinel.
        self._seq_file = self.output_dir / ".cs2archive-sequences.json"
        # CSDM's CLI path writes each job into a UUID subfolder; its published
        # payload tells us where the mp4s must land for CSDM's skip check.
        self.mp4_dir = self.output_dir
        self._need_sequences = not sequences
        self.sequences = [
            _SeqState(int(s["number"]), int(s["startTick"]), int(s["endTick"]))
            for s in sorted(sequences or [], key=lambda s: int(s["number"]))
        ]
        self.fps = int(fps)
        self.width = int(width)
        self.height = int(height)
        self.capture_root = Path(capture_root).resolve()
        # CSDM strips the leading csdm/ from the frame dir when locating the
        # startmovie WAV: <stage>/csdm/movie/<ts> -> <stage>/movie/<ts>.
        self.wav_root = self.capture_root.parent.parent / "movie"
        self.frame_bytes = TGA_HEADER + width * height * 4
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.error: BaseException | None = None
        self.fed = 0
        self._sentinel = self.output_dir / SENTINEL
        self._done_marker = self.output_dir / DONE

    @property
    def enabled(self) -> bool:
        return os.name != "nt" and not os.environ.get("CS2ARCHIVE_NO_STREAM_ENCODE")

    def start(self) -> None:
        if not self.enabled:
            return
        if self.capture_root.is_symlink():
            self.capture_root = self.capture_root.resolve()
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self._done_marker.unlink(missing_ok=True)
        # A hard-killed previous run leaves the published windows AND its old
        # UUID output folder behind. If we read that stale file, we reuse the
        # old mp4 paths and never drain this run's frames: CSDM then batch-
        # encodes the whole job into RAM. Always let CSDM republish it.
        self._seq_file.unlink(missing_ok=True)
        self._sentinel.write_text("cs2archive streaming encoder\n", encoding="utf-8")
        self._thread = threading.Thread(
            target=self._run, name="cs2-stream-encode", daemon=True
        )
        self._thread.start()
        print(f"  [stream] VAAPI encoder draining TGA frames from {self.capture_root}",
              flush=True)

    def stop(self, timeout: float = ENCODE_TIMEOUT + 60) -> None:
        """Stop the drainer and wait for the final sequence to finish."""
        if self._thread is None:
            return
        self._stop.set()
        self._thread.join(timeout=timeout)
        if self._thread.is_alive():
            self._kill_children()
            raise RuntimeError("stream encoder did not finish before the timeout")
        self._sentinel.unlink(missing_ok=True)
        self._done_marker.unlink(missing_ok=True)
        self._seq_file.unlink(missing_ok=True)
        if self.error is not None:
            raise RuntimeError(f"stream encoder failed: {self.error}") from self.error
        print(f"  [stream] done: {self.fed} frames encoded on GPU, TGA staging freed",
              flush=True)

    def _kill_children(self) -> None:
        for seq in self.sequences:
            proc = seq.proc
            if proc is not None and proc.poll() is None:
                proc.kill()
                proc.wait(timeout=10)

    # ── frame discovery ────────────────────────────────────────────────
    def _frames(self) -> dict[int, list[tuple[int, Path]]]:
        found: dict[int, list[tuple[int, Path]]] = {}
        if not self.capture_root.is_dir():
            return found
        for path in self.capture_root.iterdir():
            if not path.is_dir():
                continue
            for frame in path.iterdir():
                m = FRAME_RE.match(frame.name)
                if not m:
                    continue
                found.setdefault(int(m.group("seq")), []).append(
                    (int(m.group("index")), frame)
                )
        for items in found.values():
            items.sort()
        return found

    def _wav(self, seq: int, frame_dirs: list[Path]) -> Path | None:
        name = f"{seq}-sequence"
        for root in (self.wav_root, self.capture_root):
            for directory in frame_dirs:
                for ext in (".wav", ".WAV"):
                    candidate = root / directory.name / (name + ext)
                    if candidate.is_file() and candidate.stat().st_size > 44:
                        return candidate
        # Some CSDM versions put the WAV next to the frames.
        for directory in frame_dirs:
            for ext in (".wav", ".WAV"):
                candidate = directory / (name + ext)
                if candidate.is_file() and candidate.stat().st_size > 44:
                    return candidate
        return None

    # ── encoder lifecycle ──────────────────────────────────────────────
    def _start_ffmpeg(self, seq: _SeqState, wav: Path) -> None:
        codec, _ = linux_video()
        cmd = [
            settings.ffmpeg_exe, "-hide_banner", "-loglevel", "warning", "-y",
            # CS2's TGA pixels are RGBA bytes mislabelled BGRA; declaring
            # rgba here swaps R/B for free (see stream_output_params).
            "-f", "rawvideo", "-pix_fmt", "rgba",
            "-s", f"{self.width}x{self.height}", "-framerate", str(self.fps),
            "-i", "pipe:0", "-i", str(wav),
        ]
        # Same VAAPI qp and R/B swap as CSDM's own batch encode, so the streamed
        # mezzanine is bitstream-compatible with the fallback path.
        if codec == "h264_vaapi":
            cmd += ["-c:v", codec] + stream_output_params(codec).split()
        else:
            cmd += ["-c:v", "libx264", "-preset", "medium",
                    "-pix_fmt", "yuv420p"] + stream_output_params().split()
        cmd += ["-c:a", "aac", "-b:a", "256k", str(self.mp4_dir / seq.output_name)]
        self.mp4_dir.mkdir(parents=True, exist_ok=True)
        # CSDM writes <n>-sequence.wav *while* the sequence records, so this
        # opens a partial file with a placeholder header. ffmpeg reads it once
        # and stops at that EOF, which leaves the muxed audio a fraction of the
        # picture length (measured: 8.67s / 555 frames -> 1.14s of audio) and
        # lets any ``-shortest`` consumer crop the clip to it. Remember the size
        # so _finish can tell whether the WAV grew and remux if it did.
        try:
            seq.wav_bytes_at_open = wav.stat().st_size
            seq.wav_path = wav
        except OSError:
            seq.wav_bytes_at_open = 0
            seq.wav_path = None
        seq.log = self.mp4_dir / f".stream-{seq.number}.log"
        seq.proc = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
            stderr=seq.log.open("wb"),
        )

    def _feed(self, seq: _SeqState, frames: list[tuple[int, Path]]) -> bool:
        """Feed every complete, in-order frame available. Returns progress."""
        progress = False
        by_index = dict(frames)
        while True:
            path = by_index.get(seq.next_index)
            if path is None:
                break
            try:
                if path.stat().st_size != self.frame_bytes:
                    break  # still being written
                assert seq.proc is not None and seq.proc.stdin is not None
                src_fd = os.open(path, os.O_RDONLY)
                try:
                    header = os.read(src_fd, TGA_HEADER)
                    # TGA: idLength=0, cmapType=0, imageType=2 (uncompressed
                    # true-colour), 32bpp. Anything else needs a real decoder.
                    if (len(header) != TGA_HEADER or header[2] != 2
                            or header[1] != 0 or header[16] != 32):
                        raise RuntimeError(
                            f"unexpected TGA header in {path}: {header.hex()}"
                        )
                    # Header is consumed above; splice the payload straight into
                    # ffmpeg's stdin (no user-space copy).
                    _copy_to_pipe(src_fd, seq.proc.stdin.fileno(),
                                  self.width * self.height * 4)
                finally:
                    os.close(src_fd)
            except (BrokenPipeError, OSError) as exc:
                raise RuntimeError(
                    f"ffmpeg stopped accepting frames for sequence {seq.number}: {exc}"
                ) from exc
            path.unlink(missing_ok=True)
            now = time.monotonic()
            if seq.first_frame_at is None:
                seq.first_frame_at = now
            seq.last_frame_at = now
            seq.next_index += 1
            seq.last_new = now
            self.fed += 1
            progress = True
            if self.fed % 200 == 0:
                print(f"  [stream] sequence {seq.number}: {self.fed} frames "
                      f"encoded and freed", flush=True)
        return progress

    def _finish(self, seq: _SeqState) -> None:
        proc = seq.proc
        if proc is None:
            raise RuntimeError(f"sequence {seq.number} had no encoder process")
        assert proc.stdin is not None
        try:
            proc.stdin.close()
        except BrokenPipeError:
            pass
        rc = proc.wait(timeout=ENCODE_TIMEOUT)
        if proc.stderr is not None:
            proc.stderr.close()
        out = self.mp4_dir / seq.output_name
        log = seq.log.read_text(errors="replace")[-2000:] if seq.log else ""
        if (rc != 0 or not out.is_file() or out.stat().st_size < MIN_MP4
                or not _mp4_playable(out)):
            raise RuntimeError(
                f"sequence {seq.number} encode failed (rc={rc}, "
                f"output={out}, frames={seq.next_index}): {log}"
            )
        if seq.log:
            seq.log.unlink(missing_ok=True)
        self._remux_audio_if_wav_grew(seq, out)
        seq.done = True
        print(f"  [stream] sequence {seq.number}: {seq.next_index} frames -> "
              f"{out.name} ({out.stat().st_size / 1e6:.0f} MB)"
              + self._capture_rate_note(seq), flush=True)

    @staticmethod
    def _capture_rate_note(seq: _SeqState) -> str:
        """How fast CS2 actually produced frames, e.g. ``[capture 41.7 fps]``.

        This is the one number that says whether capture is at the game's
        ceiling or waiting on us: compare it with what CS2 renders unaided at
        the same resolution.
        """
        if seq.first_frame_at is None or seq.last_frame_at is None:
            return ""
        span = seq.last_frame_at - seq.first_frame_at
        frames = max(0, seq.next_index - 1)
        if span <= 0.0 or frames <= 0:
            return ""
        return f"  [capture {frames / span:.1f} fps over {span:.1f}s]"

    def _remux_audio_if_wav_grew(self, seq: _SeqState, out: Path) -> None:
        """Replace the partial-audio track once CSDM has finished the WAV.

        The live encoder opened the WAV mid-write (see ``_start_ffmpeg``), so
        its audio is only as long as the file was at that moment. By the time
        the sequence's frames are all fed, ``endmovie`` has completed it: copy
        the video bitstream and re-encode the audio from the complete WAV.
        Never silent: a remux that fails is reported with both sizes.
        """
        wav = seq.wav_path
        if wav is None:
            return
        try:
            now = wav.stat().st_size
        except OSError as exc:
            raise RuntimeError(
                f"sequence {seq.number}: completed WAV disappeared before remux: {wav}"
            ) from exc
        if now <= seq.wav_bytes_at_open + 65536:
            return
        tmp = out.with_name(out.stem + ".remux.mp4")
        cmd = [
            settings.ffmpeg_exe, "-hide_banner", "-loglevel", "error", "-y",
            "-i", str(out), "-i", str(wav),
            "-map", "0:v", "-map", "1:a", "-c:v", "copy",
            "-c:a", "aac", "-b:a", "256k", str(tmp),
        ]
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        except (OSError, subprocess.TimeoutExpired) as exc:
            tmp.unlink(missing_ok=True)
            raise RuntimeError(
                f"sequence {seq.number}: audio remux failed ({exc}); refusing "
                f"partial audio ({seq.wav_bytes_at_open} of {now} WAV bytes)"
            ) from exc
        if result.returncode != 0 or not tmp.is_file() or tmp.stat().st_size < MIN_MP4:
            detail = result.stderr.strip()[-400:]
            tmp.unlink(missing_ok=True)
            raise RuntimeError(
                f"sequence {seq.number}: audio remux failed "
                f"(rc={result.returncode}); refusing partial audio "
                f"({seq.wav_bytes_at_open} of {now} WAV bytes): {detail}"
            )
        tmp.replace(out)
        print(f"  [stream] sequence {seq.number}: audio re-muxed from the completed "
              f"WAV ({seq.wav_bytes_at_open} -> {now} bytes)", flush=True)

    def _cleanup_frames(self, seq: _SeqState) -> None:
        for path in self.capture_root.glob(f"*/{seq.number}-sequence*.tga"):
            path.unlink(missing_ok=True)
        for path in self.wav_root.glob(f"*/{seq.number}-sequence.wav"):
            path.unlink(missing_ok=True)

    # ── main loop ──────────────────────────────────────────────────────
    def _load_sequences(self) -> None:
        deadline = time.monotonic() + 300
        while time.monotonic() < deadline:
            if self._seq_file.is_file():
                try:
                    payload = json.loads(self._seq_file.read_text(encoding="utf-8"))
                    if isinstance(payload, dict):
                        self.mp4_dir = Path(payload["outputFolderPath"])
                        payload = payload["sequences"]
                except (OSError, ValueError):
                    time.sleep(POLL)
                    continue
                self.sequences = [
                    _SeqState(int(s["number"]), int(s["startTick"]),
                              int(s["endTick"]))
                    for s in sorted(payload, key=lambda s: int(s["number"]))
                ]
                if not self.sequences:
                    raise RuntimeError("CSDM published no sequences to stream")
                print(f"  [stream] {len(self.sequences)} sequence(s) from CSDM",
                      flush=True)
                return
            if self._stop.is_set():
                # Stopped (batch aborted) before CSDM ever published. Reporting
                # the 300s timeout here hid the real cause: the sentinel was not
                # where CSDM looks for it, so nothing was ever published.
                raise RuntimeError(
                    f"CSDM never published its sequence windows — the streaming "
                    f"sentinel at {self._sentinel} was not seen "
                    f"(it must sit in dirname of CSDM's outputFolderPath)"
                )
            time.sleep(POLL)
        raise RuntimeError("CSDM did not publish its sequence windows within 300s")

    def _run(self) -> None:
        try:
            if self._need_sequences:
                self._load_sequences()
            cs_was_up = self._cs2_running()
            for seq in self.sequences:
                out = self.mp4_dir / seq.output_name
                if (out.is_file() and out.stat().st_size >= MIN_MP4
                        and _mp4_playable(out)):
                    print(f"  [stream] sequence {seq.number}: reusing streamed mp4",
                          flush=True)
                    seq.done = True
                    self._cleanup_frames(seq)
                    continue
                if out.is_file():
                    print(f"  [stream] sequence {seq.number}: discarding incomplete mp4 "
                          f"({out.name})", flush=True)
                    out.unlink(missing_ok=True)
                while not self._stop.is_set():
                    frames = self._frames()
                    mine = frames.get(seq.number, [])
                    their = frames.get(seq.number + 1, [])
                    if seq.proc is None:
                        dirs = [p.parent for _, p in mine]
                        wav = self._wav(seq.number, dirs)
                        if wav is None or not mine:
                            time.sleep(POLL)
                            continue
                        self._start_ffmpeg(seq, wav)
                        cs_was_up = True
                    self._feed(seq, mine)
                    quiet = time.monotonic() - seq.last_new
                    # A new sequence means the engine has finished this one.
                    # For the FINAL sequence CS2 does not reliably execute the
                    # injected quit on Linux, so waiting for the process to
                    # exit killed ffmpeg after QUIET_SECONDS and left an MP4
                    # with no moov atom. The exact tick span is authoritative:
                    # once every expected TGA has been fed, close stdin and
                    # finalise. The quiet timer remains a bounded stall escape.
                    complete = seq.next_index >= seq.expected_frames
                    if their or complete or (
                        cs_was_up and not self._cs2_running() and quiet > 2
                    ):
                        break
                    if quiet > QUIET_SECONDS:
                        if seq is self.sequences[-1]:
                            # The last window runs past the demo's final tick
                            # (CSDM pads the round end), so the engine stops
                            # emitting at EOF and, with no successor to signal
                            # completion, never reports it. Finalise on the
                            # frames that exist — the requested tail does not —
                            # but say the shortfall out loud: a silently
                            # truncated round is how a whole round goes missing.
                            print(
                                f"  [stream] sequence {seq.number}: engine stopped at "
                                f"{seq.next_index} of {seq.expected_frames} expected "
                                f"frames (demo EOF, window padded past tickCount) — "
                                f"finalising the frames that exist", flush=True)
                            break
                        raise RuntimeError(
                            f"sequence {seq.number} stalled: no new frame for "
                            f"{quiet:.0f}s ({seq.next_index} frames fed)"
                        )
                    time.sleep(POLL)
                # stop() can arrive before the first frame (CSDM failed to
                # launch, or a test called it immediately). Never synthesise a
                # failure for a sequence that was never started.
                if not seq.done and seq.proc is not None:
                    self._finish(seq)
                    self._cleanup_frames(seq)
            if all(seq.done for seq in self.sequences):
                self._done_marker.write_text("ok\n", encoding="utf-8")
            self._sentinel.unlink(missing_ok=True)
        except BaseException as exc:  # surfaced by stop(), never swallowed here
            self.error = exc
            self._kill_children()
            self._sentinel.unlink(missing_ok=True)

    @staticmethod
    def _cs2_running() -> bool:
        try:
            for pid in Path("/proc").iterdir():
                if not pid.name.isdigit():
                    continue
                comm = pid / "comm"
                if comm.is_file() and comm.read_text().strip() == "cs2":
                    return True
        except OSError:
            return False
        return False
