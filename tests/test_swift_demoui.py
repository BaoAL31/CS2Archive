"""Swift HUD integration must never leave the user's game configuration changed."""
from pathlib import Path
import struct
import sys

import pytest

from cs2archive.overlay.swift_demoui import (
    PACKAGE, mounted_hud, patch_runtime, read_vpk, write_vpk,
    restore, validate_render_profile, require_swift_capture,
)


@pytest.fixture(autouse=True)
def _deterministic_render_processes(monkeypatch):
    """Pin live-render detection so this file does not depend on the real machine.

    CR-16: mounted_hud() consults _live_render_processes() to decide whether an existing
    mount may be stolen/restored. That reads real tasklist output, so a transient query
    failure (or an unrelated cs2/HLAE process on the box) changed the decision and made
    these tests intermittent — they pass alone and fail in a full run. The subject here is
    mount/restore semantics, not process detection: the refusal logic itself is covered in
    tests/test_swift_mount_heal.py, which patches the function deliberately.
    """
    monkeypatch.setattr("cs2archive.overlay.swift_demoui._live_render_processes", lambda: [])


def test_mount_restores_exact_gameinfo_after_render_failure(tmp_path, monkeypatch):
    # CR-16: the nested block below asserts the "session already active" refusal, which
    # mounted_hud only raises when a live renderer is detected. That used to depend on real
    # ambient processes, so the test passed or failed with whatever happened to be running on the
    # machine. State the intent explicitly instead.
    monkeypatch.setattr("cs2archive.overlay.swift_demoui._live_render_processes",
                        lambda: ["cs2.exe:4242"])
    csgo = tmp_path / "csgo"
    csgo.mkdir()
    original = b'"GameInfo"\r\n{\r\n SearchPaths\r\n {\r\n  Game\tcsgo\r\n  Mod csgo // mods\r\n }\r\n}\r\n'
    (csgo / "gameinfo.gi").write_bytes(original)
    menu, session = tmp_path / "menu.vpk", tmp_path / "session.vpk"
    menu.write_bytes(write_vpk({"panorama/layout/hud/menu.vxml_c": b"menu"}))
    session.write_bytes(write_vpk({"panorama/scripts/hud/session.vjs_c": b"session"}))
    with pytest.raises(RuntimeError, match="render failed"):
        with mounted_hud(csgo, menu, session):
            text = (csgo / "gameinfo.gi").read_text()
            # Upstream launcher's exact mechanism (Cs2Manager.cpp): two
            # VPK-file Game SearchPaths, session above menu above stock
            # csgo. VPK files are not writable dirs, so no symlinks and no
            # pak01 merge — the stock csgo write root is untouched.
            assert "Game csgo/overrides/swift_demo_voice_session.vpk" in text
            assert "Game csgo/overrides/swift_demo_menu_override.vpk" in text
            assert text.index("swift_demo_voice_session") < text.index("swift_demo_menu_override")
            assert text.index("swift_demo_menu_override") < text.index("Game\tcsgo")
            assert read_vpk((csgo / "overrides/swift_demo_menu_override.vpk").read_bytes()) == {
                "panorama/layout/hud/menu.vxml_c": b"menu",
            }
            assert read_vpk((csgo / "overrides/swift_demo_voice_session.vpk").read_bytes()) == {
                "panorama/scripts/hud/session.vjs_c": b"session",
            }
            # Space after "Game" so CSDM's tab-only replace("Game\\tcsgo", ...)
            # cannot rewrite Swift paths into Game\\tcsgo/csdm.
            clobbered = text.replace("Game\tcsgo", "Game\tcsgo/csdm\nGame\tcsgo", 1)
            assert "Game csgo/overrides/swift_demo_voice_session.vpk" in clobbered
            with pytest.raises(RuntimeError, match="active|restore"):
                with mounted_hud(csgo, menu, session):
                    pass
            raise RuntimeError("render failed")
    assert (csgo / "gameinfo.gi").read_bytes() == original
    assert not (csgo / "overrides/swift_demo_menu_override.vpk").exists()
    assert not (csgo / "overrides/swift_demo_voice_session.vpk").exists()


def test_vpk_roundtrip_preserves_resource_names_bytes_and_crc():
    resources = {
        "panorama/scripts/hud/swift_demo_voice_data.vjs_c": b"data\0\xff",
        "panorama/scripts/hud/swift_demo_voice.vjs_c": b"script",
    }
    packed = write_vpk(resources)
    # Upstream session-VPK format (sidecar build_session_vpk): v1, 12-byte header.
    header_sig, header_ver, tree_size = struct.unpack_from("<III", packed)
    assert header_sig == 0x55AA1234 and header_ver == 1
    assert tree_size + 12 < len(packed)
    assert read_vpk(packed) == resources
    with pytest.raises(ValueError, match="CRC"):
        read_vpk(packed[:-1] + bytes([packed[-1] ^ 1]))


def test_vjs_resource_matches_upstream_sidecar_wrap():
    import struct as _struct
    from cs2archive.overlay.swift_demoui import _vjs_resource
    source = b'"use strict";var SwiftDemoVoiceData={"schemaVersion":1};'
    resource = _vjs_resource(b"\xef\xbb\xbf" + b"  \n" + source + b"\n ")
    assert resource[48:] == source
    assert _struct.unpack_from("<I", resource, 0)[0] == len(resource)  # patched file size
    assert _struct.unpack_from("<I", resource, 4)[0] == 0x0004_000C  # vjs version 4
    assert _struct.unpack_from("<I", resource, 8)[0] == 8  # Source 2 resource version
    assert resource[16:20] == b"RED2" and _struct.unpack_from("<I", resource, 20)[0] == 28
    assert resource[28:32] == b"DATA" and _struct.unpack_from("<I", resource, 32)[0] == 16
    assert _struct.unpack_from("<I", resource, 36)[0] == len(source)


def test_unrecognized_gameinfo_is_never_modified(tmp_path):
    original = b"changed format without Game csgo"
    (tmp_path / "gameinfo.gi").write_bytes(original)
    with pytest.raises(RuntimeError, match="refusing"):
        with mounted_hud(tmp_path, Path("absent"), Path("absent")):
            pass
    assert (tmp_path / "gameinfo.gi").read_bytes() == original
    assert not (tmp_path / ".cs2archive-swift-session.json").exists()


def test_concurrent_edit_is_preserved_and_recovery_keeps_original(tmp_path):
    import base64
    import json
    original = b"SearchPaths\n{\n Game csgo\n Mod csgo\n}\n"
    gameinfo = tmp_path / "gameinfo.gi"
    gameinfo.write_bytes(original)
    menu, session = tmp_path / "a.vpk", tmp_path / "b.vpk"
    menu.write_bytes(write_vpk({"panorama/layout/hud/a.vxml_c": b"a"}))
    session.write_bytes(write_vpk({"panorama/scripts/hud/b.vjs_c": b"b"}))
    with pytest.raises(RuntimeError, match="changed during render"):
        with mounted_hud(tmp_path, menu, session):
            gameinfo.write_bytes(b"a concurrent user edit")
    journal = tmp_path / ".cs2archive-swift-session.json"
    assert base64.b64decode(json.loads(journal.read_text())["original"]) == original
    assert gameinfo.read_bytes() == b"a concurrent user edit"
    gameinfo.write_bytes(original)
    restore(tmp_path)
    assert not journal.exists()


def test_existing_footage_requires_compatible_profile_and_is_not_deleted(tmp_path):
    clip = tmp_path / "round-001.mp4"
    clip.write_bytes(b"saved progress")
    with pytest.raises(RuntimeError, match="different voice indicator"):
        validate_render_profile(tmp_path, "swift", "123")
    with pytest.raises(RuntimeError, match="step 2"):
        require_swift_capture(tmp_path, "123")
    validate_render_profile(tmp_path, "off", "123")
    assert clip.read_bytes() == b"saved progress"


def test_swift_profile_can_resume_but_cannot_change_player_or_style(tmp_path):
    validate_render_profile(tmp_path, "swift", "123")
    (tmp_path / "round-001.mp4").write_bytes(b"new footage")
    validate_render_profile(tmp_path, "swift", "123")
    require_swift_capture(tmp_path, "123")
    for style, player in (("off", "123"), ("swift", "456")):
        with pytest.raises(RuntimeError):
            validate_render_profile(tmp_path, style, player)


def test_native_in_game_restyle_is_the_shipped_row_format():
    # The user's requirement (2026-12-04): renders use the plain in-game HUD
    # look, NOT Swift's own demo-UI dark-bar rows. The restyle must keep
    # Swift's detection/data pipeline and only change the row presentation.
    source = (PACKAGE / "swift_demo_voice.js").read_text(encoding="utf-8")
    native = patch_runtime(source, ["111"], {}, native=True)
    assert '"native": true' in native
    assert 'notice.style.backgroundColor = "#00000000"' in native
    assert native.count("function _StyleNativeSpeaking(") == 1
    # Swift-format rows remain available for comparison footage.
    swift = patch_runtime(source, ["111"], {}, native=False)
    assert '"native": false' in swift
    assert "if (CS2ArchiveVoice.native) _StyleNativeSpeaking" in swift


def test_pinned_runtime_filters_team_after_slot_change_and_never_changes_audio(tmp_path):
    import subprocess
    import shutil
    source = PACKAGE / "swift_demo_voice.js"
    node = shutil.which("node") or r"C:\Program Files\nodejs\node.exe"
    if not source.is_file() or not Path(node).is_file():
        pytest.skip("Install Swift package and Node for actual upstream-runtime verification")
    adapted = tmp_path / "hud.js"
    adapted.write_text(patch_runtime(source.read_text(encoding="utf-8"), ["111", "222"], {"111": "donk"}), encoding="utf-8")
    harness = Path(__file__).with_name("swift_demoui_runtime.cjs")
    result = subprocess.run([node, str(harness), str(adapted)], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


def test_renderer_mounts_prepared_hud_with_names_and_restores_on_failure(tmp_path, monkeypatch):
    import cs2archive.pov.render_pov as render_pov
    from cs2archive.overlay import swift_demoui
    from types import SimpleNamespace
    gameinfo = tmp_path / "gameinfo.gi"
    original = b"SearchPaths\n{\n Game csgo\n Mod csgo\n}\n"
    gameinfo.write_bytes(original)
    menu, session = tmp_path / "menu-source.vpk", tmp_path / "session-source.vpk"
    menu.write_bytes(write_vpk({"panorama/layout/hud/menu.vxml_c": b"menu"}))
    session.write_bytes(write_vpk({"panorama/scripts/hud/session.vjs_c": b"session"}))
    calls = []
    def prepared(demo, steam_id, output, names, *, native=False):
        calls.append((demo, steam_id, output, names, native))
        return menu, session
    # render_pov requests the native in-game restyle (the shipped look).
    monkeypatch.setattr(swift_demoui, "prepare", prepared)
    # demoparser2 is installed on Linux, and _demo_player_names would really parse
    # this fake path and hard-fail (RENDER_DEMO_NAMES_UNAVAILABLE) before the mount.
    monkeypatch.setattr(render_pov, "_demo_player_names", lambda demo: {})
    monkeypatch.setattr(render_pov, "GAME_CFG", tmp_path / "cfg")
    args = SimpleNamespace(voice_indicators="swift", rename='{"123":"donk"}')
    with pytest.raises(RuntimeError, match="capture failed"):
        with render_pov._voice_hud_session("demo.dem", tmp_path, "123", args):
            assert b"swift_demo_voice_session.vpk" in gameinfo.read_bytes()
            raise RuntimeError("capture failed")
    assert calls == [(Path("demo.dem"), "123", tmp_path, {"123": "donk"}, True)]
    assert gameinfo.read_bytes() == original
    args.voice_indicators = "off"
    with render_pov._voice_hud_session("demo.dem", tmp_path, "123", args):
        assert gameinfo.read_bytes() == original
    assert len(calls) == 1
    assert gameinfo.read_bytes() == original
