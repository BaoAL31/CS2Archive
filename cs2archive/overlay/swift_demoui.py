"""Swift DemoUI Pro's real Panorama speaker HUD for CSDM/HLAE renders.

Install the pinned upstream package locally with ``--install``. The game mount
is temporary and journaled; ``--restore`` recovers an interrupted render.
The adapted HUD is display-only: existing CS2Archive code owns voice audio.
"""
from __future__ import annotations

import argparse
import base64
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
import zlib

from cs2archive.config import settings

ROOT = Path(__file__).resolve().parents[2]
VERSION = "0.1.6"
PACKAGE = ROOT / ".cache/swift-demoui/package" / f"SwiftDemoUIPro-v{VERSION}"
ZIP_SHA256 = "24889bf370953176bd1eb3d02701a3395fab9d9ff12b47828f7116c72dc203a2"
JS_SHA256 = "51eaef443a5c485d0dc37fc123e9a7030eced8d8dd105ae7a26883c0f98d6071"
INDEXER_SHA256 = "59b1f8146c0995174ab83911dd4761c98cc3de09b3f92ec68fa569e89a3167a2"
MENU_SHA256 = "e0146b922e7a6d9a96452d74ad12b09b94100a7e5bc414d7424de48947a59d3b"
JOURNAL = ".cs2archive-swift-session.json"
# Upstream launcher names (Cs2Manager.cpp): the engine mounts these exact VPK
# files via two `Game` SearchPaths above the stock `Game csgo`. We reuse the
# names so a stranded upstream session is detected, not duplicated.
MENU_VPK = "overrides/swift_demo_menu_override.vpk"
SESSION_VPK = "overrides/swift_demo_voice_session.vpk"
LEGACY_MOUNT = "overrides/cs2archive_swift"  # pre-archive-4 dir mount, cleaned up
PROFILE = "swift-demoui-0.1.6-archive-8"
HUD_MARKER = "voice_indicators.json"
# Proton owns a private Wine prefix here; Swift's tools are win64-only, so a
# Linux render has no native loader for them (direct exec dies with EACCES).
WINE_PREFIX = Path.home() / ".local/share/cs2archive/swift-wine"


def _steam_root() -> Path | None:
    for parent in settings.cs2_cfg_dir.parents:
        if parent.name == "steamapps":
            return parent.parent
    return None


def _windows_argv(*args: object) -> tuple[list[str], dict[str, str] | None]:
    """argv (+ env) that run a win64 Swift binary when the host cannot.

    Swift DemoUI Pro ships win64-only tools: the voice indexer and the
    Panorama compiler. On Linux they must go through Wine, and Proton's
    bundled Wine is the one copy guaranteed to exist on a CS2 machine. A
    missing launcher is a hard error — a render that silently skips the
    speaker HUD is exactly the failure this code exists to prevent.
    """
    if os.name == "nt":
        return [str(a) for a in args], None
    override = os.environ.get("CS2ARCHIVE_PROTON")
    proton = Path(override) if override else None
    if proton is None:
        root = _steam_root()
        candidates = sorted((root / "steamapps/common").glob("Proton*/proton")) if root else []
        if not candidates:
            raise RuntimeError(
                "Swift's win64 indexer needs Wine. Install Proton (or Wine), or point "
                "CS2ARCHIVE_PROTON at a proton launcher."
            )
        proton = candidates[-1]
    root = _steam_root()
    if root is None:
        raise RuntimeError("Cannot locate the Steam root to run Swift's win64 indexer")
    env = {
        **os.environ,
        "STEAM_COMPAT_CLIENT_INSTALL_PATH": str(root),
        "STEAM_COMPAT_DATA_PATH": str(WINE_PREFIX),
        "WINEDEBUG": "-all",
    }
    return [str(proton), "run", *map(str, args)], env


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _strip_markup(text: object) -> str:
    """Plain-text names for HUD labels: drop anything looking like a tag.

    Speaker-row labels render text literally, so markup arriving from any
    name source (rename map, demo, live persona) would show up raw.
    """
    return re.sub(r"<[^>]*>?", "", str(text or "")).strip()


def install() -> None:
    """Download a pinned official release, verify it, retain upstream licenses."""
    cache = PACKAGE.parent.parent
    cache.mkdir(parents=True, exist_ok=True)
    archive = cache / f"SwiftDemoUIPro-v{VERSION}-win64.zip"
    base = f"https://github.com/nicedayzhu/SwiftDemoUIPro/releases/download/v{VERSION}"
    if not archive.is_file() or _sha(archive.read_bytes()) != ZIP_SHA256:
        urllib.request.urlretrieve(f"{base}/{archive.name}", archive)
    if _sha(archive.read_bytes()) != ZIP_SHA256:
        raise RuntimeError("Swift release checksum mismatch")
    with zipfile.ZipFile(archive) as bundle:
        destination = PACKAGE.parent.resolve()
        for name in bundle.namelist():
            if not (destination / name).resolve().is_relative_to(destination):
                raise RuntimeError("Unsafe path in Swift release")
        bundle.extractall(destination)
    js = PACKAGE / "swift_demo_voice.js"
    urllib.request.urlretrieve(
        f"https://raw.githubusercontent.com/nicedayzhu/SwiftDemoUIPro/v{VERSION}/"
        "addon/panorama/scripts/hud/swift_demo_voice.js", js,
    )
    if _sha(js.read_bytes()) != JS_SHA256:
        raise RuntimeError("Swift JavaScript checksum mismatch")
    print(f"Installed verified Swift DemoUI Pro {VERSION}: {PACKAGE}")


def patch_runtime(source: str, allowed_steamids: list[str], names: dict[str, str],
                  *, native: bool = False) -> str:
    """Adapt pinned upstream code, refusing to guess if upstream changes.

    ``native=False`` (canonical) keeps Swift DemoUI's own speaker-row format.
    ``native=True`` restyles the rows into the plain in-game HUD — rejected
    look, kept only so cached native-profile footage stays identifiable.
    """
    if not allowed_steamids or any(not str(sid).isdigit() for sid in allowed_steamids):
        raise ValueError("A nonempty POV-team SteamID list is required")
    config = json.dumps({
        "allowed": {str(s): True for s in allowed_steamids},
        "names": {str(sid): _strip_markup(name) for sid, name in (names or {}).items()},
        "native": bool(native),
    }, ensure_ascii=True)
    source = "var CS2ArchiveVoice = " + config + ";\n" + source
    if os.environ.get("CS2ARCHIVE_SWIFT_PROBE") == "1":
        # Objective load probe: if this script executes at all, an unmissable
        # green box paints top-left. Pixel-checkable — never trust eyeballed
        # "I can see the rows" claims again (2026-12-03: every prior visual
        # "verification" of this HUD was false).
        source += """
$.Schedule(1.0, function () {
    try {
        var probe = $.CreatePanel('Panel', $.GetContextPanel(), 'CS2ArchiveProbe');
        if (probe) {
            probe.style.x = '60px'; probe.style.y = '60px';
            probe.style.width = '420px'; probe.style.height = '80px';
            probe.style.backgroundColor = '#00ff00';
            var label = $.CreatePanel('Label', probe, 'CS2ArchiveProbeLabel');
            if (label) { label.text = 'SWIFT SCRIPT LOADED'; label.style.fontSize = '36px'; label.style.color = '#000000'; }
        }
    } catch (e) {}
});
"""
    replacements = {
        "function _RunMaskCommands(low, high, status) {":
            "function _RunMaskCommands(low, high, status) { return; // CS2Archive owns audio.\n",
        "function _UnmuteNativePlayer(player) {":
            "function _UnmuteNativePlayer(player) { return false; // Display-only integration.\n",
        "function _FilterSpeakingSlotsForSelection(slots) {": """function _FilterSpeakingSlotsForSelection(slots) {
        return (slots || []).filter(function (slot) {
            var player = _PlayerBySlot(slot);
            return !!(player && CS2ArchiveVoice.allowed[String(player.xuid)]);
        }); // Stable team identities survive halftime and slot remapping.
""",
        "function _SetMenuVisible(visible) {": """function _SetMenuVisible(visible) {
        visible = false;
        var archiveDock = _Panel("SwiftDemoVoiceDock");
        var archiveToggle = _Panel("SwiftDemoVoiceMenuToggle");
        if (archiveDock) archiveDock.visible = false;
        if (archiveToggle) archiveToggle.visible = false;
""",
        "if (name) name.text = player.name;":
            "if (name) name.text = _CleanPlayerName(CS2ArchiveVoice.names[String(player.xuid)] || player.name);\n"
            "			if (CS2ArchiveVoice.native) _StyleNativeSpeaking(notice, player, name);",
        "	function _RenderSpeakingPlayers(slots) {":
            """	function _CleanPlayerName(value) {
		return String(value == null ? "" : value).replace(/<[^>]*>?/g, "").replace(/\\s+/g, " ").trim();
	}
	function _StyleNativeSpeaking(notice, player, name) {
		var overlay = _Panel("SwiftDemoVoiceStatusOverlay");
		if (overlay) {
			overlay.style.margin = "0px 0px 168px 10px";
			overlay.style.width = "480px";
		}
		notice.style.backgroundColor = "#00000000";
		notice.style.border = "0px solid #00000000";
		notice.style.height = "26px";
		notice.style.width = "480px";
		notice.style.marginTop = "2px";
		if (name) {
			name.style.fontSize = "18px";
			name.style.fontWeight = "bold";
			// The stock class pins the label box at 28px and Panorama draws
			// Label text from the box TOP, so a centered box still renders
			// the text ~4px high next to the icon. Let the box hug the text
			// line (the class's vertical-align: center then centers it) and
			// nudge by the font's remaining ascent bias (measured: text
			// center 1.1px high at 1080p vs the speaker icon center).
			name.style.height = "fit-children";
			name.style.marginTop = "1px";
			name.style.color = player.team === "TERRORIST" ? "#E4AE39" : "#B8D4E8";
			name.style.textShadow = "1px 1px 0px 2.0 #000000ff";
		}
		var avatar = notice.FindChildTraverse("SwiftDemoSpeakingAvatar");
		if (avatar) {
			avatar.style.width = "22px";
			avatar.style.height = "22px";
			avatar.style.borderRadius = "3px";
		}
	}
	function _RenderSpeakingPlayers(slots) {""",
    }
    for before, after in replacements.items():
        if source.count(before) != 1:
            raise RuntimeError(f"Swift runtime does not match pinned version: {before}")
        source = source.replace(before, after)
    return source


def _vjs_resource(source: bytes) -> bytes:
    """Wrap raw Panorama JavaScript in a vjs_c resource (upstream compile-vjs).

    Byte-for-byte port of Swift's Rust sidecar (build_panorama_vjs_resource):
    a Source 2 vjs [Version 4] resource header, an empty RED2 block, and the
    UTF-8 JavaScript in DATA. Panorama executes the raw JS — no resource
    compiler is needed, which is what lets us override the runtime from a
    plain VPK on Linux.
    """
    source = source.removeprefix(b"\xef\xbb\xbf").strip(b" \t\n\r\x0b\x0c")
    resource = bytearray()
    resource += struct.pack("<IIII", 0, 0x0004_000C, 8, 2)  # size patched below
    resource += b"RED2" + struct.pack("<II", 28, 0)
    resource += b"DATA" + struct.pack("<II", 16, len(source))
    resource += b"\0" * (48 - len(resource))
    resource += source
    struct.pack_into("<I", resource, 0, len(resource))
    return bytes(resource)


def write_vpk(resources: dict[str, bytes]) -> bytes:
    """Write an inline VPK v1 dir with CRCs (compiled resources, no archives).

    v1 with the 12-byte header is exactly what Swift's voice-indexer emits
    for the session VPK and what upstream's launcher mounts on the live
    engine build — the same writer built this repo's session VPK since the
    first integration; only the (wrong, 28-byte) v2 header experiment was
    new, and v1 is the format with upstream evidence behind it.
    """
    groups: dict[str, dict[str, list[tuple[str, bytes]]]] = {}
    for name, data in sorted(resources.items()):
        path = Path(name)
        groups.setdefault(path.suffix[1:], {}).setdefault(path.parent.as_posix(), []).append((path.stem, data))
    tree, payload = bytearray(), bytearray()
    def string(value):
        tree.extend(value.encode("utf-8") + b"\0")
    for ext, paths in groups.items():
        string(ext)
        for parent, files in paths.items():
            string(parent)
            for stem, data in files:
                string(stem)
                tree.extend(struct.pack("<IHHIIH", zlib.crc32(data), 0, 0x7fff, len(payload), len(data), 0xffff))
                payload.extend(data)
            string("")
        string("")
    string("")
    return struct.pack("<III", 0x55aa1234, 1, len(tree)) + bytes(tree) + bytes(payload)


def read_vpk(data: bytes) -> dict[str, bytes]:
    """Validate/extract inline resources; supports upstream's VPK v1/v2."""
    signature, version, size = struct.unpack_from("<III", data)
    if signature != 0x55aa1234 or version not in (1, 2):
        raise ValueError("Unsupported VPK header")
    header = 12 if version == 1 else 28
    pos, end = header, header + size
    if end > len(data):
        raise ValueError("Truncated VPK tree")
    def string():
        nonlocal pos
        stop = data.index(b"\0", pos, end)
        result = data[pos:stop].decode("utf-8")
        pos = stop + 1
        return result
    resources = {}
    while ext := string():
        while parent := string():
            while stem := string():
                crc, preload, archive, offset, length, terminator = struct.unpack_from("<IHHIIH", data, pos)
                pos += 18
                if archive != 0x7fff or terminator != 0xffff:
                    raise ValueError("Expected inline VPK resource")
                if pos + preload > end or end + offset + length > len(data):
                    raise ValueError("Truncated VPK resource")
                body = data[pos:pos + preload] + data[end + offset:end + offset + length]
                pos += preload
                if zlib.crc32(body) != crc:
                    raise ValueError("VPK resource CRC mismatch")
                resources[f"{parent}/{stem}.{ext}"] = body
    return resources


def capture_profile(native: bool) -> str:
    """Footage identity. ``native`` (the shipped in-game restyle) is the
    bare profile; Swift's own demo-UI row format — the look the user
    rejected for renders — keeps the ``-chrome`` suffix."""
    return PROFILE if native else PROFILE + "-chrome"


def prepare(demo: Path, steam_id: str, output: Path, names: dict[str, str] | None = None,
            *, native: bool = False) -> tuple[Path, Path]:
    """Build per-demo data plus an adapted runtime, without touching CS2."""
    source = PACKAGE / "swift_demo_voice.js"
    indexer = PACKAGE / "swift-demo-voice-indexer.exe"
    menu = PACKAGE / "swift_demo_menu_override.vpk"
    if not all(p.is_file() for p in (source, indexer, menu)):
        raise RuntimeError("Swift DemoUI Pro missing. Run python cs2archive/overlay/swift_demoui.py --install")
    if _sha(source.read_bytes()) != JS_SHA256:
        raise RuntimeError("Swift runtime checksum mismatch; reinstall the pinned package")
    if _sha(indexer.read_bytes()) != INDEXER_SHA256 or _sha(menu.read_bytes()) != MENU_SHA256:
        raise RuntimeError("Swift binary checksum mismatch; reinstall the pinned package")
    # Import only when building: archive inspection and recovery need no demo parser.
    from cs2archive.faceit.mix_team_voice import load_team_map
    allowed = sorted(load_team_map(demo, steam_id))
    if not allowed or steam_id not in allowed:
        raise RuntimeError("Cannot identify the POV team for Swift voice indicators")
    stat = demo.stat()
    identity = {"profile": capture_profile(native), "demo": str(demo.resolve()), "size": stat.st_size,
                "mtime_ns": stat.st_mtime_ns, "steam_id": steam_id, "allowed": allowed,
                "names": names or {}, "native": bool(native)}
    key = _sha(json.dumps(identity, sort_keys=True).encode())[:20]
    work = output / ".swift-demoui" / key
    work.mkdir(parents=True, exist_ok=True)
    session = work / "session.vpk"
    manifest = work / "manifest.json"
    if session.is_file() and manifest.is_file():
        saved = json.loads(manifest.read_text())
        if saved.get("identity") == identity and saved.get("sha256") == _sha(session.read_bytes()):
            return menu, session
    def run(*args):
        argv, env = _windows_argv(indexer, *args)
        result = subprocess.run(argv, capture_output=True, text=True, timeout=600, env=env)
        if result.returncode:
            raise RuntimeError(f"Swift indexer failed: {result.stderr[-2000:]}")
        print(result.stdout.strip())
    data_vpk = work / "voice-data.vpk"
    run("build-session-vpk", demo.resolve(), data_vpk.resolve())
    resources = read_vpk(data_vpk.read_bytes())
    runtime = work / "swift_demo_voice.js"
    runtime.write_text(patch_runtime(source.read_text(encoding="utf-8"), allowed, names or {},
                                    native=native), encoding="utf-8")
    resources["panorama/scripts/hud/swift_demo_voice.vjs_c"] = _vjs_resource(runtime.read_bytes())
    packed = write_vpk(resources)
    if read_vpk(packed) != resources:
        raise RuntimeError("Swift session VPK verification failed")
    session.write_bytes(packed)
    manifest.write_text(json.dumps({"identity": identity, "sha256": _sha(packed)}, indent=2), encoding="utf-8")
    return menu, session


def _mounted_gameinfo(original: bytes) -> bytes:
    """Insert upstream's two VPK-file SearchPaths above the base ``Game csgo``.

    This is byte-compatible with Swift's own launcher (Cs2Manager::
    addOverrideSearchPath): the session VPK line goes above the menu VPK
    line, both above the stock ``Game csgo``, so the session overrides the
    runtime inside the menu VPK while stock pak01 content still loses to
    both. A VPK *file* entry is not a writable directory, so the engine's
    write root stays stock csgo — startmovie output lands in csgo/movie and
    the symlink/writable-root hacks of the old dir mount are gone.
    Use a SPACE after ``Game``: CSDM's Linux plugin installer does a naive
    replace("Game\\tcsgo", "Game\\tcsgo/csdm\\nGame\\tcsgo"); our tabbed
    entries with a csgo prefix are at risk, spaced lines are immune.
    """
    pattern = rb"(?m)^([ \t]*)Game[ \t]+csgo[ \t]*(?://[^\r\n]*)?\r?$"
    matches = re.findall(pattern, original)
    if not matches:
        raise RuntimeError("Cannot identify the base Game csgo SearchPath; refusing to modify gameinfo.gi")
    if len(matches) != 1:
        raise RuntimeError("Multiple base Game csgo SearchPaths; refusing to modify gameinfo.gi")
    if b"swift_demo_menu_override" in original or b"swift_demo_voice_session" in original:
        raise RuntimeError("A Swift mount is already active; restore that session first")
    newline = b"\r\n" if b"\r\n" in original else b"\n"
    indent = re.search(pattern, original).group(1)
    added = (indent + b"Game csgo/" + SESSION_VPK.encode() + newline
             + indent + b"Game csgo/" + MENU_VPK.encode() + newline)
    match = re.search(pattern, original)
    return original[:match.start()] + added + original[match.start():]


def _atomic_write(path: Path, data: bytes) -> None:
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".cs2archive-", delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def restore(csgo: Path) -> None:
    """Restore only our recorded session; refuse to overwrite concurrent edits."""
    journal = csgo / JOURNAL
    if not journal.exists():
        # No journal: nothing recorded about gameinfo.gi — but OUR mount
        # files (and only those) are still safe to reclaim, otherwise a run
        # that died between unlinking the journal and rmdiring the mount
        # leaves a directory that crashes the next mount (FileExistsError).
        _remove_mount_files(csgo)
        return
    state = json.loads(journal.read_text(encoding="utf-8"))
    gameinfo = csgo / "gameinfo.gi"
    original = base64.b64decode(state["original"])
    current = gameinfo.read_bytes()
    if current != original and _sha(current) != state["mounted_sha256"]:
        raise RuntimeError(f"gameinfo.gi changed during render. Preserve {journal} and restore manually")
    _atomic_write(gameinfo, original)
    _remove_mount_files(csgo)
    journal.unlink()


def _remove_mount_files(csgo: Path) -> None:
    """Reclaim our two override VPKs plus any pre-archive-4 mount dir.

    ``overrides/`` itself is stock (other content may live there), so only
    the two files upstream's launcher owns are removed, plus the legacy
    ``cs2archive_swift`` dir mount from the abandoned dir-SearchPath era —
    the engine also wrote startmovie output and ServerConfig.vdf into that
    one while it was the first writable root.
    """
    for name in (MENU_VPK, SESSION_VPK):
        (csgo / name).unlink(missing_ok=True)
    shutil.rmtree(csgo / LEGACY_MOUNT, ignore_errors=True)


def _live_render_processes() -> list[str]:
    """Live render processes as NAME:pid strings; empty ONLY when nothing is running.

    CR-10: a name whose process state cannot be queried is reported as ``<indeterminate>`` rather
    than omitted, so callers that treat a non-empty result as "a renderer is live" keep refusing
    to steal a mount they cannot rule out. The result is therefore never a pure pid list — check
    for the marker if you need to distinguish "nothing running" from "could not tell".
    """
    try:
        from cs2archive.render.hook_aware import RENDER_PROCESS_NAMES, _query_process
        out: list[str] = []
        for name in RENDER_PROCESS_NAMES:
            q = _query_process(name)
            if not q.known:
                out.append(f"{name}:<indeterminate>")
                continue
            for pid in sorted(q.pids):
                out.append(f"{name}:{pid}")
        return out
    except Exception:
        return ["<indeterminate>"]


@contextmanager
def mounted_hud(csgo: Path, menu: Path, session: Path):
    """Mount for one CSDM invocation (including retries), restore on any exit.

    Self-healing: a previous attempt killed between mount and restore strands
    the journal/mount (every abort/crash lands here — the normal path never
    restores). When no live render process exists, that mount is stale by
    definition, so restore it and continue instead of hard-failing. A live
    renderer (concurrent run, or our own outer attempt) still fails fast.
    """
    csgo = csgo.resolve()
    gameinfo = csgo / "gameinfo.gi"
    original = gameinfo.read_bytes()
    try:
        mounted = _mounted_gameinfo(original)
    except RuntimeError as e:
        if "already active" not in str(e):
            raise
        if _live_render_processes():
            raise RuntimeError(
                "A Swift mount is already active with a live renderer; "
                "refusing to steal it"
            ) from None
        print("  [swift] stranded mount found (no live renderer) — restoring, then mounting")
        restore(csgo)
        original = gameinfo.read_bytes()
        mounted = _mounted_gameinfo(original)
    journal = csgo / JOURNAL
    if journal.exists() or (csgo / MENU_VPK).exists() or (csgo / LEGACY_MOUNT).exists():
        if _live_render_processes():
            raise RuntimeError("Swift render session already active; use --restore after its CS2 session exits")
        print("  [swift] stranded session files found (no live renderer) — restoring, then mounting")
        restore(csgo)
    state = {"original": base64.b64encode(original).decode(), "mounted_sha256": _sha(mounted)}
    try:
        with journal.open("x", encoding="utf-8") as handle:
            json.dump(state, handle)
            handle.flush()
            os.fsync(handle.fileno())
    except FileExistsError as exc:
        raise RuntimeError("Swift render session already active; restore before continuing") from exc
    try:
        overrides = csgo / "overrides"
        overrides.mkdir(exist_ok=True)
        # Upstream's exact layout: the shipped menu VPK verbatim (layout,
        # styles, compiled runtime, fallback voice data, its localization
        # subset) plus our session VPK above it (generated voice data +
        # adapted runtime). No merging, no pak01_dir, no write-root symlinks:
        # VPK-file SearchPaths are not writable directories, so startmovie
        # keeps writing to stock csgo/movie exactly where CSDM looks.
        _atomic_write(csgo / MENU_VPK, menu.read_bytes())
        _atomic_write(csgo / SESSION_VPK, session.read_bytes())
        _atomic_write(gameinfo, mounted)
        print(
            f"  [swift] mounted {MENU_VPK} + {SESSION_VPK} "
            f"(upstream Game-vpk SearchPaths above Game csgo; space-sep to dodge CSDM clobber)",
            flush=True,
        )
        yield
    finally:
        restore(csgo)


def validate_render_profile(output: Path, style: str, steam_id: str) -> None:
    """Do not resume old footage as if it contained the new baked-in HUD."""
    enabled = style == "swift"
    marker = output / HUD_MARKER
    expected = {"profile": capture_profile(True) if enabled else "off", "steam_id": steam_id}
    recorded = json.loads(marker.read_text()) if marker.is_file() else None
    has_video = any(output.glob("round-*.mp4")) or any(output.glob("batch-*.mp4")) or (output / "combined.mp4").exists()
    if has_video and recorded != expected and (enabled or recorded is not None):
        raise RuntimeError("Existing render uses a different voice indicator style. Keep its saved progress; "
                           "use a new --output folder for Swift.")
    output.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps(expected, indent=2), encoding="utf-8")


def require_swift_capture(output: Path, steam_id: str, *, native: bool = True) -> None:
    marker = output / HUD_MARKER
    expected = {"profile": capture_profile(native), "steam_id": steam_id}
    if not marker.is_file() or json.loads(marker.read_text()) != expected:
        raise RuntimeError("Swift speaker indicators must be captured in step 2. This saved render "
                           "does not have them. Render "
                           "Swift into a new output folder; do not delete saved pipeline progress.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--install", action="store_true")
    parser.add_argument("--restore", action="store_true")
    parser.add_argument("--demo", type=Path)
    parser.add_argument("--steam-id")
    parser.add_argument("--output", type=Path, default=ROOT / "renders/swift-preview")
    args = parser.parse_args()
    if args.install:
        install()
    elif args.restore:
        from cs2archive.config import settings
        restore(Path(settings.cs2_cfg_dir).parent)
    elif args.demo and args.steam_id:
        menu, session = prepare(args.demo, args.steam_id, args.output)
        print(f"Prepared (game unchanged): {menu}\n{session}")
    else:
        parser.error("Use --install, --restore, or --demo with --steam-id")


if __name__ == "__main__":
    main()
