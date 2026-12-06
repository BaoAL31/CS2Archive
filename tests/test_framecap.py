"""Tests for the direct frame-capture backend (cs2archive/render/framecap.py).

The Vulkan layer itself needs a live CS2 to exercise, but its wire format, the
config file both libraries read, and the whole drainer -> ffmpeg -> mp4 path can
be tested here with a fake producer writing the same records the layer writes.
"""
from __future__ import annotations

import fcntl
import os
import struct
import subprocess
import threading
import time
from pathlib import Path

import pytest

from cs2archive.render import framecap

# 320x240: the hardware encoder refuses anything smaller (measured: 64x48 ->
# "Invalid argument" from h264_vaapi), and the drainer must run the real
# delivery profile, not a libx264 stand-in.
WIDTH, HEIGHT = 320, 240
# Noise, not a gradient: a flat 320x240 clip encodes to ~3 KB, below the
# 16 KB floor that stops a broken encode from shipping.
PIXELS = os.urandom(WIDTH * HEIGHT * 4)


def _write_wav(path: Path, seconds: float, rate: int = 44100) -> None:
    frames = int(rate * seconds)
    data = b"\x00\x00" * frames
    header = struct.pack("<4sI4s4sIHHIIHH4sI", b"RIFF", 36 + len(data), b"WAVE",
                         b"fmt ", 16, 1, 2, rate, rate * 4, 4, 16, b"data", len(data))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(header + data)


def test_frame_header_matches_the_c_struct():
    assert framecap.FRAME_HEADER_BYTES == 40
    assert struct.calcsize(framecap.FRAME_HEADER_FORMAT) == framecap.FRAME_HEADER_BYTES


def test_config_keys_match_the_c_parser(tmp_path):
    """The layer and the shim read these exact keys (framecap_conf.h)."""
    header = (framecap.LAYER_SRC_DIR / "framecap_conf.h").read_text(encoding="utf-8")
    for key in ("active", "fifo", "ctl", "log", "mode"):
        assert f'strcmp(line, "{key}")' in header, key
    csgo = tmp_path / "csgo"
    assert framecap.config_paths(csgo)[0] == csgo / "csdm" / "vulkan" / "framecap.conf"


def test_manifest_has_no_enable_env_without_a_launcher(tmp_path):
    """The manifest must ship an enable_environment (the loader ignores implicit
    layers without one) whose variable the launcher exports."""
    manifest = framecap.install_layer(tmp_path / "csgo")
    text = manifest.read_text(encoding="utf-8")
    assert framecap.ENV_ENABLE in text
    assert "libcs2archive_framecap.so" in text


def test_launch_preload_writes_both_exports(tmp_path):
    script = tmp_path / "sniper-gamescope.sh"
    script.write_text("set -e\nexec \"$GS\" \"${ARGS[@]}\" -- \"$REAL\" \"$@\"\n", encoding="utf-8")
    shim = tmp_path / "shim.so"
    shim.write_bytes(b"x")
    framecap.ensure_launch_preload(shim, script)
    text = script.read_text(encoding="utf-8")
    assert f'export LD_PRELOAD="{shim}' in text
    assert f"export {framecap.ENV_ENABLE}=1" in text
    assert "CS2ARCHIVE_FRAMECAP_CONF" in text
    # idempotent: a second pass does not stack another block
    framecap.ensure_launch_preload(shim, script)
    assert script.read_text(encoding="utf-8").count("export LD_PRELOAD=") == 1


def _fake_producer(fifo: Path, frames: int, stop: threading.Event) -> None:
    """What the Vulkan layer does: one record per presented movie frame."""
    deadline = time.monotonic() + 10
    fd = -1
    while fd < 0 and time.monotonic() < deadline:
        try:
            fd = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
        except OSError:
            time.sleep(0.02)
    assert fd >= 0, "drainer never opened the fifo"
    # Blocking from here: a full pipe must push back (a short write would split
    # a record in half, which the drainer rightly refuses as truncated).
    flags = fcntl.fcntl(fd, fcntl.F_GETFL, 0)
    fcntl.fcntl(fd, fcntl.F_SETFL, flags & ~os.O_NONBLOCK)
    try:
        for index in range(frames):
            header = struct.pack(framecap.FRAME_HEADER_FORMAT, framecap.FRAME_MAGIC,
                                 len(PIXELS), index, time.monotonic_ns(), WIDTH, HEIGHT, 43, 0)
            os.write(fd, header + PIXELS)
    finally:
        os.close(fd)


@pytest.mark.skipif(subprocess.run(["which", "ffmpeg"], capture_output=True).returncode != 0,
                    reason="ffmpeg not installed")
def test_drainer_produces_a_sequence_mp4(tmp_path, monkeypatch):
    monkeypatch.setenv("CS2ARCHIVE_CAPTURE_STAGE", str(tmp_path / "stage"))
    fps = 60
    frames = 60
    out = tmp_path / "render"
    out.mkdir()
    _write_wav(tmp_path / "stage" / "movie" / "2026_01_01_00_00_00" / "1-sequence.wav",
               frames / fps)
    cap = framecap.FrameCapture(out, [{"number": 1, "startTick": 100,
                                       "endTick": 100 + frames - 1}],
                                fps=fps, width=WIDTH, height=HEIGHT,
                                csgo=tmp_path / "csgo",
                                capture_root=tmp_path / "stage" / "movie")
    cap.start()
    stop = threading.Event()
    producer = threading.Thread(target=_fake_producer, args=(cap.fifo_path, frames, stop),
                               daemon=True)
    producer.start()
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline and cap.fed < frames:
        time.sleep(0.05)
    cap.stop()
    producer.join(timeout=5)

    produced = out / f"sequence-1-tick-100-to-{100 + frames - 1}.mp4"
    assert produced.is_file(), list(out.iterdir())
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-count_frames", "-select_streams", "v:0",
         "-show_entries", "stream=nb_read_frames,width,height", "-of", "csv=p=0",
         str(produced)], capture_output=True, text=True)
    assert str(frames) in probe.stdout and f"{WIDTH},{HEIGHT}" in probe.stdout
    audio = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a:0",
                            "-show_entries", "stream=codec_name", "-of", "csv=p=0",
                            str(produced)], capture_output=True, text=True)
    assert "aac" in audio.stdout


def test_zero_frames_is_a_loud_failure(tmp_path, monkeypatch):
    monkeypatch.setenv("CS2ARCHIVE_CAPTURE_STAGE", str(tmp_path / "stage"))
    out = tmp_path / "render"
    out.mkdir()
    cap = framecap.FrameCapture(out, [{"number": 1, "startTick": 1, "endTick": 10}],
                                fps=60, width=WIDTH, height=HEIGHT, csgo=tmp_path / "csgo")
    cap.start()
    # stop() is the failure channel: nothing is ever reported as "clean" when no
    # frame reached the encoder (the CS2 DM run still "succeeds" and would ship a
    # round that was never captured).
    with pytest.raises(RuntimeError, match="no frames were captured"):
        cap.stop()

def test_stale_conf_is_removed_for_a_non_framecap_render(tmp_path, monkeypatch):
    """A config orphaned by a killed run would silently starve the TGA drainer."""
    from cs2archive.render import framecap

    stage = tmp_path / "stage"
    layer = tmp_path / "layer"
    stage.mkdir()
    layer.mkdir()
    monkeypatch.setattr(framecap, "config_paths",
                        lambda _csgo: [layer / "framecap.conf",
                                       stage / "active.conf"])
    (stage / "active.conf").write_text("active=1\n", encoding="utf-8")
    removed = framecap.clear_stale_conf(tmp_path)
    assert [p.name for p in removed] == ["active.conf"]
    assert not (stage / "active.conf").exists()
    assert framecap.clear_stale_conf(tmp_path) == []
