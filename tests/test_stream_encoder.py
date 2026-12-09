"""Linux TGA -> GPU streaming capture (the 40 fps RAM path).

Regression cover for the two things that broke while building it: CSDM's CLI
path nests each job in a UUID folder, and its minified bundle shadows the path
module as ``p`` inside the functions we patch.
"""
from __future__ import annotations

import os
import struct
import time
import wave
from pathlib import Path

import pytest

from cs2archive import csdm_segments
from cs2archive.render import capture_tmpfs, stream_encoder as se

pytestmark = pytest.mark.skipif(os.name == "nt", reason="Linux CSDM capture path")


def test_stream_encode_converts_rgb_to_yuv_on_the_cpu():
    """The driver's RGB->NV12 conversion sprays chroma specks (measured).

    ``hwupload,scale_vaapi=format=nv12`` produced dark-purple 1x2 px dashes
    across smooth sky gradients, reproducibly, while the same frame converted
    in swscale and the same round captured through libx264 were clean. So the
    conversion stays on the CPU and the frames are uploaded afterwards.
    """
    params = csdm_segments.stream_output_params("h264_vaapi")
    # BGRA-labelled bytes are declared rgba into ffmpeg, so no colorchannelmixer.
    assert "colorchannelmixer" not in params
    assert "scale_vaapi" not in params
    assert "scale=in_range=pc:out_range=tv:out_color_matrix=bt709" in params
    assert "format=nv12,hwupload" in params
    # Delivery tags must be explicit, or the stream inherits the TGA's gbr/pc.
    assert "-color_range tv" in params and "-colorspace bt709" in params
    # CSDM's own TGA decode still needs the explicit swap.
    assert "colorchannelmixer" in csdm_segments.capture_output_params("h264_vaapi")


def test_csdm_stream_patch_is_idempotent_and_uses_no_shadowed_path(tmp_path, monkeypatch):
    app = tmp_path / "app"
    app.mkdir(parents=True)
    server = app / "server.js"
    server.write_text(
        capture_tmpfs._STREAM_I_ANCHOR
        + "\n"
        + capture_tmpfs._STREAM_GI_ANCHOR
        + "\n"
        + capture_tmpfs._STREAM_OM_ANCHOR
        + "\n"
        + capture_tmpfs._STREAM_EF_ANCHOR
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(capture_tmpfs.settings, "csdm_cmd", str(tmp_path / "csdm"))

    capture_tmpfs.ensure_csdm_stream_patch()
    once = server.read_text(encoding="utf-8")
    capture_tmpfs.ensure_csdm_stream_patch()
    assert server.read_text(encoding="utf-8") == once
    assert all(p in once for _, p in (
        (capture_tmpfs._STREAM_I_ANCHOR, capture_tmpfs._STREAM_I_PATCHED),
        (capture_tmpfs._STREAM_GI_ANCHOR, capture_tmpfs._STREAM_GI_PATCHED),
        (capture_tmpfs._STREAM_OM_ANCHOR, capture_tmpfs._STREAM_OM_PATCHED),
        (capture_tmpfs._STREAM_EF_ANCHOR, capture_tmpfs._STREAM_EF_PATCHED),
    ))
    assert "outputFolderPath:__cs2aOut" in once  # CLI UUID subfolder + config-file session dir
    assert "dirname(t.outputFolderPath)" in once
    # `p` is shadowed by `game:p` in _I and by destructuring in gI/eF.
    assert "p.default.join" not in once
    assert (app / "server.js.cs2archive-stream-bak").is_file()


def _tga(width: int, height: int) -> bytes:
    header = struct.pack(
        "<BBBHHBHHHHBB", 0, 0, 2, 0, 0, 0, 0, 0, width, height, 32, 0x20
    )
    assert len(header) == se.TGA_HEADER
    return header + bytes((0, 255, 0, 255)) * (width * height)


def test_stream_encoder_embeds_frames_and_frees_the_stage(tmp_path, monkeypatch):
    width = height = 128  # VAAPI's minimum H.264 width on this box is 96
    root = tmp_path / "stage"
    frames_dir = root / "csdm" / "movie" / "2026_12_04_00_00_00"
    wav_dir = root / "movie" / "2026_12_04_00_00_00"
    frames_dir.mkdir(parents=True)
    wav_dir.mkdir(parents=True)
    for i in range(4):
        (frames_dir / f"1-sequence{i:08d}.tga").write_bytes(_tga(width, height))
    with wave.open(str(wav_dir / "1-sequence.wav"), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(48000)
        wav.writeframes(b"\0" * 4800)

    out = tmp_path / "out"
    cap = se.StreamCapture(
        out,
        [{"number": 1, "startTick": 100, "endTick": 200}],
        fps=60, width=width, height=height, capture_root=frames_dir.parent,
    )
    monkeypatch.setattr(se, "QUIET_SECONDS", 1)
    monkeypatch.setattr(se, "MIN_MP4", 0)
    cap._cs2_running = staticmethod(lambda: False)
    cap.start()
    deadline = time.monotonic() + 30
    while cap.fed < 4 and time.monotonic() < deadline:
        time.sleep(0.05)
    cap.stop(timeout=120)

    assert cap.error is None
    assert cap.fed == 4
    video = out / "sequence-1-tick-100-to-200.mp4"
    assert video.is_file() and video.stat().st_size > 0
    assert not list(frames_dir.glob("*.tga"))
    assert not (out / se.SENTINEL).exists()
    assert not (out / se.DONE).exists()


def test_failed_completed_wav_remux_is_not_a_partial_audio_fallback(
    tmp_path, monkeypatch,
):
    from types import SimpleNamespace
    from subprocess import CompletedProcess

    cap = se.StreamCapture(
        tmp_path, [{"number": 1, "startTick": 100, "endTick": 200}],
        fps=64, width=128, height=128, capture_root=tmp_path,
    )
    out = tmp_path / "sequence-1-tick-100-to-200.mp4"
    out.write_bytes(b"x" * se.MIN_MP4)
    wav = tmp_path / "1-sequence.wav"
    wav.write_bytes(b"w" * 200_000)
    seq = SimpleNamespace(
        number=1, wav_path=wav, wav_bytes_at_open=10_000,
    )
    monkeypatch.setattr(
        se.subprocess, "run",
        lambda *a, **k: CompletedProcess(a, 1, stderr="bad wav"),
    )
    with pytest.raises(RuntimeError, match="refusing partial audio"):
        cap._remux_audio_if_wav_grew(seq, out)
    assert not out.with_name(out.stem + ".remux.mp4").exists()

def test_stream_i_patch_publishes_windows_in_the_session_dir():
    """Config-file batches put the sentinel in the output dir, not its parent.

    The old patch always published CSDM's windows to dirname(outputFolderPath),
    which is right for the CLI's UUID subfolder but wrong for the util-cam
    config-file path. The drainer then waited 300s for a file that never came,
    even though CSDM rendered every sequence (2026-12-08, dumau/Inferno).
    """
    from cs2archive.render.capture_tmpfs import _STREAM_I_PATCHED

    assert "__cs2aList=await K.default.pathExists(__cs2aPath.join(__cs2aOut" in _STREAM_I_PATCHED
    assert "?__cs2aOut:" in _STREAM_I_PATCHED
    assert "?__cs2aDir:null" in _STREAM_I_PATCHED
    assert ".cs2archive-sequences.json" in _STREAM_I_PATCHED


def test_webcli_retries_browser_context_closure(monkeypatch):
    """The listener must survive an agent-web context dying mid-poll.

    It closed three polls in a row on 2026-12-08 while an upload was running;
    the browser daemon stays up but its Playwright context does not, so the
    wrapper has to restart it and retry before the listener counts a failure.
    """
    from types import SimpleNamespace
    from scrapers import webcli

    calls = []

    class _Stop(Exception):
        pass

    def fake_run(*args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            return SimpleNamespace(
                returncode=1, stdout="", stderr="web: browserContext.newPage: Target page, context or browser has been closed")
        if len(calls) == 2:
            return SimpleNamespace(returncode=0, stdout='{"ok":true}', stderr="")
        raise _Stop

    monkeypatch.setattr(webcli.subprocess, "run", fake_run)
    monkeypatch.setattr(webcli, "_restart_browser_session", lambda: calls.append(("restart",)))
    try:
        webcli._json(webcli._run("status", "--json"))
    except _Stop:
        pass
    assert calls[1] == ("restart",)
