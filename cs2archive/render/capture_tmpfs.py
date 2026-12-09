"""Deterministic, tmpfs-backed CSDM capture on Linux.

Three measured problems with the Linux CSDM startmovie path (2026-12-04):

1. **The plugin gameinfo race.** CSDM adds ``Game\tcsgo/csdm`` to gameinfo.gi
   *after* launching CS2. The engine reads gameinfo at boot; when it wins the
   race it never sees the search path, ``startmovie`` falls back to writing
   TGAs to ``csgo/movie/<ts>/`` instead of ``csgo/csdm/movie/<ts>/``, and the
   render dies with CSDM's ``Folder does not exist …csgo/csdm/movie``. Fix:
   insert the line ourselves before any launch — CSDM's installer then finds
   it present (its own ``includes`` check) and skips its edit entirely, so
   gameinfo is stable from before the game boots.
2. **CSDM's per-render cleanup deletes the capture dirs.** ``ZP()`` removes
   ``csgo/movie`` and ``csgo/csdm/movie`` at the start of every video job,
   which unlinks any symlink placed there. Fix: patch the local csdm-patched
   ``server.js`` so a *symlink* capture dir is left alone (a stale-symlink
   wipe still happens at render start here). A CSDM app update reverts the
   patch; ``ensure_capture_tmpfs`` re-applies it idempotently.
3. **Sustained-write throttling on cheap QLC SSDs.** CSDM 2.x encodes all
   sequences at *batch end* (measured 2026-12-04: zero disk reads during the
   whole capture phase, TGAs accumulate across every sequence), so the raw
   footprint is the whole job — ~600GB for 24 rounds. Both local drives fall to
   8-13fps once their write caches fill; TGA to tmpfs holds ~40fps but 32GB
   cannot hold a match. ``render.stream_encoder`` solves both: it drains each
   uncompressed BGRA TGA into a VAAPI encoder as CS2 writes it and deletes the
   frame immediately (measured peak 0.3GB/round). JPEG is *not* the fix — the
   engine's JPEG encoder is a flat 11fps on RAM and SSD alike. This module
   therefore targets tmpfs (a small 4GB budget from render_pov) and patches
   CSDM to skip its own batch-end encode of streamed sequences; the fast-disk
   stage remains the fallback for render entry points without a drainer.

Windows is a no-op: no /dev/shm, and the Windows capture path is not this
code's problem.
"""
from __future__ import annotations

import os
import re
import shutil
import sys
from pathlib import Path

from cs2archive.config import settings

TGA_HEADER_BYTES = 18
# Engine startmovie output lands in <resolved csdm searchpath>/movie/<ts>/
# (TGAs) and <first writable Mod path>/movie/<ts>/ (WAV); CSDM reads both.
CAPTURE_DIRS = ("movie", "csdm/movie")
SHM_ROOT = Path("/dev/shm/cs2archive-capture")
DEFAULT_STAGE_ROOT = Path("/home/bao/cs2archive-capture")
# The exact SearchPath line CSDM's plugin installer inserts (server.js RN():
# replace("Game\tcsgo", "Game\tcsgo/csdm\nGame\tcsgo")); ours is identical so
# the installer's own `includes` check skips its racy edit.
PLUGIN_LINE = "Game\tcsgo/csdm"
# ZP() in csdm-patched app/server.js: removes both capture dirs per job.
_ZP_ANCHOR = (
    "async function ZP(e){let t=p.default.join(e,`game`,`csgo`,`movie`),"
    "n=p.default.join(e,`game`,`csgo`,`csdm`,`movie`);"
    "await Promise.all([K.default.remove(n),K.default.remove(t)])}"
)
_ZP_PATCHED = (
    "async function ZP(e){let t=p.default.join(e,`game`,`csgo`,`movie`),"
    "n=p.default.join(e,`game`,`csgo`,`csdm`,`movie`);"
    "await Promise.all([n,t].map(async function(q){"
    "try{if((await require('fs').promises.lstat(q)).isSymbolicLink())"
    "return await K.default.emptyDir(q)}catch(q){}"
    "await K.default.remove(q)}))"
    "/* cs2archive: symlinked capture dirs point at tmpfs; empty them */}"
)

# CSDM 2.x encodes every sequence at batch end from the raw TGAs. When the
# streaming encoder owns those frames (they are deleted as they are read) CSDM
# must not try to encode them again. Three surgical edits, all idempotent:
#   gI: wait for the stream's .done marker before its encode/cleanup phase;
#   OM: skip a sequence whose streamed mp4 already exists;
#   eF: leave raw files alone while the streaming sentinel exists.
# _I publishes CSDM's own resolved tick windows before the game is launched,
# so the CLI --event rounds path gets the same exact mp4 names as --config-file.
_STREAM_I_ANCHOR = (
    "async function _I(e){logger.debug(`Generating video with parameters:`),logger.debug(e);"
)
# NB: _I destructures `game:p`, shadowing the path module — use require('path').
_STREAM_I_PATCHED = (
    _STREAM_I_ANCHOR
    # The CLI path nests each job in a UUID subfolder, so the sentinel and
    # published windows live in its parent (the render dir our encoder owns).
    # The --config-file path (util-cam flight batches) uses the session dir
    # itself as outputFolderPath; in that case the sentinel is in that dir and
    # the windows must be written THERE, not in its parent. Publishing to the
    # parent made StreamCapture wait 300s for a file that never appeared while
    # plain CSDM happily batch-encoded every sequence (2026-12-08, dumau).
    + "let __cs2aPath=require('path'),"
    "__cs2aOut=e.outputFolderPath,"
    "__cs2aDir=__cs2aPath.dirname(__cs2aOut),"
    "__cs2aList=await K.default.pathExists(__cs2aPath.join(__cs2aOut,"
    "'.cs2archive-streaming'))?__cs2aOut:"
    "(await K.default.pathExists(__cs2aPath.join(__cs2aDir,"
    "'.cs2archive-streaming'))?__cs2aDir:null);"
    "if(__cs2aList){"
    "await K.default.writeFile(__cs2aPath.join(__cs2aList,"
    "'.cs2archive-sequences.json'),JSON.stringify({outputFolderPath:__cs2aOut,"
    "sequences:dP(e.sequences)}))}"
)
_STREAM_GI_ANCHOR = "async function gI({signal:e,...t}){Zj(e);"
_STREAM_GI_PATCHED = (
    "async function gI({signal:e,...t}){"
    "let __cs2aDir=require('path').dirname(t.outputFolderPath),"
    "__cs2aMark=require('path').join(__cs2aDir,'.cs2archive-streaming'),"
    "__cs2aDone=require('path').join(__cs2aDir,'.cs2archive-streaming-done');"
    "if(await K.default.pathExists(__cs2aMark))for(let __cs2aN=0;__cs2aN<1800;__cs2aN++){"
    "if(await K.default.pathExists(__cs2aDone))break;"
    "if(!await K.default.pathExists(__cs2aMark))break;"
    "await new Promise(r=>setTimeout(r,1000))}"
    "Zj(e);"
)
_STREAM_OM_ANCHOR = (
    "async function OM(e,t){logger.debug(`Generating video with FFmpeg`),logger.debug(e);"
)
# NB: OM's config object is its FIRST parameter. `t` is the abort/signal context
# and carries no outputFolderPath/videoContainer — reading it there threw
# "The \"path\" argument must be of type string. Received undefined" at
# $j before the exists() check could ever run (first Linux util-cam batch).
_STREAM_OM_PATCHED = (
    _STREAM_OM_ANCHOR
    + "let __cs2aOut=$j(e.outputFolderPath,e.sequence,e.videoContainer);"
    "if(await K.default.pathExists(__cs2aOut)){"
    "logger.debug('cs2archive: streamed mp4 exists, skipping batch encode',__cs2aOut);return}"
)
# The first landed version of this patch (shipped briefly) read the config off
# `t`; repair it in place so an installed CSDM self-heals instead of throwing.
_STREAM_OM_LEGACY = (
    _STREAM_OM_ANCHOR
    + "let __cs2aOut=$j(t.outputFolderPath,e.sequence,t.videoContainer);"
    "if(await K.default.pathExists(__cs2aOut)){"
    "logger.debug('cs2archive: streamed mp4 exists, skipping batch encode',__cs2aOut);return}"
)
_STREAM_EF_ANCHOR = (
    "async function eF({sequences:e,recordingSystem:t,outputFolderPath:n,game:r,"
    "recordingOutput:i}){"
)
_STREAM_EF_PATCHED = (
    _STREAM_EF_ANCHOR
    + "if(await K.default.pathExists(require('path').join(require('path').dirname(n),"
    "'.cs2archive-streaming'))){"
    "logger.debug('cs2archive: raw frames owned by streaming encoder');return}"
)


def ensure_plugin_search_path(csgo: Path) -> None:
    """Idempotently add CSDM's own ``Game\tcsgo/csdm`` SearchPath to gameinfo.

    The engine resolves ``startmovie`` TGAs against this search path; without
    it at boot the render fails with CSDM's ``Folder does not exist
    …csdm/movie``. Inserting it up front removes CSDM's install-time
    gameinfo edit (and its boot race) entirely. Persistent by design: it is
    exactly the line CSDM mounts during every render anyway, and an empty
    ``csgo/csdm`` between renders is a search path the engine skips.
    """
    gameinfo = csgo / "gameinfo.gi"
    if not gameinfo.is_file():
        return
    data = gameinfo.read_bytes()
    if b"Game\tcsgo/csdm" in data:
        return
    pattern = rb"(?m)^([ \t]*)Game[ \t]+csgo[ \t]*(?://[^\r\n]*)?\r?$"
    matches = list(re.finditer(pattern, data))
    if len(matches) != 1:
        print(f"  [capture] cannot identify the base Game csgo SearchPath "
              f"({len(matches)} matches) — leaving gameinfo untouched", file=sys.stderr)
        return
    match = matches[0]
    newline = b"\r\n" if b"\r\n" in data else b"\n"
    line = match.group(1) + PLUGIN_LINE.encode() + newline
    gameinfo.write_bytes(data[:match.start()] + line + data[match.start():])
    print("  [capture] pre-installed Game csgo/csdm SearchPath (kills the CSDM boot race)")


def ensure_csdm_cleanup_patch() -> None:
    """Keep the local csdm-patched server.js from unlinking tmpfs symlinks."""
    app = Path(settings.csdm_cmd).resolve().parent / "app"
    server_js = app / "server.js"
    if not server_js.is_file():
        return
    data = server_js.read_text(encoding="utf-8")
    if _ZP_PATCHED in data:
        return
    if data.count(_ZP_ANCHOR) != 1:
        print("  [capture] csdm server.js does not match the pinned ZP cleanup — "
              "tmpfs symlinks will be removed each render", file=sys.stderr)
        return
    backup = server_js.with_name("server.js.cs2archive-zp-bak")
    if not backup.exists():
        backup.write_text(data, encoding="utf-8")
    server_js.write_text(data.replace(_ZP_ANCHOR, _ZP_PATCHED), encoding="utf-8")
    print("  [capture] patched csdm ZP cleanup to keep symlinked capture dirs")


def ensure_csdm_stream_patch() -> None:
    """Teach CSDM that the streaming encoder owns the raw capture files."""
    app = Path(settings.csdm_cmd).resolve().parent / "app"
    server_js = app / "server.js"
    if not server_js.is_file():
        return
    data = server_js.read_text(encoding="utf-8")
    if _STREAM_OM_LEGACY in data:
        data = data.replace(_STREAM_OM_LEGACY, _STREAM_OM_PATCHED, 1)
        server_js.write_text(data, encoding="utf-8")
        print("  [capture] repaired csdm OM patch (read the config off the wrong "
              "parameter), streamed sequences are skipped again")
    pairs = (
        (_STREAM_I_ANCHOR, _STREAM_I_PATCHED),
        (_STREAM_GI_ANCHOR, _STREAM_GI_PATCHED),
        (_STREAM_OM_ANCHOR, _STREAM_OM_PATCHED),
        (_STREAM_EF_ANCHOR, _STREAM_EF_PATCHED),
    )
    # Supersede any older variant of our patches first. Patching by inserting
    # after an anchor that still exists in the old patched text would append
    # a second copy (duplicate `let` declarations -> server.js SyntaxError).
    old_i = (
        "let __cs2aDir=require('path').dirname(e.outputFolderPath),"
        "__cs2aHere=require('path').join(e.outputFolderPath,'.cs2archive-streaming'),"
        "__cs2aUp=require('path').join(__cs2aDir,'.cs2archive-streaming');"
        "if(await K.default.pathExists(__cs2aHere)||await K.default.pathExists(__cs2aUp)){"
        "await K.default.writeFile(require('path').join(__cs2aDir,"
        "'.cs2archive-sequences.json'),JSON.stringify({outputFolderPath:e.outputFolderPath,"
        "sequences:dP(e.sequences)}))}"
    )
    data = data.replace(old_i, "")

    if all(patched in data for _, patched in pairs):
        return
    if any(patched not in data and data.count(anchor) != 1
           for anchor, patched in pairs):
        print("  [capture] csdm server.js does not match the pinned stream-encode "
              "anchors — falling back to CSDM's batch encode", file=sys.stderr)
        return
    backup = server_js.with_name("server.js.cs2archive-stream-bak")
    if not backup.exists():
        backup.write_text(data, encoding="utf-8")
    for anchor, patched in pairs:
        if patched not in data:
            data = data.replace(anchor, patched, 1)
    server_js.write_text(data, encoding="utf-8")
    print("  [capture] patched csdm to skip batch encode of streamed sequences")


def tga_burst_bytes(seconds: float, width: int, height: int, fps: int) -> int:
    """Worst-case startmovie TGA bytes for a capture window.

    TGAs are uncompressed BGRA: an 18-byte header plus width*height*4 bytes
    (measured 14,745,618 bytes at 2560x1440). With the streaming VAAPI encoder
    (stream_encoder.py) each frame is deleted as it is encoded, so the stage
    only holds a few seconds of frames, not this whole-job burst.
    """
    return int(seconds * (TGA_HEADER_BYTES + width * height * 4) * fps)


def _shm_limit_bytes() -> int:
    try:
        for line in Path("/proc/mounts").read_text(encoding="utf-8").splitlines():
            parts = line.split()
            if len(parts) >= 4 and parts[1] == "/dev/shm":
                for opt in parts[3].split(","):
                    if opt.startswith("size="):
                        return int(opt[5:]) * 1024
        # tmpfs without an explicit size= defaults to 50% of RAM and the
        # option is not listed in /proc/mounts — read the default from
        # /proc/meminfo instead.
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            if line.startswith("MemTotal:"):
                return int(line.split()[1]) * 1024 // 2
    except OSError:
        pass
    return 0


def ensure_capture_tmpfs(csgo: Path, total_bytes: int | None = None) -> None:
    """Prepare the Linux capture environment; safe before every render.

    ``total_bytes`` is the TGA volume of the *whole job*: CSDM 2.x does not
    encode or clean per sequence (measured — TGAs accumulate until batch
    end), so any staging target must hold every sequence. Targets, best
    first: /dev/shm when the job fits with headroom, then the fast-disk stage
    (``CS2ARCHIVE_CAPTURE_STAGE``, default on the system drive — the capture
    volume itself is skipped: staging a QLC capture onto the same QLC volume
    changes nothing). The stage gate allows estimates up to ~2x its free
    space because ``tga_burst_bytes`` is deliberately conservative (it uses
    the full analysis round span, measured ~2.6x the actual CSDM-trimmed
    sequence).

    Idempotent: an existing cs2archive symlink is only re-validated. A REAL
    non-empty capture dir is left on disk with a warning — never destroy data
    we did not create. Stale staging contents from a crashed render are
    wiped: concurrent renders are impossible (one CS2 instance; the Swift
    mount already refuses a second live renderer), so at render-start time
    the capture dirs belong to nobody.
    """
    if os.name == "nt" or not Path("/dev/shm").is_dir():
        return
    if not csgo.is_dir():
        return
    csgo = csgo.resolve()
    ensure_plugin_search_path(csgo)
    ensure_csdm_cleanup_patch()
    ensure_csdm_stream_patch()

    candidates: list[tuple[str, Path]] = []
    shm_limit = _shm_limit_bytes()
    if shm_limit and (total_bytes is None or total_bytes <= 0.75 * shm_limit):
        candidates.append(("tmpfs", SHM_ROOT))
    stage = Path(os.environ.get("CS2ARCHIVE_CAPTURE_STAGE") or DEFAULT_STAGE_ROOT)
    try:
        stage.mkdir(parents=True, exist_ok=True)
        stage_free = shutil.disk_usage(stage).free
        stage_dev = os.stat(stage).st_dev
    except OSError as exc:
        print(f"  [capture] stage {stage} unusable ({exc}) — skipping", file=sys.stderr)
        stage_free, stage_dev = 0, None
    capture_dev = os.stat(csgo).st_dev
    if stage_free and stage_dev != capture_dev and (
        total_bytes is None or total_bytes <= 2.0 * stage_free
    ):
        candidates.append(("fast-disk stage", stage))
    if not candidates:
        print(f"  [capture] job needs ~{(total_bytes or 0)/1e9:.0f}GB of TGAs; no staging "
              f"target fits (tmpfs {shm_limit/1e9:.0f}GB, stage free {stage_free/1e9:.0f}GB) "
              f"— capturing on the game volume (slow on QLC)")
    target = candidates[0] if candidates else None
    for relative in CAPTURE_DIRS:
        link = csgo / relative
        if target is None:
            if link.is_symlink() and Path(os.readlink(link)).startswith(
                (str(SHM_ROOT), str(stage))
            ):
                link.unlink()
            continue
        tdir = target[1] / relative
        tdir.mkdir(parents=True, exist_ok=True)
        if link.is_symlink():
            current = Path(os.readlink(link))
            if current == tdir and tdir.is_dir():
                continue
            managed = current == SHM_ROOT / relative or (
                stage.is_absolute() and current == stage / relative
            ) or current == SHM_ROOT or current == stage
            if managed:
                # our own staging target from a previous run's decision
                # (e.g. burst fit tmpfs then, but the whole job goes to the
                # stage now) — switch to this run's chosen target.
                link.unlink()
            else:
                raise RuntimeError(f"{link} is a symlink elsewhere ({current}); refusing to replace")
        if link.exists():
            if any(link.iterdir()):
                print(f"  [capture] {link} is a real non-empty dir — leaving it on disk",
                      file=sys.stderr)
                continue
            link.rmdir()
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(tdir, target_is_directory=True)
        print(f"  [capture] {relative} -> {tdir} ({target[0]})")
    # Stale capture data from a crashed run: the engine/CSDM cannot see it
    # (their cleanup glob does not traverse symlinks), so clear it here.
    for root in ((target[1] if target else SHM_ROOT), *( [stage] if target and target[1] != stage else [] )):
        if not root.is_dir():
            continue
        for relative in CAPTURE_DIRS:
            stage_dir = root / relative
            if not stage_dir.is_dir():
                continue
            for stale in stage_dir.iterdir():
                if stale.is_dir():
                    shutil.rmtree(stale, ignore_errors=True)
                else:
                    stale.unlink(missing_ok=True)
