"""The upload receipt must record the LOCAL publish time for every upload.

`upload_video()` writes ``publish_at_utc`` from the insert response but not the
local ``publish_at`` wall clock that the rest of the repo reads. The caller only
called ``_record_publish_meta`` for a FRESH upload, on the theory that a resumed
session "already recorded" the time — it does not. So every resumed upload
(KSCERATO Mirage, donk Ancient, ropz Mirage — 2026-11-16/17) ended with
``publish_at: None`` while YouTube had a real ``publishAt``, which also hides a
lost receipt from anyone inspecting the meta.
"""
import json
from pathlib import Path


def test_record_publish_meta_derives_local_time(tmp_path):
    from cs2archive.upload import upload_youtube as uy

    meta = tmp_path / "upload_meta.json"
    meta.write_text(json.dumps({
        "upload_status": "completed",
        "youtube_id": "abc",
        "publish_at_utc": "2026-11-17T05:30:00Z",
    }), encoding="utf-8")

    uy._record_publish_meta(str(meta), "Australia/Sydney", "2026-11-17T05:30:00Z")

    data = json.loads(meta.read_text(encoding="utf-8"))
    assert data["publish_at"] == "2026-11-17 16:30"
    assert data["publish_timezone"] == "Australia/Sydney"


def test_record_publish_meta_is_a_noop_without_a_schedule(tmp_path):
    """An unscheduled (public) upload must not gain a bogus publish_at."""
    from cs2archive.upload import upload_youtube as uy

    meta = tmp_path / "upload_meta.json"
    meta.write_text(json.dumps({
        "upload_status": "completed",
        "youtube_id": "abc",
        "publish_at_utc": None,
    }), encoding="utf-8")

    uy._record_publish_meta(str(meta), "Australia/Sydney", None)

    data = json.loads(meta.read_text(encoding="utf-8"))
    assert "publish_at" not in data


def test_recorder_runs_for_resumed_uploads_too():
    """The call must not sit inside `if publish_at_utc:` (the resume path).

    A resumed session returns no fresh ``publish_at_utc``, so guarding the
    recorder with that condition is exactly how resumed uploads lost their
    local publish time. Checked on the AST rather than the text so a comment
    between the guard and the call cannot hide it.
    """
    import ast

    src = Path('cs2archive/upload/upload_youtube.py').read_text(encoding='utf-8')
    tree = ast.parse(src)

    def calls_recorder(node) -> bool:
        for sub in ast.walk(node):
            if isinstance(sub, ast.Call):
                fn = sub.func
                name = getattr(fn, 'id', None) or getattr(fn, 'attr', None)
                if name == '_record_publish_meta':
                    return True
        return False

    guarded = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.If)
        and isinstance(node.test, ast.Name)
        and node.test.id == 'publish_at_utc'
        and any(calls_recorder(stmt) for stmt in node.body)
    ]
    assert not guarded, (
        "the publish-time recorder is guarded by `if publish_at_utc`, so resumed "
        "uploads never record a local publish_at")
