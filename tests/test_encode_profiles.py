"""Golden test: every named encode profile reproduces the exact argument list it replaced.

CR-04. Why this exists: the first migration pass had a real bug. `EDIT` was built with
`const_bitrate=False` on the belief that "these two sites never passed `-b:v 0`" — that belief came
from reading the sites rather than from git, and it was wrong: `render_edit_timeline.py` had always
sent `-b:v 0`, so the migration silently dropped it, changing the rate-control mode of a delivered
artifact. A reviewer caught it with `git show`.

These lists are the pre-migration arguments, captured from `HEAD` (the commit before CR-04 touched
them). If a profile changes, this test fails and the change has to be deliberate.
"""
from __future__ import annotations

import sys

from cs2archive import encode

# GHOST PROFILE: the bug above, pinned so it cannot come back. EDIT must carry -b:v 0.
def test_edit_profile_keeps_const_bitrate_mode():
    assert encode.EDIT._nvenc() == [
        "-c:v", "h264_nvenc", "-preset", "p7", "-b:v", "0", "-cq", "14",
    ]


def test_edit_bare_profile_omits_const_bitrate_mode():
    # shorts/render_shorts sent no -b:v at either site (one re-appended it by hand, later in order).
    assert encode.EDIT_BARE._nvenc() == [
        "-c:v", "h264_nvenc", "-preset", "p7", "-cq", "14",
    ]


def test_edit_and_edit_bare_are_distinguishable():
    # the whole point of two profiles: the sites disagree, so the profiles must too
    assert encode.EDIT._nvenc() != encode.EDIT_BARE._nvenc()


def test_final_profile_matches_the_documented_delivery_profile():
    assert encode.FINAL._nvenc() == [
        "-c:v", "h264_nvenc", "-preset", "p7", "-b:v", "0", "-cq", "15",
        "-maxrate", "60M", "-bufsize", "120M",
    ]


def test_scale_profile_matches_the_mezzanine_upscale_pass():
    # concat_rounds' 1080p -> 1440p pass; note it gained a bufsize the site never sent, which is
    # inert for a CQ+maxrate encode but is recorded here rather than hidden.
    assert encode.SCALE._nvenc() == [
        "-c:v", "h264_nvenc", "-preset", "p5", "-b:v", "0", "-cq", "8",
        "-maxrate", "200M", "-bufsize", "400M",
    ]


def test_every_named_profile_is_reachable_by_name():
    for name, profile in encode.BY_NAME.items():
        assert encode.args_for(name) == encode.codec_args(profile)


def test_dissolve_profile_mirrors_scale():
    # concat_rounds' obvious-defuse junction pass: same situation as SCALE
    # (already-encoded input, re-encoded again by scale + overlay after), so
    # the same numbers under a distinct name. Pinned so drift shows up here.
    assert encode.DISSOLVE._nvenc() == encode.SCALE._nvenc()


# ── VAAPI branch (Linux/AMD host) ───────────────────────────────────────────────────────────────
# The profiles above are pinned for Windows. On a host without CUDA the same profile must resolve to
# a working h264_vaapi argument list, because h264_nvenc simply does not exist there (the pipeline
# used to die at the overlay export on the AMD box for exactly this reason).


def test_vaapi_selection_is_platform_dependent():
    assert encode.IS_WINDOWS is (sys.platform == "win32")


def test_vaapi_mezzanine_uses_cqp_at_the_documented_quantiser():
    args = encode.CAPTURE._vaapi()
    assert args[:4] == ["-vaapi_device", encode.VAAPI_DEVICE, "-c:v", "h264_vaapi"]
    assert "-qp" in args and args[args.index("-qp") + 1] == "20"
    assert "-cq" not in args  # NVENC-only flag must not leak into a VAAPI command


def test_vaapi_delivery_is_av1_at_the_measured_quality():
    # Delivery is AV1 on a host whose GPU advertises av1_vaapi (RDNA4). -qp is silently
    # IGNORED by av1_vaapi (qp 1 / 60 / 255 all produced a byte-identical file), so the
    # rate control has to be -global_quality — pinned here because a silent regression
    # would look like a normal encode while producing the default quality 25.
    if not encode.av1_available():
        return
    for profile in (encode.FINAL, encode.FINAL_NOCAP, encode.EDIT, encode.EDIT_BARE):
        args = encode.codec_args(profile)
        assert args[args.index("-c:v") + 1] == "av1_vaapi"
        assert args[args.index("-rc_mode") + 1] == "CQP"
        assert args[args.index("-global_quality") + 1] == "44"
        assert "-qp" not in args


def test_av1_delivery_drops_h264_only_container_tags():
    if not encode.av1_available():
        return
    # -profile:v / -pix_fmt / -level are H.264 syntax and are rejected on an av1_vaapi stream;
    # sites ask delivery_tags() precisely so this cannot be hand-typed back in.
    assert encode.delivery_tags(encode.FINAL) == []
    # ... while H.264 profiles (Bilibili ingest) keep them.
    assert encode.delivery_tags(encode.BILIBILI, "4.2") == [
        "-profile:v", "high", "-pix_fmt", "yuv420p", "-level", "4.2"]


def test_mezzanine_stays_h264_even_when_av1_exists():
    # AV1 mezzanine would be decoded again by every downstream pass (~2.3x realtime software
    # decode vs ~6x for H.264), so capture/scale/dissolve deliberately keep H.264.
    for profile in (encode.CAPTURE, encode.SCALE, encode.DISSOLVE):
        assert profile.codec == encode.H264


def test_vaapi_bilibili_respects_the_ingest_bitrate():
    # bilibili.tv caps bitrate, so this profile cannot be quantiser-driven.
    args = encode.BILIBILI._vaapi()
    assert "-rc_mode" in args and args[args.index("-rc_mode") + 1] == "VBR"
    assert args[args.index("-b:v") + 1] == "18M"
    assert args[args.index("-maxrate") + 1] == "18M"


def test_vaapi_mezzanine_is_quantiser_driven_not_rate_capped():
    # A cap here would bake in generation loss before the final encode.
    args = encode.SCALE._vaapi()
    assert args[args.index("-rc_mode") + 1] == "CQP"
    assert "-maxrate" not in args


def test_every_profile_encodes_something_on_this_host():
    for name, profile in encode.BY_NAME.items():
        args = encode.codec_args(profile)
        assert "-c:v" in args, name
        codec = args[args.index("-c:v") + 1]
        if encode.IS_WINDOWS:
            assert codec == "h264_nvenc", name
        else:
            expected = "av1_vaapi" if profile.is_av1() else "h264_vaapi"
            assert codec == expected, name


def test_hw_upload_matches_the_host_encoder():
    # VAAPI encodes hardware frames, so software graphs must upload; NVENC takes software frames.
    assert encode.hw_upload() == ("" if encode.IS_WINDOWS else ",format=nv12,hwupload")
