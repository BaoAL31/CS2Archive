"""csdm json exits 0 with "unknown demo source" and writes nothing.

PBDEMS2 demos (PGL / BLAST Rivals) hit this. Step 1 used to gate the
``--source challengermode`` retry on the exit code alone, so every new BLAST
card died with ANALYZE_NO_JSON (2026-11-14) even though `csdm analyze` had
already needed the same fallback.
"""
from pathlib import Path
from unittest.mock import Mock


def _pipeline(tmp_path):
    from cs2archive.pov import pipeline

    obj = pipeline.Pipeline.__new__(pipeline.Pipeline)
    obj.demo_path = tmp_path / "match.dem"
    obj.demo_path.write_bytes(b"x")
    obj.state = {"data": {}}
    obj.render_dir = tmp_path
    obj.run_id = "t"
    obj.player = "p"
    obj.map_name = "m"
    obj.steam_id = "1"
    obj.meta = {}
    obj.args = type("A", (), {})()
    return obj


def test_json_retries_with_source_on_zero_exit(tmp_path, monkeypatch):
    from cs2archive.pov import pipeline

    calls = []

    def fake_run(cmd, **kw):
        calls.append(list(cmd))
        if "--output-folder" not in cmd:      # the `csdm analyze` call
            return Mock(returncode=0, stdout="Analyzing demo... done", stderr="")
        if "--source" in cmd:
            out = Path(cmd[cmd.index("--output-folder") + 1]) / "m.json"
            out.write_text('{"rounds": [{"number": 1}], "kills": [], "tickrate": 64}',
                           encoding="utf-8")
            return Mock(returncode=0, stdout="Exported 1 matches", stderr="")
        return Mock(returncode=0, stdout="No demos to export",
                    stderr="unknown demo source, please specify -source")

    monkeypatch.setattr(pipeline.subprocess, "run", fake_run)
    monkeypatch.setattr(pipeline, "save_state", lambda *a, **k: None, raising=False)
    obj = _pipeline(tmp_path)
    obj.step_analyze()
    assert any("--source" in c and "challengermode" in c for c in calls), calls
    assert obj.state["data"]["round_count"] == 1


def test_plain_failure_still_hard_fails(tmp_path, monkeypatch):
    from cs2archive.pov import pipeline

    def fake_run(cmd, **kw):
        return Mock(returncode=0, stdout="No demos to export",
                    stderr="Error analyzing demo: corrupted file")

    monkeypatch.setattr(pipeline.subprocess, "run", fake_run)
    obj = _pipeline(tmp_path)
    try:
        obj.step_analyze()
    except SystemExit:
        return
    raise AssertionError("a non-source failure must not be retried silently")
