"""Shared CSDM --config-file envelope for tick-range renders.

Shorts, highlight segments, and match intro all render tick windows via
``csdm video --config-file``. Product-specific HUD cfg lines stay with the
caller; this module owns the JSON envelope and sequence tick sanitizing.
"""
from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
import shutil
import subprocess
from typing import Any

from cs2archive.config import settings

# CS2's Linux `startmovie` TGA writer emits frames in RGBA byte order under
# a BGRA header, so every capture comes out red/blue swapped: Mirage's sand
# renders blue and a cyan "Blue Phosphor" skin renders copper. ffmpeg
# decodes the declared BGRA order correctly, so the swap is undone in the
# filter chain before the encoder converts to yuv. The filter expression
# itself carries no spaces — CSDM interpolates outputParameters into its
# ffmpeg argv by splitting on whitespace. Used by BOTH the streaming
# encoder (stream_encoder.py, primary path) and CSDM's own batch-end ffmpeg
# (fallback).
CAPTURE_COLOR_SWAP = "colorchannelmixer=rr=0:rb=1:br=1:bb=0"
_VAAPI_DEVICE = Path("/dev/dri/renderD128")

# Colour metadata for every capture / mezzanine encode.
#
# The TGA source is RGB ("gbr", full range). Handing it to a YUV 4:2:0 encoder
# without saying otherwise makes ffmpeg carry that tagging onto the output, so
# the mezzanines were written as ``yuvj420p`` + ``color_space=gbr`` + ``pc``
# while the payload is ordinary 4:2:0 Cb/Cr YUV. Players and encoders that
# trust the tag run an RGB plane-order conversion on YUV planes -> pink/purple
# chroma patches over the sky and a washed cast in the delivered video
# (reported 2026-12-06, reproduced in ffplay/mpv/chromium from the mezzanine).
#
# So: convert the RGB->YUV with an explicit matrix/range and write the tags.
# BT.709 limited is what YouTube/players expect; full-range H.264 is legal but
# unevenly supported.
DELIVERY_COLOR_TAGS = ("-colorspace bt709 -color_primaries bt709 "
                       "-color_trc bt709 -color_range tv")
# RGB->YUV conversion: full-range RGB in, limited-range BT.709 out. Runs in
# swscale on the CPU, then the NV12 frames are uploaded for the VAAPI encoder.
#
# Do NOT move this conversion onto the GPU (``hwupload,scale_vaapi=
# format=nv12``): measured 2026-12-06 on the RX 9060 XT, the driver's
# RGB->NV12 conversion spray-paints isolated dark-purple chroma specks through
# smooth gradients (the sky on Nuke at round 3, 1:55: a diagonal band of
# 1x2 px maroon dashes). Reproduced in two independent VAAPI renders of the
# same round, absent from the identical frame captured through libx264 and
# from the same frame converted on the CPU, so it is the driver conversion, not
# the game frame and not the encoder's rate control. The CPU pass costs ~68% of
# a core at 1440p (the reason it used to be on the GPU) — correctness wins.
RANGE_MATRIX = "in_range=pc:out_range=tv:out_color_matrix=bt709"


def capture_output_params(codec: str | None = None) -> str:
    """Output parameters for CSDM's own TGA decode + batch encode.

    ffmpeg decodes the BGRA-labelled TGA correctly, so the red/blue swap is
    needed here. Called by render_pov for CSDM's ffmpeg settings.
    """
    if codec == "h264_vaapi":
        return (f"-vaapi_device {_VAAPI_DEVICE} -rc_mode CQP -qp 20 "
                f"-vf {CAPTURE_COLOR_SWAP},scale={RANGE_MATRIX},format=nv12,"
                f"hwupload {DELIVERY_COLOR_TAGS}")
    return f"-vf {CAPTURE_COLOR_SWAP},scale={RANGE_MATRIX} {DELIVERY_COLOR_TAGS}"


def stream_output_params(codec: str | None = None) -> str:
    """Output parameters for the streaming encoder's raw RGBA pipe.

    CS2's TGA writer emits RGBA bytes under a BGRA header. Feeding those same
    bytes to ffmpeg as ``rgba`` performs the swap implicitly, so the CPU-side
    colorchannelmixer is unnecessary. Measured identical pixels and identical
    lossy diff against the old swap path; it removes a full-frame CPU pass
    over ~400 MB/s of pixels during capture.
    """
    if codec == "h264_vaapi":
        # RGB->YUV in swscale, then upload — see RANGE_MATRIX for the measured
        # driver-conversion artefact that rules out scale_vaapi here.
        return (f"-vaapi_device {_VAAPI_DEVICE} -rc_mode CQP -qp 20 "
                f"-vf scale={RANGE_MATRIX},format=nv12,hwupload "
                f"{DELIVERY_COLOR_TAGS}")
    return ""


@lru_cache(maxsize=1)
def linux_video() -> tuple[str, str]:
    """(codec, CSDM ffmpeg output parameters) for a Linux capture.

    GPU first: VAAPI holds ~3x realtime at 1440p60 while libx264 pins every CPU
    core encoding the same frames. AMF is not an option on plain Mesa (it needs
    AMD's proprietary runtime), so VAAPI is the hardware path on this rig.
    qp 20 is a mezzanine setting (~39 Mbit/s at 1440p): the overlay's final
    export re-encodes for delivery, so it must not degrade first.
    """
    ffmpeg = settings.ffmpeg_exe
    if _VAAPI_DEVICE.exists() and shutil.which(ffmpeg):
        encoders = subprocess.run(
            [ffmpeg, "-hide_banner", "-encoders"], capture_output=True, text=True
        ).stdout
        if "h264_vaapi" in encoders:
            return "h264_vaapi", (
                f"-vaapi_device {_VAAPI_DEVICE} -rc_mode CQP -qp 20 "
                f"-vf {CAPTURE_COLOR_SWAP},scale={RANGE_MATRIX},format=nv12,"
                f"hwupload {DELIVERY_COLOR_TAGS}"
            )
    return "libx264", (f"-preset medium -pix_fmt yuv420p "
                       f"-vf {CAPTURE_COLOR_SWAP},scale={RANGE_MATRIX} "
                       f"{DELIVERY_COLOR_TAGS}")


def sanitize_tick_window(start_tick: int, end_tick: int, *, min_ticks: int = 64) -> tuple[int, int]:
    if start_tick >= end_tick:
        start_tick, end_tick = end_tick, start_tick
    if end_tick - start_tick < min_ticks:
        end_tick = start_tick + min_ticks
    return start_tick, end_tick


def sequence(
    number: int,
    start_tick: int,
    end_tick: int,
    pov_steam_id: str,
    cfg_text: str,
    *,
    extra_player_cameras: list[dict] | None = None,
    show_only_death_notices: bool = False,
    player_voices: bool = False,
    death_notices_duration: int = 5,
) -> dict[str, Any]:
    start_tick, end_tick = sanitize_tick_window(start_tick, end_tick)
    cameras = [
        {"tick": start_tick, "playerSteamId": pov_steam_id, "playerName": "pov"},
    ]
    if extra_player_cameras:
        cameras.extend(extra_player_cameras)
    return {
        "number": number,
        "startTick": start_tick,
        "endTick": end_tick,
        "cfg": cfg_text,
        "showXRay": False,
        "showAssists": True,
        "showOnlyDeathNotices": show_only_death_notices,
        "playersOptions": [],
        "cameras": [],
        "playerCameras": cameras,
        "playerVoicesEnabled": player_voices,
        "recordAudio": True,
        "deathNoticesDuration": death_notices_duration,
    }


def tick_range_config(
    demo_path: Path,
    output_dir: Path,
    sequences: list[dict],
    *,
    width: int,
    height: int,
    framerate: int,
    ffmpeg_settings: dict,
    close_game: bool = True,
) -> dict[str, Any]:
    if os.name != "nt":
        # Product settings here are Windows/HLAE profiles (NVENC -cq/-preset
        # flags); on Linux the capture profile owns the encoder and the swap.
        codec, parameters = linux_video()
        ffmpeg_settings = {
            **ffmpeg_settings,
            "videoCodec": codec,
            "outputParameters": parameters,
        }
    return {
        "demoPath": str(Path(demo_path).resolve()),
        "outputFolderPath": str(Path(output_dir).resolve()),
        # "CS" is CSDM's native CS2 + FFmpeg capture (the only one that exists on
        # Linux — "HLAE" is a Windows-only injected hook).
        "recordingSystem": "HLAE" if os.name == "nt" else "CS",
        "recordingOutput": "video",
        "encoderSoftware": "FFmpeg",
        "framerate": framerate,
        "width": width,
        "height": height,
        "closeGameAfterRecording": close_game,
        "concatenateSequences": False,
        "trueView": False,
        "ffmpegSettings": ffmpeg_settings,
        "sequences": sequences,
    }
