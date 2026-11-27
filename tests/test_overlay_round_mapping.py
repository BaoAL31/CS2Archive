"""A round whose tick span and video duration disagree must stop the overlay.

2026-11-13 (YEKINDAR Cache): concat shortened rounds 1 and 5 by 1.2s for the
"obvious defuse" junction dissolve but left their tick spans untouched, so the
input overlay mapped 58.55s of ticks over 57.33s of video — every key press in
those rounds ran up to 1.2s early. Silent, and only noticeable by watching.
"""
from cs2archive.overlay.overlay_pov import round_mapping_errors


def _spans(**kw):
    return {int(k[1:]): v for k, v in kw.items()}


def test_exact_rounds_pass():
    ticks = _spans(r1=(1728, 5475), r2=(9280, 13311))
    durs = {1: 58.55, 2: 62.98}
    assert round_mapping_errors(ticks, durs) == []


def test_dissolve_shortened_duration_without_span_trim_is_an_error():
    # exactly the YEKINDAR failure: 58.55s of ticks, 57.33s of video
    ticks = _spans(r1=(1728, 5475))
    durs = {1: 57.33}
    errs = round_mapping_errors(ticks, durs)
    assert len(errs) == 1
    assert "round 1" in errs[0]
    assert "-1.21" in errs[0] or "-1.22" in errs[0]


def test_span_trimmed_together_with_the_duration_passes():
    # the fix: both shortened by the 1.2s fade (77 ticks at 64/s)
    ticks = _spans(r1=(1728, 5475 - 77))
    durs = {1: 57.33}
    assert round_mapping_errors(ticks, durs) == []


def test_tolerance_absorbs_rounding_noise():
    ticks = _spans(r3=(14783, 17054))
    assert round_mapping_errors(ticks, {3: 35.45}) == []   # -0.03s, fine


def test_missing_duration_is_skipped_not_flagged():
    ticks = _spans(r4=(18526, 20881))
    assert round_mapping_errors(ticks, {}) == []


def test_repair_trims_the_span_tail_for_dissolved_rounds():
    """The repair path: no re-concat, just reconcile the sidecar."""
    from cs2archive.pov.concat_rounds import repair_round_spans

    ticks = _spans(r1=(1728, 5475), r2=(9280, 13311), r5=(23098, 30106))
    durs = {1: 57.33, 2: 62.97, 5: 108.27}
    fixed_ticks, fixed = repair_round_spans(ticks, durs, shortened_rounds=[1, 5])

    assert sorted(fixed) == [1, 5]
    # round 2 was already exact and must not move
    assert fixed_ticks[2] == ticks[2]
    # the repaired spans now agree with their durations
    from cs2archive.overlay.overlay_pov import round_mapping_errors
    assert round_mapping_errors(fixed_ticks, durs) == []
