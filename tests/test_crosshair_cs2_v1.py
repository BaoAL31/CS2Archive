"""CS2 cs2-v1 crosshair share codes (CS2 >= 2026-09-30) must decode.

Before this, every POV silently fell back to prosettings because the decoder
only understood the old ``CSGO-xxxxx`` container: two players whose prosettings
rows are identical rendered the same generic crosshair, and the demo's
authoritative code was discarded (2026-11-13, b1t vs YEKINDAR).
"""
import pytest

from cs2archive.crosshair_code import (
    crosshair_to_convars,
    decode_crosshair,
    is_cs2_share_code,
)

# Upstream documented example (akiver/csgo-sharecode src/crosshair.ts).
DOC_CODE = "CSvbPubOq37zTGqtsPTP5QTrp5CB4xFXiKRLfzJsm49ZRe"
# Real b1t code out of the G2 vs NAVI Nuke demo, authored at 960 height.
B1T_CODE = "CSqvLJtn4UrvzStpGJP9PjwVCYhsA44tkbwDWbeiLZKGhF"


def test_cs2_codes_are_recognised():
    assert is_cs2_share_code(DOC_CODE)
    assert is_cs2_share_code(B1T_CODE)
    assert not is_cs2_share_code("CSGO-abcde-fghij-klmno-pqrst-uvwxy")
    assert not is_cs2_share_code("")


def test_documented_example_decodes():
    d = decode_crosshair(DOC_CODE)
    assert d["style"] == 2
    assert d["length"] == 5
    assert d["thickness"] == 1
    assert d["gap"] == 0
    assert (d["red"], d["green"], d["blue"]) == (255, 0, 0)


def test_real_b1t_code_decodes_with_its_own_screen_height():
    d = decode_crosshair(B1T_CODE)
    assert d["style"] == 4
    assert (d["length"], d["thickness"], d["gap"]) == (2, 2, 1)
    assert (d["red"], d["green"], d["blue"]) == (0, 255, 0)
    assert d["screenHeight"] == 960


def test_checksum_mismatch_is_rejected():
    bad = B1T_CODE[:-1] + ("A" if B1T_CODE[-1] != "A" else "B")
    with pytest.raises(ValueError):
        decode_crosshair(bad)


def test_pixel_values_are_not_rescaled_by_capture_height():
    # Pixel crosshair cvars are used verbatim. Height scaling inflated the
    # crosshair (ZywOo 3/2/2 -> 4/3/3) and made renders look too big.
    d = decode_crosshair(B1T_CODE)  # authored at 960, length/thickness/gap 2/2/1
    for height in (960, 1440):
        cvars = crosshair_to_convars(d, screen_height=height)
        assert "cl_crosshair_length 2" in cvars
        assert "cl_crosshair_thickness 2" in cvars
        assert "cl_crosshair_gap 1" in cvars
