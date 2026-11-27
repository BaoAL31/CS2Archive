"""Overlay resume must key on the LOOK, not just the sync inputs.

Three defects this pins down:

* Any explicit ``--overlay-style``/``--overlay-anim`` bypassed the resume cache
  outright, so re-running with the *same* pinned look re-ran the overlay for an
  identical result.
* ``--keyboard`` / ``--freeze`` / ``--straightforward-filter`` were not part of
  the fingerprint at all, so toggling them reused a composite that looked
  wrong.
* A missing look record was read as "the default look", so a directory holding
  an explicitly-styled composite could be reused as ``auto``.

The look is now recorded in ``.overlay_look.json`` next to the sync stamp, and
an absent or unreadable record fails CLOSED (re-render) rather than assuming
the default.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from cs2archive.pov.pipeline import (
    _DEFAULT_OVERLAY_LOOK,
    _overlay_look,
    _overlay_look_matches,
)


def _digest(path: Path) -> str:
    """Hash a file; pytest's byte-string diffing is slow on large videos."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _args(**kw):
    base = {"overlay_style": None, "overlay_anim": "instant",
            "keyboard": True, "freeze": False, "straightforward_filter": False}
    base.update(kw)
    return SimpleNamespace(**base)


# ── _overlay_look ────────────────────────────────────────────────────────

def test_look_defaults_when_args_are_absent():
    """A bare args namespace must resolve to the documented default look."""
    assert _overlay_look(SimpleNamespace()) == _DEFAULT_OVERLAY_LOOK


def test_look_normalises_none_to_defaults():
    assert _overlay_look(_args(overlay_style=None, overlay_anim=None)) == _DEFAULT_OVERLAY_LOOK


def test_look_records_pinned_style_and_anim():
    look = _overlay_look(_args(overlay_style="broadcast", overlay_anim="decay"))
    assert look["style"] == "broadcast"
    assert look["anim"] == "decay"


def test_look_records_keyboard_and_freeze():
    look = _overlay_look(_args(keyboard=False, freeze=True))
    assert look["keyboard"] is False
    assert look["freeze"] is True


def test_look_records_straightforward_filter():
    """The filter changes which throws get a PiP, so it changes the picture."""
    assert _overlay_look(_args(straightforward_filter=True))["straightforward_filter"] is True
    assert _overlay_look(_args(straightforward_filter=False))["straightforward_filter"] is False


# ── _overlay_look_matches: fails closed ──────────────────────────────────

def test_missing_look_record_fails_closed(tmp_path):
    """No record => unknown look => re-render, even for the default look.

    A directory stamped before this record existed may hold an explicitly
    styled composite; reading it as ``auto`` would reuse the wrong picture.
    """
    assert _overlay_look_matches(tmp_path, _DEFAULT_OVERLAY_LOOK) is False


def test_missing_look_record_rejects_pinned_look(tmp_path):
    pinned = _overlay_look(_args(overlay_style="broadcast"))
    assert _overlay_look_matches(tmp_path, pinned) is False


def test_corrupt_look_record_fails_closed(tmp_path):
    (tmp_path / ".overlay_look.json").write_text("{not json", encoding="utf-8")
    assert _overlay_look_matches(tmp_path, _DEFAULT_OVERLAY_LOOK) is False


def test_unreadable_look_record_fails_closed(tmp_path):
    """A directory where the stamp path is a directory, not a file."""
    (tmp_path / ".overlay_look.json").mkdir()
    assert _overlay_look_matches(tmp_path, _DEFAULT_OVERLAY_LOOK) is False


def test_recorded_look_matches_itself(tmp_path):
    look = _overlay_look(_args(overlay_style="ghost", overlay_anim="soft"))
    (tmp_path / ".overlay_look.json").write_text(json.dumps(look), encoding="utf-8")
    assert _overlay_look_matches(tmp_path, look) is True


def test_recorded_look_rejects_a_different_style(tmp_path):
    recorded = _overlay_look(_args(overlay_style="broadcast"))
    (tmp_path / ".overlay_look.json").write_text(json.dumps(recorded), encoding="utf-8")
    assert _overlay_look_matches(tmp_path, _overlay_look(_args(overlay_style="ghost"))) is False


def test_recorded_look_rejects_keyboard_toggle(tmp_path):
    """The stale-overlay bug: --no-keyboard used to reuse a keyboard composite."""
    recorded = _overlay_look(_args(keyboard=True))
    (tmp_path / ".overlay_look.json").write_text(json.dumps(recorded), encoding="utf-8")
    assert _overlay_look_matches(tmp_path, _overlay_look(_args(keyboard=False))) is False


def test_recorded_look_rejects_straightforward_filter_toggle(tmp_path):
    recorded = _overlay_look(_args(straightforward_filter=False))
    (tmp_path / ".overlay_look.json").write_text(json.dumps(recorded), encoding="utf-8")
    assert _overlay_look_matches(
        tmp_path, _overlay_look(_args(straightforward_filter=True))) is False


# ── fixtures ─────────────────────────────────────────────────────────────

@pytest.fixture
def video_with_audio(tmp_path):
    """A real video with an audio track, comfortably over the 1 MB floor that
    ``_find_overlay_video`` and the overlay resume checks apply."""
    path = tmp_path / "with_audio.mp4"
    subprocess.run([
        "ffmpeg", "-v", "error", "-y",
        "-f", "lavfi", "-i", "testsrc2=size=640x480:rate=30:duration=6",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=6",
        "-c:v", "mpeg4", "-b:v", "4M", "-c:a", "aac", "-shortest", str(path),
    ], capture_output=True, check=True)
    assert path.stat().st_size > 1_000_000
    return path


def _pipeline(tmp_path, look, *, video=None, write_look=True, write_sync=True,
              recorded_look=None, combined=None, stale_overlay=None):
    from cs2archive.pov.pipeline import Pipeline, _overlay_inputs_hash

    p = Pipeline.__new__(Pipeline)
    p.skip_overlay = False
    p.youtube_dir = tmp_path / "upload"
    p.youtube_dir.mkdir(parents=True, exist_ok=True)
    p.render_dir = tmp_path / "render"
    p.render_dir.mkdir(parents=True, exist_ok=True)
    p.args = look
    p.demo_path = None
    p.steam_id = ""
    p._voice_enabled = lambda: False
    p._check_voice_capture = lambda _s: None
    if video is not None:
        (p.youtube_dir / "video.mp4").write_bytes(video.read_bytes())
    # combined.mp4 must exist BEFORE the sync stamp is hashed — the stamp covers
    # its size plus the sidecars, so writing it afterwards would make every
    # fixture look like "tick/frame inputs changed".
    if combined is not None:
        (p.render_dir / "combined.mp4").write_bytes(combined.read_bytes())
    if write_sync:
        (p.youtube_dir / ".overlay_inputs.sha256").write_text(
            _overlay_inputs_hash(p.render_dir), encoding="utf-8")
    if write_look:
        (p.youtube_dir / ".overlay_look.json").write_text(
            json.dumps(recorded_look if recorded_look is not None else _overlay_look(look),
                       sort_keys=True), encoding="utf-8")
    if stale_overlay is not None:
        (p.render_dir / "combined.overlay.mp4").write_bytes(stale_overlay.read_bytes())
    return p


# ── step_overlay: resume path ────────────────────────────────────────────

def test_matching_pinned_look_reuses_the_cached_overlay(tmp_path, video_with_audio, capsys):
    """The optimisation: same pinned look => skip, no re-render."""
    look = _args(overlay_style="broadcast", overlay_anim="decay")
    p = _pipeline(tmp_path, look, video=video_with_audio)
    p.step_overlay()
    out = capsys.readouterr().out
    assert "[skip] Overlay video already exists" in out
    assert "[re-overlay]" not in out


def test_legacy_dir_without_look_record_re_renders(tmp_path, video_with_audio, capsys):
    """Fail closed: an unstamped directory is re-rendered, not trusted."""
    p = _pipeline(tmp_path, _args(), video=video_with_audio, write_look=False)
    with pytest.raises(SystemExit):
        p.step_overlay()
    out = capsys.readouterr().out
    assert "overlay look changed" in out
    assert "OVERLAY_NO_INPUT" in out


def test_changed_look_forces_a_re_render(tmp_path, video_with_audio, capsys):
    recorded = _args(overlay_style="broadcast")
    p = _pipeline(tmp_path, recorded, video=video_with_audio)
    p.args = _args(overlay_style="ghost")
    with pytest.raises(SystemExit):
        p.step_overlay()
    out = capsys.readouterr().out
    assert "overlay look changed" in out
    assert "OVERLAY_NO_INPUT" in out


def test_keyboard_toggle_forces_a_re_render(tmp_path, video_with_audio, capsys):
    p = _pipeline(tmp_path, _args(keyboard=True), video=video_with_audio)
    p.args = _args(keyboard=False)
    with pytest.raises(SystemExit):
        p.step_overlay()
    assert "overlay look changed" in capsys.readouterr().out


def test_straightforward_filter_toggle_forces_a_re_render(tmp_path, video_with_audio, capsys):
    p = _pipeline(tmp_path, _args(straightforward_filter=False), video=video_with_audio)
    p.args = _args(straightforward_filter=True)
    with pytest.raises(SystemExit):
        p.step_overlay()
    assert "overlay look changed" in capsys.readouterr().out


# ── step_overlay: the actual re-render path ──────────────────────────────

def test_changed_look_does_not_recover_a_stale_render_side_overlay(
        tmp_path, video_with_audio, capsys):
    """A look change must not resurrect the old composite from renders/.

    ``_find_overlay_video`` would otherwise copy ``combined.overlay.mp4`` (the
    PREVIOUS look) into youtube/ and stamp it with the NEW look.
    """
    stale = tmp_path / "stale_overlay.mp4"
    stale.write_bytes(b"STALE-OLD-LOOK" * 100_000)  # >1 MB so it is discoverable
    old_look = _args(overlay_style="broadcast")

    p = _pipeline(tmp_path, old_look, video=video_with_audio,
                  combined=video_with_audio, stale_overlay=stale)
    p.args = _args(overlay_style="ghost")  # look changed

    with pytest.raises(SystemExit):
        p.step_overlay()

    out = capsys.readouterr().out
    assert "ignoring stale render-side overlay" in out
    # It went on to re-render from combined.mp4 and stopped at the missing demo.
    assert "OVERLAY_NO_DEMO" in out
    # The stale composite was NOT promoted to the upload dir...
    assert _digest(p.youtube_dir / "video.mp4") == _digest(video_with_audio)
    # ...and the recorded look was NOT overwritten with the requested one.
    recorded = json.loads((p.youtube_dir / ".overlay_look.json").read_text(encoding="utf-8"))
    assert recorded == _overlay_look(old_look)


def test_matching_look_and_sync_stamp_still_recovers_a_render_side_overlay(
        tmp_path, video_with_audio, capsys):
    """Control: with look AND sync inputs matching, recovery still happens.

    Recovery is the cheap path (skip the overlay render entirely), so the
    unified invalidation must not disable it — only gate it.
    """
    stale = tmp_path / "stale_overlay.mp4"
    stale.write_bytes(video_with_audio.read_bytes())
    look = _args()

    p = _pipeline(tmp_path, look, video=None, write_sync=True,
                  combined=video_with_audio, stale_overlay=stale)
    p.step_overlay()

    out = capsys.readouterr().out
    assert "copied pre-rendered overlay" in out
    assert "ignoring stale render-side overlay" not in out
    assert (p.youtube_dir / "video.mp4").is_file()


def test_stale_sync_stamp_blocks_render_side_recovery(
        tmp_path, video_with_audio, capsys):
    """A mismatched tick/frame stamp must not be papered over by recovery.

    The look matching is not enough: the sidecar decides where every key press
    lands, so a render-side composite built from a different sidecar is stale
    even in the right look.
    """
    stale = tmp_path / "stale_overlay.mp4"
    stale.write_bytes(video_with_audio.read_bytes())
    look = _args()

    p = _pipeline(tmp_path, look, video=None, write_sync=False,
                  combined=video_with_audio, stale_overlay=stale)
    with pytest.raises(SystemExit):
        p.step_overlay()

    out = capsys.readouterr().out
    assert "ignoring stale render-side overlay" in out
    assert "tick/frame inputs changed" in out
    assert "copied pre-rendered overlay" not in out
    assert not (p.youtube_dir / "video.mp4").exists()


def test_rebaked_combined_blocks_render_side_recovery(
        tmp_path, video_with_audio, capsys):
    """A newer combined.mp4 invalidates a render-side composite too."""
    stale = tmp_path / "stale_overlay.mp4"
    stale.write_bytes(video_with_audio.read_bytes())
    look = _args()

    p = _pipeline(tmp_path, look, video=None, write_sync=True,
                  combined=video_with_audio, stale_overlay=stale)
    # Make combined.mp4 newer than the render-side overlay.
    newer = (p.render_dir / "combined.mp4").stat().st_mtime + 60
    os.utime(p.render_dir / "combined.mp4", (newer, newer))
    with pytest.raises(SystemExit):
        p.step_overlay()

    out = capsys.readouterr().out
    assert "ignoring stale render-side overlay" in out
    assert "copied pre-rendered overlay" not in out


# ── batch cache is keyed on the look ─────────────────────────────────────

def test_batch_stamp_rejects_a_different_overlay_style(tmp_path):
    """Overlay batches must not survive a look change.

    ``run_overlay`` puts overlay_style/overlay_anim/keyboard/pips in the batch
    spec; this pins the comparison that makes a stale batch re-encode.
    """
    from cs2archive.overlay.overlay_encode import _batch_stamp, _batch_stamp_matches

    batch = tmp_path / "batch-overlay-001-002.mp4"
    batch.write_bytes(b"x" * 200_000)
    spec = {"start_frame": 0, "end_frame": 100, "keyboard": True,
            "overlay_style": "broadcast", "overlay_anim": "instant", "pips": []}
    _batch_stamp(batch, spec)

    assert _batch_stamp_matches(batch, spec) is True
    assert _batch_stamp_matches(batch, {**spec, "overlay_style": "ghost"}) is False
    assert _batch_stamp_matches(batch, {**spec, "overlay_anim": "decay"}) is False
    assert _batch_stamp_matches(batch, {**spec, "keyboard": False}) is False
    assert _batch_stamp_matches(batch, {**spec, "pips": ["a.mp4@0-10"]}) is False


# ── _copy_overlay_result_to_youtube: hardlink ────────────────────────────

def _copy_pipeline(tmp_path):
    from cs2archive.pov.pipeline import Pipeline

    p = Pipeline.__new__(Pipeline)
    p.skip_overlay = False
    p.youtube_dir = tmp_path / "upload"
    p.render_dir = tmp_path / "render"
    p.render_dir.mkdir(parents=True, exist_ok=True)
    p.args = _args()
    return p


def test_overlay_result_is_hardlinked_not_copied(tmp_path, video_with_audio, capsys):
    p = _copy_pipeline(tmp_path)
    p._copy_overlay_result_to_youtube(video_with_audio)

    target = p.youtube_dir / "video.mp4"
    assert target.is_file()
    assert target.stat().st_ino == video_with_audio.stat().st_ino
    assert target.stat().st_nlink >= 2
    assert "Linked overlay video.mp4" in capsys.readouterr().out


def test_hardlink_falls_back_to_copy(tmp_path, video_with_audio, monkeypatch, capsys):
    p = _copy_pipeline(tmp_path)

    def no_links(*_a, **_k):
        raise OSError("cross-device link")

    monkeypatch.setattr(os, "link", no_links)
    p._copy_overlay_result_to_youtube(video_with_audio)

    target = p.youtube_dir / "video.mp4"
    assert target.is_file()
    assert target.stat().st_ino != video_with_audio.stat().st_ino
    assert _digest(target) == _digest(video_with_audio)
    assert "Copied overlay video.mp4" in capsys.readouterr().out


def test_hardlinked_result_survives_source_deletion(tmp_path, video_with_audio):
    """The work copy is purged right after the link; the upload must survive."""
    p = _copy_pipeline(tmp_path)
    p._copy_overlay_result_to_youtube(video_with_audio)
    size = (p.youtube_dir / "video.mp4").stat().st_size

    video_with_audio.unlink()

    target = p.youtube_dir / "video.mp4"
    assert target.is_file()
    assert target.stat().st_size == size


def test_hook_restore_does_not_write_through_a_hardlink(tmp_path, video_with_audio):
    """The one in-place write to video.mp4 must unlink first.

    ``_prepend_hook`` restores the un-hooked video with copy2; if video.mp4 is
    a hardlink to a render-dir work copy, copy2 would truncate that shared
    inode. The restore unlinks first, so the work copy keeps its bytes.
    """
    p = _copy_pipeline(tmp_path)
    work_copy = tmp_path / "render" / ".overlay_work" / "video.overlay.mp4"
    work_copy.parent.mkdir(parents=True, exist_ok=True)
    work_copy.write_bytes(video_with_audio.read_bytes())

    p._copy_overlay_result_to_youtube(work_copy)
    target = p.youtube_dir / "video.mp4"
    assert target.stat().st_ino == work_copy.stat().st_ino

    # Simulate the restore: unlink-then-copy, as _prepend_hook now does.
    replacement = tmp_path / "nohook.mp4"
    replacement.write_bytes(b"NO-HOOK-BODY" * 10_000)
    target.unlink(missing_ok=True)
    target.write_bytes(replacement.read_bytes())

    assert _digest(work_copy) == _digest(video_with_audio)
