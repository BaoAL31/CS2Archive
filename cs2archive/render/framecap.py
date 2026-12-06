"""Direct frame capture out of CS2 (Linux) — the mirv_streams-shaped backend.

Why this exists: ``startmovie`` re-encodes and writes every frame as an
uncompressed TGA. Measured 2026-12-04 on the Arch box that caps at 8-13 fps to
SSD (drive write cache) and ~40 fps to tmpfs, and a 24-round job writes ~600 GB;
``capture_tmpfs``/``stream_encoder`` exist to shovel those TGAs somewhere before
they fill a volume. This backend removes the TGAs instead: the frame CS2 just
rendered goes straight into ffmpeg, the way HLAE's ``mirv_streams`` does it on
Windows.

How the frame is identified (measured 2026-12-06, round 1 of
``liquid-vs-bc-game-nuke``): while a movie records, CS2 reads every rendered
frame back with ``vkCmdCopyImageToBuffer`` (extent == render size) to encode the
TGA — exactly one call per frame CSDM's own encode produced, 1465 == 1465 — and
none while the demo is paused. So the readback call is a frame-exact "this is a
recorded frame" marker, and the present that follows carries that frame.

Pieces:

* ``tools/framecap/framecap_layer.c`` — an implicit Vulkan layer loaded into the
  game (same mechanism CSDM uses for its in-game overlay). It counts the
  engine's readbacks, copies the following presented image into host memory and
  writes one record per frame into a FIFO.
* this module — installs the layer, hands it the FIFOs and drains them into the
  same ``sequence-N-tick-A-to-B.mp4`` files CSDM produces, so nothing
  downstream changes.

A FIFO, not shared memory: the game runs inside Steam's pressure-vessel
container, where ``/dev/shm`` is private, while paths under /home are handed to
the container by ``sniper-gamescope.sh``. A blocking pipe is also the
backpressure we want — the game can never run more than a pipe buffer ahead of
the encoder, and no frame is dropped.
"""
from __future__ import annotations

import os
import struct
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from cs2archive.config import settings
from cs2archive.csdm_segments import linux_video, stream_output_params
from cs2archive.render.stream_encoder import DONE, SENTINEL, _mp4_playable

# ── wire format (mirrors tools/framecap/framecap_proto.h) ───────────────────
FRAME_MAGIC = 0x57415246  # 'FRAW'
FRAME_HEADER_BYTES = 40
FRAME_HEADER_FORMAT = "<IIQqIIII"
assert struct.calcsize(FRAME_HEADER_FORMAT) == FRAME_HEADER_BYTES

CTL_ON = b"1"
CTL_OFF = b"0"

# producer error codes
ERROR_NAMES = {
    1: "the layer could not open the frame fifo",
    2: "the frame fifo broke (drainer gone?)",
    3: "the swapchain resolution changed mid-render",
    4: "a vulkan copy failed inside the game",
    5: "the drainer stalled",
}

ENV_MODE = "CS2ARCHIVE_FRAMECAP_MODE"
ENV_LOG = "CS2ARCHIVE_FRAMECAP_LOG"
ENV_ENABLE = "ENABLE_CS2ARCHIVE_FRAMECAP"
ENV_DISABLE = "DISABLE_CS2ARCHIVE_FRAMECAP"
LAYER_NAME = "VK_LAYER_CS2ARCHIVE_framecap"
LAYER_SO = "libcs2archive_framecap.so"
LAYER_MANIFEST = "cs2archive_framecap.json"

# VkFormat -> ffmpeg rawvideo pixel format. CS2's Linux swapchain is
# R8G8B8A8_SRGB on RADV (measured); the other byte orders are accepted so a
# driver swap cannot silently colour-mirror the capture.
VK_FORMAT_PIX_FMT = {
    37: "rgba",        # VK_FORMAT_R8G8B8A8_UNORM
    43: "rgba",        # VK_FORMAT_R8G8B8A8_SRGB
    44: "bgra",        # VK_FORMAT_B8G8R8A8_UNORM
    50: "bgra",        # VK_FORMAT_B8G8R8A8_SRGB
    97: "x2bgr10le",   # VK_FORMAT_A2B10G10R10_UNORM_PACK32 (HDR swapchain)
}

REPO_ROOT = Path(__file__).resolve().parents[2]
LAYER_SRC_DIR = REPO_ROOT / "tools" / "framecap"
SHIM_SO = "libcs2archive_framecap_shim.so"
LAYER_BUILD = LAYER_SRC_DIR / "build" / LAYER_SO
SHIM_BUILD = LAYER_SRC_DIR / "build" / SHIM_SO

POLL = 0.01
QUIET_SECONDS = 30.0
ENCODE_TIMEOUT = 900
MIN_MP4 = 16_384


def stage_root() -> Path:
    """Directory both the container and this process can reach."""
    return Path(os.environ.get("CS2ARCHIVE_CAPTURE_STAGE")
                or "/home/bao/cs2archive-capture" ) / "framecap"


def enabled() -> bool:
    """Is the direct-capture backend selected?

    Opt-in for now: it is verified in-process (the layer captures CS2's frames,
    the shim stops the TGA writes, the readback marker matches CSDM's own frame
    count 1465==1465) but a full pipeline render has not been signed off on this
    box yet, so the TGA drainer stays the default until it is.
    ``CS2ARCHIVE_NO_FRAMECAP=1`` forces the old backend even when this is on.
    """
    if os.name == "nt" or os.environ.get("CS2ARCHIVE_NO_FRAMECAP"):
        return False
    return os.environ.get("CS2ARCHIVE_FRAMECAP") == "1"


# ── layer installation ──────────────────────────────────────────────────────
def ensure_layer_so() -> Path:
    """Build the layer if the binary is missing or older than its sources."""
    source = LAYER_SRC_DIR / "framecap_layer.c"
    header = LAYER_SRC_DIR / "framecap_proto.h"
    if not source.is_file():
        raise FileNotFoundError(f"framecap layer source missing: {source}")
    if (LAYER_BUILD.is_file()
            and LAYER_BUILD.stat().st_mtime >= source.stat().st_mtime
            and LAYER_BUILD.stat().st_mtime >= header.stat().st_mtime):
        return LAYER_BUILD
    LAYER_BUILD.parent.mkdir(parents=True, exist_ok=True)
    cmd = ["gcc", "-shared", "-fPIC", "-O2", "-Wall", "-Wextra",
           "-Wno-unused-parameter", "-Wno-missing-field-initializers",
           "-I", str(LAYER_SRC_DIR), "-o", str(LAYER_BUILD), str(source), "-ldl"]
    print(f"  [framecap] building capture layer: {' '.join(cmd)}")
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0 or not LAYER_BUILD.is_file():
        raise RuntimeError(
            f"framecap layer build failed (rc={result.returncode}): "
            f"{result.stderr.strip()[-800:]}"
        )
    return LAYER_BUILD


def _compile(output: Path, source: Path, headers: list[Path]) -> Path:
    newest = max([source.stat().st_mtime] + [h.stat().st_mtime for h in headers])
    if output.is_file() and output.stat().st_mtime >= newest:
        return output
    output.parent.mkdir(parents=True, exist_ok=True)
    cmd = ["gcc", "-shared", "-fPIC", "-O2", "-Wall", "-Wextra",
           "-Wno-unused-parameter", "-Wno-missing-field-initializers",
           "-I", str(LAYER_SRC_DIR), "-o", str(output), str(source), "-ldl"]
    print(f"  [framecap] building {output.name}: {' '.join(cmd)}")
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0 or not output.is_file():
        raise RuntimeError(
            f"{output.name} build failed (rc={result.returncode}): "
            f"{result.stderr.strip()[-800:]}")
    return output


def ensure_shim_so() -> Path:
    """Build the LD_PRELOAD shim that sends startmovie's TGAs to /dev/null."""
    source = LAYER_SRC_DIR / "framecap_shim.c"
    if not source.is_file():
        raise FileNotFoundError(f"framecap shim source missing: {source}")
    return _compile(SHIM_BUILD, source, [])


def layer_dir(csgo: Path) -> Path:
    """Where CSDM already points the Vulkan loader for its own layer."""
    return Path(csgo).resolve() / "csdm" / "vulkan"


def install_layer(csgo: Path) -> Path:
    """Copy the built layer plus its manifest where the loader looks."""
    so = ensure_layer_so()
    target_dir = layer_dir(csgo)
    manifests = target_dir / "implicit_layer.d"
    manifests.mkdir(parents=True, exist_ok=True)
    target_so = target_dir / LAYER_SO
    if (not target_so.is_file()
            or target_so.stat().st_mtime < so.stat().st_mtime
            or target_so.stat().st_size != so.stat().st_size):
        target_so.write_bytes(so.read_bytes())
    # The loader only enables an implicit layer whose enable_environment is
    # satisfied (measured 2026-12-06: without one it discovers the manifest and
    # then never inserts the layer). The variable is exported by the game's own
    # launch wrapper — see ensure_launch_preload — because CSDM's long-lived
    # server process, not the CLI we spawn, is what launches CS2.
    manifest = {
        "file_format_version": "1.2.0",
        "layer": {
            "name": LAYER_NAME,
            "type": "GLOBAL",
            "library_path": str(target_so),
            "api_version": "1.3.0",
            "implementation_version": "1",
            "description": "cs2archive direct frame capture",
            "enable_environment": {ENV_ENABLE: "1"},
            "disable_environment": {ENV_DISABLE: "1"},
        },
    }
    path = manifests / LAYER_MANIFEST
    text = __import__("json").dumps(manifest, indent=2)
    if not path.is_file() or path.read_text(encoding="utf-8") != text:
        path.write_text(text, encoding="utf-8")
    return path


def install_shim(csgo: Path) -> Path:
    """Copy the shim somewhere LD_PRELOAD can actually use it.

    Not the game directory: ``LD_PRELOAD`` separates entries on spaces *and*
    colons with no escaping, so a path through ".../Counter-Strike Global
    Offensive/..." can never be preloaded (measured 2026-12-06: ld.so truncated
    it to "Offensive/game/..." and ignored it). The stage root has no spaces.
    """
    del csgo  # the destination is stage_root(); kept for call-site symmetry
    shim = ensure_shim_so()
    target = stage_root() / SHIM_SO
    target.parent.mkdir(parents=True, exist_ok=True)
    if (not target.is_file()
            or target.stat().st_mtime < shim.stat().st_mtime
            or target.stat().st_size != shim.stat().st_size):
        target.write_bytes(shim.read_bytes())
    return target


# The launcher CSDM uses instead of Steam's runtime entry point. It is
# machine-local (not in this repo), so the preload is injected idempotently and
# loudly skipped when the anchor moves — same convention as the CSDM patches in
# capture_tmpfs.py.
_PRELOAD_ANCHOR = 'exec "$GS" "${ARGS[@]}" -- "$REAL" "$@"'


_PRELOAD_MARKER = "# cs2archive: preload the frame-capture shim"


def _preload_block(shim: Path, conf: Path) -> str:
    # Unconditional preload: the shim is inert unless a render wrote the config
    # file, and this script is only used for CSDM's own game launches. The
    # config path rides along because CSDM's long-lived server process (not the
    # CLI we spawn) launches CS2, so nothing of ours can set the game's env.
    return (
        _PRELOAD_MARKER + " (it points\n"
        "# startmovie's TGA frame writes at /dev/null; the Vulkan layer owns the frames).\n"
        f'export {ENV_ENABLE}=1\n'
        f'export CS2ARCHIVE_FRAMECAP_CONF="{conf}"\n'
        f'export LD_PRELOAD="{shim}${{LD_PRELOAD:+:$LD_PRELOAD}}"\n'
    )


def ensure_launch_preload(shim: Path | None = None,
                          script: Path | None = None) -> Path | None:
    """Teach the gamescope launcher to preload the shim. Returns the script."""
    shim = shim or (stage_root() / SHIM_SO)
    block = _preload_block(shim, config_paths(Path(settings.cs2_cfg_dir).parent)[1])
    script = script or launch_script()
    if script is None or not script.is_file():
        print("  [framecap] no CSDM Steam-runtime wrapper found — startmovie will keep "
              "writing TGAs", file=sys.stderr)
        return None
    text = script.read_text(encoding="utf-8")
    if block in text:
        return script
    if text.count(_PRELOAD_ANCHOR) != 1:
        print(f"  [framecap] {script.name} does not match the pinned exec line — "
              f"startmovie will keep writing TGAs", file=sys.stderr)
        return script
    if _PRELOAD_MARKER in text:
        # Replace an older block (stale path / missing config export).
        start = text.index(_PRELOAD_MARKER)
        text = text[:start] + text[text.index(_PRELOAD_ANCHOR, start):]
    script.write_text(text.replace(_PRELOAD_ANCHOR, block + _PRELOAD_ANCHOR),
                      encoding="utf-8")
    print(f"  [framecap] patched {script.name} to preload the capture shim")
    return script


def launch_script() -> Path | None:
    """The Steam-runtime wrapper CSDM launches, per its own settings."""
    import json

    settings_path = Path.home() / ".csdm" / "settings.json"
    try:
        payload = json.loads(settings_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    value = (payload.get("playback") or {}).get("cs2SteamRuntimeScriptPath")
    return Path(value) if value else None


def config_paths(csgo: Path) -> list[Path]:
    """Every place the layer/shim look for the render's config.

    Both libraries resolve "framecap.conf next to my own .so" (see
    framecap_conf.h), and the two libraries are installed in different
    directories: the layer in the game's Vulkan layer dir (where CSDM points the
    loader), the shim in the space-free stage root (LD_PRELOAD cannot take the
    game path). Writing both keeps the handshake free of environment variables,
    which is the only thing that works here: CSDM's long-lived server process
    launches CS2, so the render's environment never reaches the game.
    """
    return [layer_dir(csgo) / "framecap.conf", stage_root() / "active.conf"]


def config_path(csgo: Path) -> Path:
    """The canonical config path (the layer's copy)."""
    return config_paths(csgo)[0]


def clear_stale_conf(csgo: Path) -> list[Path]:
    """Delete config a previous run left behind, returning what was removed.

    The render launcher preloads the shim into **every** CS2 launch, and the shim
    is inert only while no config file exists. A config orphaned by a killed
    framecap render therefore points that launch's ``startmovie`` TGA writes at
    /dev/null while the TGA drainer waits for frames that can never appear: the
    render hangs with no error and no output (2026-12-06, cost an hour of
    "CSDM startup race" hunting). Called before every render that is NOT using
    the framecap backend.
    """
    removed: list[Path] = []
    for path in config_paths(csgo):
        if path.exists():
            path.unlink(missing_ok=True)
            removed.append(path)
    return removed


def launch_env(csgo: Path, *, fifo: Path, ctl: Path, log: Path,
               mode: str = "capture") -> dict[str, str]:
    """Environment for the CSDM process; CS2 inherits it.

    CSDM spawns the game with ``{...process.env, ...layer_env}`` and *prepends*
    its own layer directory to ``VK_ADD_IMPLICIT_LAYER_PATH``, so our entry
    survives; our manifest also sits inside the directory CSDM adds to
    ``XDG_DATA_DIRS``, the loader's second lookup path.
    """
    install_layer(csgo)
    shim = install_shim(csgo)
    ensure_launch_preload(shim)
    manifest_dir = layer_dir(csgo) / "implicit_layer.d"
    existing = os.environ.get("VK_ADD_IMPLICIT_LAYER_PATH")
    # Best-effort: CSDM already exports its own manifest dir (which contains
    # ours) and prepends anything it finds here. The config file, not the
    # environment, is what actually drives the layer.
    return {
        "VK_ADD_IMPLICIT_LAYER_PATH":
            f"{manifest_dir}:{existing}" if existing else str(manifest_dir),
        ENV_MODE: mode,
        ENV_LOG: str(log),
    }


# ── drainer ─────────────────────────────────────────────────────────────────
@dataclass
class _SeqState:
    number: int
    start_tick: int
    end_tick: int
    proc: subprocess.Popen | None = None
    fed: int = 0
    done: bool = False
    last_frame: float = field(default_factory=time.monotonic)

    @property
    def output_name(self) -> str:
        return f"sequence-{self.number}-tick-{self.start_tick}-to-{self.end_tick}.mp4"

    @property
    def expected_frames(self) -> int:
        return max(0, int(self.end_tick) - int(self.start_tick) + 1)


class FrameCapture:
    """Drain the layer's frame FIFO into one mp4 per CSDM sequence.

    Same contract as ``stream_encoder.StreamCapture``: ``start()`` before CSDM
    launches, ``stop()`` after, ``error`` carries the failure and ``stop()``
    raises it. Output names match CSDM's own so the existing renamers and the
    resume checks keep working.
    """

    def __init__(self, output_dir: Path, sequences: list[dict] | None, *,
                 fps: int, width: int, height: int, csgo: Path,
                 capture_root: Path | None = None) -> None:
        self.csgo = Path(csgo).resolve()
        self.output_dir = Path(output_dir).resolve()
        self.mp4_dir = self.output_dir
        self.fps = int(fps)
        self.width = int(width)
        self.height = int(height)
        self.frame_bytes = self.width * self.height * 4
        self.sequences = [
            _SeqState(int(s["number"]), int(s["startTick"]), int(s["endTick"]))
            for s in sorted(sequences or [], key=lambda s: int(s["number"]))
        ]
        self._need_sequences = not sequences
        self._seq_file = self.output_dir / ".cs2archive-sequences.json"
        self.capture_root = Path(capture_root or "").resolve() if capture_root else None
        self.run_dir = stage_root() / f"{os.getpid()}"
        self.fifo_path = self.run_dir / "frames.fifo"
        self.ctl_path = self.run_dir / "ctl.fifo"
        self.log_path = self.run_dir / "framecap.log"
        self.fed = 0
        self.error: BaseException | None = None
        self._rfd = -1
        self._cfd = -1
        self._self_w = -1
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._index = 0  # which sequence the stream is currently filling
        self.pix_fmt = "rgba"

    # -- lifecycle ------------------------------------------------------
    def env(self, csgo: Path) -> dict[str, str]:
        """Launch environment for CSDM (and therefore CS2)."""
        return launch_env(csgo, fifo=self.fifo_path, ctl=self.ctl_path,
                          log=self.log_path)

    def start(self) -> None:
        self.run_dir.mkdir(parents=True, exist_ok=True)
        # CSDM must not encode the sequences itself (its TGA frames never hit a
        # disk) and must wait for us before its cleanup phase: same sentinel
        # handshake the TGA drainer uses.
        self.output_dir.mkdir(parents=True, exist_ok=True)
        (self.output_dir / DONE).unlink(missing_ok=True)
        self._seq_file.unlink(missing_ok=True)
        (self.output_dir / SENTINEL).write_text("cs2archive framed capture\n", encoding="utf-8")
        for stale in self.mp4_dir.glob("sequence-*.part.mp4"):
            stale.unlink(missing_ok=True)
        # The layer and the shim are discovered by every CS2 launch (CSDM's
        # long-lived server spawns the game, so our environment never reaches
        # it); this file is the whole handshake.
        body = (f"active=1\nfifo={self.fifo_path}\nctl={self.ctl_path}\n"
                f"log={self.log_path}\nmode=capture\n")
        for path in config_paths(self.csgo):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(body, encoding="utf-8")
        for path in (self.fifo_path, self.ctl_path):
            if path.exists():
                path.unlink()
            os.mkfifo(path, 0o600)
        self.log_path.write_text("", encoding="utf-8")
        # Read end first: the layer's open never sees ENXIO for the frames, and
        # holding our own write end keeps the stream alive between writers.
        self._rfd = os.open(self.fifo_path, os.O_RDONLY | os.O_NONBLOCK)
        self._self_w = os.open(self.fifo_path, os.O_WRONLY | os.O_NONBLOCK)
        # O_RDWR: opening the control fifo for writing blocks without a reader.
        self._cfd = os.open(self.ctl_path, os.O_RDWR | os.O_NONBLOCK)
        os.write(self._cfd, CTL_ON)
        self._thread = threading.Thread(target=self._run, name="cs2-framecap", daemon=True)
        self._thread.start()
        print(f"  [framecap] draining CS2 frames from {self.fifo_path}", flush=True)

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=ENCODE_TIMEOUT + 120)
        for fd in (self._cfd, self._rfd, self._self_w):
            try:
                if fd >= 0:
                    os.close(fd)
            except OSError:
                pass
        self._cfd = self._rfd = self._self_w = -1
        for path in config_paths(self.csgo):
            path.unlink(missing_ok=True)
        if self.error is not None:
            raise RuntimeError(f"framecap failed: {self.error}") from self.error
        print(f"  [framecap] done: {self.fed} frames captured straight from CS2", flush=True)

    # -- reading --------------------------------------------------------
    def _read_exact(self, count: int) -> bytes | None:
        """Blocking read of ``count`` bytes; None once the run should stop."""
        buf = bytearray()
        quiet_since = time.monotonic()
        while len(buf) < count:
            if not buf and self.error is None and self._index >= len(self.sequences) \
                    and self.sequences:
                return None
            if self._stop.is_set() and not buf:
                return None
            try:
                chunk = os.read(self._rfd, count - len(buf))
            except (BlockingIOError, InterruptedError):
                chunk = b""
            if chunk:
                buf += chunk
                quiet_since = time.monotonic()
                continue
            if time.monotonic() - quiet_since > QUIET_SECONDS:
                return bytes(buf) if buf else None
            time.sleep(0.002)
        return bytes(buf)

    def _run(self) -> None:
        try:
            while not self._stop.is_set():
                head = self._read_exact(FRAME_HEADER_BYTES)
                if head is None:
                    break
                if len(head) < FRAME_HEADER_BYTES:
                    raise RuntimeError(
                        f"frame fifo ended mid-header ({len(head)} of {FRAME_HEADER_BYTES} bytes)")
                magic, nbytes, frame_id, mono_ns, w, h, vk_fmt, _pad = struct.unpack(
                    FRAME_HEADER_FORMAT, head)
                if magic != FRAME_MAGIC:
                    raise RuntimeError(f"frame fifo desynced (magic {magic:#x})")
                if (w, h) != (self.width, self.height) or nbytes != self.frame_bytes:
                    raise RuntimeError(
                        f"frame {frame_id} is {w}x{h}/{nbytes}B, expected "
                        f"{self.width}x{self.height}/{self.frame_bytes}B")
                fmt = VK_FORMAT_PIX_FMT.get(vk_fmt)
                if fmt is None:
                    raise RuntimeError(
                        f"swapchain VkFormat {vk_fmt} has no rawvideo pixel format "
                        f"(known: {sorted(VK_FORMAT_PIX_FMT)})")
                self.pix_fmt = fmt
                payload = self._read_exact(self.frame_bytes)
                if payload is None or len(payload) != self.frame_bytes:
                    raise RuntimeError(
                        f"frame {frame_id} truncated "
                        f"({0 if payload is None else len(payload)} of {self.frame_bytes} bytes)")
                self._feed(payload)
        except BaseException as exc:  # surfaced by stop()
            self.error = exc
            self._kill_encoders()
        finally:
            self._finish_current()
            if self.error is None and self.sequences and all(
                    seq.fed == 0 for seq in self.sequences):
                self.error = RuntimeError(
                    "no frames were captured: the capture layer did not run "
                    f"(see {self.log_path})")
            (self.output_dir / SENTINEL).unlink(missing_ok=True)
            if self.error is None:
                (self.output_dir / DONE).write_text("ok\n", encoding="utf-8")

    # -- per-sequence encoding -----------------------------------------
    def _sequence(self) -> _SeqState | None:
        if self._need_sequences and not self.sequences:
            self.sequences = self._published_sequences()
        if self._index >= len(self.sequences):
            return None
        return self.sequences[self._index]

    def _published_sequences(self) -> list[_SeqState]:
        """CSDM publishes its resolved windows for the CLI ``--event`` path."""
        deadline = time.monotonic() + 900
        while time.monotonic() < deadline:
            if self._seq_file.is_file():
                import json

                payload = json.loads(self._seq_file.read_text(encoding="utf-8"))
                self.mp4_dir = Path(payload.get("outputFolderPath") or self.output_dir)
                return [
                    _SeqState(int(s["number"]), int(s["startTick"]), int(s["endTick"]))
                    for s in sorted(payload["sequences"], key=lambda s: int(s["number"]))
                ]
            if self._stop.wait(0.1):
                break
        raise RuntimeError(
            f"CSDM never published its sequence windows ({self._seq_file})")

    def _feed(self, payload: bytes) -> None:
        seq = self._sequence()
        if seq is None:
            raise RuntimeError(
                f"captured frame {self.fed} after the last sequence "
                f"({len(self.sequences)} sequences expected)")
        if seq.proc is None:
            self._start_encoder(seq)
        try:
            assert seq.proc is not None and seq.proc.stdin is not None
            seq.proc.stdin.write(payload)
            seq.proc.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            raise RuntimeError(
                f"ffmpeg stopped accepting frames for sequence {seq.number}: {exc}") from exc
        seq.fed += 1
        seq.last_frame = time.monotonic()
        self.fed += 1
        if self.fed % 200 == 0:
            print(f"  [framecap] sequence {seq.number}: {seq.fed} frames encoded",
                  flush=True)
        if seq.fed == seq.expected_frames:
            self._finish(seq)
            self._index += 1

    def _start_encoder(self, seq: _SeqState) -> None:
        codec, _ = linux_video()
        part = self.mp4_dir / (seq.output_name + ".part.mp4")
        cmd = [
            settings.ffmpeg_exe, "-hide_banner", "-loglevel", "warning", "-y",
            "-f", "rawvideo", "-pix_fmt", self.pix_fmt,
            "-s", f"{self.width}x{self.height}", "-framerate", str(self.fps),
            "-i", "pipe:0",
        ]
        if codec == "h264_vaapi":
            cmd += ["-c:v", codec] + stream_output_params(codec).split()
        else:
            cmd += ["-c:v", "libx264", "-preset", "medium", "-pix_fmt", "yuv420p"] \
                + stream_output_params().split()
        # Audio is muxed from the completed WAV afterwards: CSDM writes it while
        # the sequence records, so opening it here would capture a fraction of
        # the picture (measured 1.14s of audio on an 8.67s capture).
        cmd += ["-an", str(part)]
        self.mp4_dir.mkdir(parents=True, exist_ok=True)
        seq.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)

    def _finish(self, seq: _SeqState) -> None:
        if seq.done:
            return
        part = self.mp4_dir / (seq.output_name + ".part.mp4")
        if seq.proc is not None:
            assert seq.proc.stdin is not None
            try:
                seq.proc.stdin.close()
            except BrokenPipeError:
                pass
            stderr = seq.proc.stderr.read().decode("utf-8", "replace")[-1500:] \
                if seq.proc.stderr else ""
            rc = seq.proc.wait(timeout=ENCODE_TIMEOUT)
            seq.proc = None
        else:
            stderr, rc = "", 0
        out = self.mp4_dir / seq.output_name
        if not part.is_file():
            raise RuntimeError(f"sequence {seq.number}: encoder produced nothing ({stderr})")
        wav = self._settled_wav(seq.number)
        if wav is None:
            raise RuntimeError(
                f"sequence {seq.number}: no completed startmovie WAV found — refusing to "
                f"ship a silent clip ({part})")
        cmd = [
            settings.ffmpeg_exe, "-hide_banner", "-loglevel", "error", "-y",
            "-i", str(part), "-i", str(wav),
            "-map", "0:v", "-map", "1:a", "-c:v", "copy",
            "-c:a", "aac", "-b:a", "256k", str(out),
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
        if (result.returncode != 0 or not out.is_file()
                or out.stat().st_size < MIN_MP4 or not _mp4_playable(out)):
            part.unlink(missing_ok=True)
            raise RuntimeError(
                f"sequence {seq.number}: audio mux failed (rc={result.returncode}): "
                f"{result.stderr.strip()[-500:]}")
        part.unlink(missing_ok=True)
        seq.done = True
        print(f"  [framecap] sequence {seq.number}: {seq.fed} frames -> "
              f"{out.name} ({out.stat().st_size / 1e6:.0f} MB)", flush=True)

    def _settled_wav(self, number: int) -> Path | None:
        """Wait until startmovie has closed the sequence's WAV.

        The last frame is captured the moment the engine reads it back, which is
        *before* endmovie flushes and closes the audio file. Muxing a WAV that is
        still growing would truncate the sound (measured earlier: 1.14s of audio
        behind an 8.67s picture).
        """
        deadline = time.monotonic() + 120
        last_size = -1
        stable_since = 0.0
        while time.monotonic() < deadline:
            wav = self._wav(number)
            size = wav.stat().st_size if wav is not None else -1
            if size != last_size:
                last_size, stable_since = size, time.monotonic()
            elif size > 44 and time.monotonic() - stable_since > 0.5:
                return wav
            time.sleep(0.1)
        return self._wav(number)

    def _wav(self, number: int) -> Path | None:
        """The completed ``<n>-sequence.wav`` CSDM's startmovie wrote."""
        roots = []
        if self.capture_root is not None:
            roots.append(self.capture_root)
        csgo = Path(settings.cs2_cfg_dir).parent
        roots += [csgo / "movie", csgo / "csdm" / "movie",
                  stage_root().parent / "movie", stage_root().parent / "csdm" / "movie"]
        name = f"{number}-sequence.wav"
        best: tuple[float, Path] | None = None
        for root in roots:
            if not root.is_dir():
                continue
            candidates = list(root.glob(f"*/{name}")) + list(root.glob(name))
            for candidate in candidates:
                try:
                    st = candidate.stat()
                except OSError:
                    continue
                if st.st_size <= 44:
                    continue
                if best is None or st.st_mtime > best[0]:
                    best = (st.st_mtime, candidate)
        return best[1] if best else None

    def _finish_current(self) -> None:
        if self._need_sequences and not self.sequences:
            return  # CSDM never published: nothing was ever started
        seq = self._sequence()
        if seq is None or seq.done or seq.proc is None:
            return
        # The last window runs past the demo's final tick (CSDM pads the round
        # end), so the engine stops emitting at EOF and no successor signals
        # completion. Finalise on the frames that exist — but say the shortfall
        # out loud: a silently truncated round is how a whole round goes missing.
        print(f"  [framecap] sequence {seq.number}: engine stopped at {seq.fed} of "
              f"{seq.expected_frames} expected frames (demo EOF, window padded past "
              f"tickCount) — finalising the frames that exist", flush=True)
        self._finish(seq)

    def _kill_encoders(self) -> None:
        for seq in self.sequences:
            proc = seq.proc
            if proc is not None and proc.poll() is None:
                proc.kill()
                proc.wait(timeout=10)
