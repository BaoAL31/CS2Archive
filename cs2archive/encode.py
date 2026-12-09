"""Single source for every hardware-encode profile. CR-04.

Profiles carry their NVENC numbers (rate control is expressed the way the Windows
production box needs it) plus the VAAPI equivalent used on the Linux/AMD box, where
h264_nvenc does not exist. ``args()`` picks by host, so call sites keep splicing
``*encode.codec_args(profile)`` and never branch themselves.

Why this exists: `h264_nvenc` argument lists were hand-typed in 19 files. docs/agents/rendering.md
describes "two profiles" (mezzanine, final), but the code actually used **seven** distinct
combinations — CQ14 appeared in two delivered paths (`render_shorts`, `render_edit_timeline`) with
no documentation at all, and that is exactly the drift CR-12 caught in `assemble_reel`.

So instead of pretending there are two, every combination in use is **named here**, and each call
site splices it in with ``*encode.codec_args(encode.<NAME>)``. A new number must be added here, in
one reviewable place, instead of being typed into whichever command needed it.

These are the codec-side arguments only (`-c:v` through the rate control). Sites keep their own
`-profile:v` / `-pix_fmt` / `-level` / colour tags / `-g` / audio, because that shape genuinely
differs per command and is not the drifting part — except that those tags are H.264-only, so a
site that keeps them must ask ``delivery_tags()`` instead of typing them (they are dropped for AV1).

Codec choice follow the host, not the call site. Delivery profiles (everything uploaded to YouTube)
encode **AV1** on the Arch/RDNA4 box: `av1_vaapi` measured 51 MB / 45.7 dB PSNR against `h264_vaapi`
53 MB / 45.2 dB on real 1440p CS2 footage, i.e. the same quality in ~4 % fewer bits, with no speed
penalty (121 fps vs 138 fps at 2304x1440@60). Mezzanine profiles stay H.264: they are decoded again
by every downstream pass (concat, overlay, prepend) and AV1 software decode measured ~2.3x realtime
where H.264 is ~6x, so AV1 there buys quality nobody sees and costs the whole pipeline. Bilibili
stays H.264 for ingest compatibility.
"""
from __future__ import annotations

import functools
import os
import subprocess
import sys
from dataclasses import dataclass

# Which hardware encoder this host has. Windows production is NVIDIA (h264_nvenc); the
# Arch/AMD box has no CUDA at all, so every profile resolves to VAAPI there.
IS_WINDOWS = sys.platform == "win32"
# Render node the VAAPI encoder runs on. Overridable for a multi-GPU box.
VAAPI_DEVICE = os.environ.get("CS2ARCHIVE_VAAPI_DEVICE", "/dev/dri/renderD128")
# Force a codec on the VAAPI path (``h264`` / ``av1``) instead of auto-detection.
CODEC_OVERRIDE = os.environ.get("CS2ARCHIVE_VAAPI_CODEC", "").strip().lower()

H264 = "h264"
AV1 = "av1"


@functools.lru_cache(maxsize=1)
def _vaapi_encoders() -> frozenset[str]:
    """VAAPI encoders this ffmpeg build advertises (one subprocess, once per process)."""
    if IS_WINDOWS:
        return frozenset()
    try:
        out = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"],
                             capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.SubprocessError):
        return frozenset()
    return frozenset(line.split()[1] for line in out.splitlines()
                     if line.startswith(" V") and "_vaapi" in line)


def av1_available() -> bool:
    """True when this host can encode AV1 in hardware (RDNA3+/Arc; not on the NVIDIA box path)."""
    if CODEC_OVERRIDE:
        return CODEC_OVERRIDE == AV1
    return "av1_vaapi" in _vaapi_encoders()


@dataclass(frozen=True)
class Profile:
    """One rate-control combination.

    ``const_bitrate`` mirrors whether the original command carried ``-b:v 0``. It is a field rather
    than always-on because two delivered paths (shorts, edit-timeline segments) did NOT have it, and
    adding it changes the encoder's rate-control mode — i.e. shipped output. Profiles reproduce the
    arguments that were really in use.
    """
    preset: str
    cq: int | None = None
    maxrate: str | None = None
    bufsize: str | None = None
    const_bitrate: bool = True
    # VAAPI quantiser for the same profile, explicit rather than derived: h264_vaapi is CQP
    # (0-51, lower is better) and the NVENC cq scale does not map onto it linearly. qp 20
    # measured ~47 dB PSNR on 1440p CS2 capture, i.e. transparent for a working file.
    qp: int | None = None
    # VAAPI has no "constant quality with a cap": a profile that must respect an ingest
    # ceiling (bilibili.tv's 18M) is encoded to that bitrate instead of a quantiser.
    vaapi_vbr: bool = False
    # Codec to use on VAAPI hosts (see the module docstring). Ignored on the NVENC path, which
    # keeps its single H.264 encoder.
    codec: str = H264
    # ``-global_quality`` for `av1_vaapi`. AV1 quantisers run 0-255 while ffmpeg's quality option
    # is the 0-51 scale, and `-qp` is silently IGNORED by av1_vaapi (verified: qp 1 / 60 / 255 all
    # produced a byte-identical file), so AV1 must be driven by `-global_quality` — measured 44 as
    # the equal-quality point of h264 qp 19 on 1440p CS2 footage.
    av1_quality: int | None = None

    def args(self) -> list[str]:
        if IS_WINDOWS:
            return self._nvenc()
        return self._vaapi()

    def is_av1(self) -> bool:
        return not IS_WINDOWS and self.codec == AV1 and av1_available()

    def _nvenc(self) -> list[str]:
        out = ["-c:v", "h264_nvenc", "-preset", self.preset]
        if self.const_bitrate:
            out += ["-b:v", "0"]
        if self.cq is not None:
            out += ["-cq", str(self.cq)]
        if self.maxrate:
            out += ["-maxrate", self.maxrate]
        if self.bufsize:
            out += ["-bufsize", self.bufsize]
        return out

    def _vaapi(self) -> list[str]:
        """AMD/Intel equivalent of this profile (this repo also runs on a Navi 44 box)."""
        codec = "av1_vaapi" if self.is_av1() else "h264_vaapi"
        if self.vaapi_vbr and self.maxrate:
            return ["-vaapi_device", VAAPI_DEVICE, "-c:v", codec,
                    "-rc_mode", "VBR", "-b:v", self.maxrate,
                    "-maxrate", self.maxrate, "-bufsize", self.bufsize or self.maxrate]
        if codec == "av1_vaapi":
            quality = self.av1_quality if self.av1_quality is not None else 44
            return ["-vaapi_device", VAAPI_DEVICE, "-c:v", codec,
                    "-rc_mode", "CQP", "-global_quality", str(quality)]
        qp = self.qp
        if qp is None:
            qp = 20 if self.cq is None else max(16, min(30, self.cq + 4))
        # -vaapi_device is a global option and belongs with the encoder args:
        # it is what hwupload in ``hw_upload()`` uploads to.
        return ["-vaapi_device", VAAPI_DEVICE, "-c:v", codec,
                "-rc_mode", "CQP", "-qp", str(qp)]


# ── inter-stage (mezzanine) ─────────────────────────────────────────────────────────────────────
# CAPTURE: what render_pov's CSDM config asks for. p7 = highest-quality preset, no cap (it feeds
# the concat step, so a cap here would only lose information).
CAPTURE = Profile(preset="p7", cq=15, qp=20)
# SCALE: concat_rounds' opt-in resize pass (only when --width/--height are given; the master
# is otherwise never resampled). p5 because the input is already encoded, so a slower preset
# buys little; 200M cap so the resize is not the bottleneck.
SCALE = Profile(preset="p5", cq=8, maxrate="200M", bufsize="400M", qp=18)
# DISSOLVE: concat_rounds' obvious-defuse junction pass. Same situation as
# SCALE (input already encoded, re-encoded again by scale + overlay after),
# so the same numbers — distinct name so the site stays greppable.
DISSOLVE = Profile(preset="p5", cq=8, maxrate="200M", bufsize="400M", qp=18)

# ── delivery ────────────────────────────────────────────────────────────────────────────────────
# FINAL: uploaded verbatim (YouTube copy + outro append are -c copy). 1440p text/UI edges are the
# most ringing-prone content, hence CQ15 with a 60M cap — well below YouTube's own re-encode, but
# not so low that the cap clips on busy motion.
FINAL = Profile(preset="p7", cq=15, maxrate="60M", bufsize="120M", qp=19,
                codec=AV1, av1_quality=44)
# FINAL_NOCAP: the same quantiser without a rate cap, used by prepend/intermediate passes that are
# re-encoded again later (a cap there would bake in a generation loss).
FINAL_NOCAP = Profile(preset="p7", cq=15, qp=19, codec=AV1, av1_quality=44)

# ── undocumented, kept deliberately pending measurement ─────────────────────────────────────────
# EDIT: highlights/render_edit_timeline segment renders. CQ14 with const-bitrate mode, as that site
# has always sent it (`-preset p7 -b:v 0 -cq 14`). NOT one of the two documented profiles — kept
# as-is rather than silently changed, because it is a delivered artifact (CR-12 sibling).
EDIT = Profile(preset="p7", cq=14, qp=19, codec=AV1, av1_quality=44)

# EDIT_BARE: the two shorts/render_shorts sites. Both sit one flag away from EDIT and the difference
# is a per-call-site accident, not policy — captured here rather than smoothed over:
#   render_shorts:500  `-preset p7 -cq 14`                      (no -b:v)
#   render_shorts:580  `-preset p7 -cq 14 -b:v 0 -profile:v …`   (flag re-appended by hand, later order)
# The rate-control mode differs between them and between EDIT, so each site keeps exactly what it had.
EDIT_BARE = Profile(preset="p7", cq=14, const_bitrate=False, qp=19,
                    codec=AV1, av1_quality=44)

# ── platform / tooling ──────────────────────────────────────────────────────────────────────────
# BILIBILI: bilibili.tv's own ingest spec, deliberately not a YouTube profile. H.264 on every host:
# AV1 is not an accepted upload format there.
BILIBILI = Profile(preset="p4", maxrate="18M", vaapi_vbr=True)
# PREVIEW: dev-only preview renders (overlay/speaker_rows_preview). H.264: these exist to be
# scrubbed frame by frame, which is exactly where AV1 software decode hurts.
PREVIEW = Profile(preset="p7", qp=23)

BY_NAME = {
    "capture": CAPTURE, "scale": SCALE, "final": FINAL,
    "final_nocap": FINAL_NOCAP, "edit": EDIT, "edit_bare": EDIT_BARE,
    "bilibili": BILIBILI, "preview": PREVIEW, "dissolve": DISSOLVE,
}


def hw_upload() -> str:
    """Filter suffix that puts frames where this host's encoder can read them.

    VAAPI encodes hardware frames, so a software filter chain must end with
    ``format=nv12,hwupload``. NVENC takes software frames directly, so on
    Windows this is empty and existing graphs are untouched. AV1 needs it too —
    the upload is about VAAPI surfaces, not the codec.
    """
    return "" if IS_WINDOWS else ",format=nv12,hwupload"


def delivery_tags(profile: Profile, level: str = "5.1") -> list[str]:
    """H.264-only output tags for a delivery encode.

    ``-profile:v high`` / ``-level`` / ``-pix_fmt yuv420p`` are meaningless or rejected on an
    `av1_vaapi` stream, so sites ask here instead of typing the tags, and AV1 hosts get none.
    """
    if profile.is_av1():
        return []
    return ["-profile:v", "high", "-pix_fmt", "yuv420p", "-level", level]


def codec_args(profile: Profile) -> list[str]:
    """The codec-side argument list for a profile, ready to splice into an ffmpeg command."""
    return profile.args()


def args_for(name: str) -> list[str]:
    """Same, by profile name (for callers that select a profile dynamically)."""
    return BY_NAME[name].args()
