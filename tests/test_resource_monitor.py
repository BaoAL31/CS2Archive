"""The render resource recorder must be detailed enough to explain a slow render."""
from cs2archive.resource_monitor import (
    parse_nvidia_smi, real_throttles, summarize, throttle_reasons,
)

ROW = ("NVIDIA GeForce RTX 3050 Laptop GPU, 610.88, P2, 97, 41, 63, 12, 0, "
       "2605, 4096, 1491, 62, 58, 34.55, 60.00, 45, 1890, 1860, 6001, 1650, "
       "4, 16, 1, 58, 0x0000000000000004")


def test_parse_reads_every_field():
    s = parse_nvidia_smi(ROW)
    assert s["gpu_name"].startswith("NVIDIA GeForce")
    assert str(s["driver"]) == "610.88"
    assert s["util_gpu"] == 97
    assert s["util_encoder"] == 63
    assert s["mem_used_mb"] == 2605
    assert s["temp_gpu_c"] == 62
    assert s["power_draw_w"] == 34.55
    assert s["clock_sm_mhz"] == 1860
    assert s["pcie_gen"] == 4
    assert s["encoder_sessions"] == 1


def test_power_cap_is_a_real_throttle_but_idle_is_not():
    assert throttle_reasons(0x1) == ["gpu_idle"]
    assert real_throttles(0x1) == []          # idle is not a throttle
    assert real_throttles(0x4) == ["sw_power_cap"]
    assert real_throttles(0x40) == ["hw_thermal_slowdown"]
    assert real_throttles(0x2) == []          # operator clock setting
    multi = real_throttles(0x4 | 0x40)
    assert set(multi) == {"sw_power_cap", "hw_thermal_slowdown"}


def test_parse_decodes_the_throttle_mask():
    s = parse_nvidia_smi(ROW)
    assert s["throttle_active"] == 0x4
    assert s["real_throttles"] == ["sw_power_cap"]


def test_summarize_reports_per_phase_throttles_and_verdict():
    samples = []
    for i, phase in enumerate(("render", "render", "overlay")):
        samples.append({
            "at": f"t{i}", "elapsed_s": i * 5, "phase": phase,
            "gpu": {"util_gpu": 90 if phase == "render" else 35,
                    "util_encoder": 70, "mem_used_mb": 2500, "temp_gpu_c": 60,
                    "power_draw_w": 40, "clock_sm_mhz": 1800, "clock_mem_mhz": 6000,
                    "real_throttles": ["sw_power_cap"] if i == 1 else []},
            "cpu": {"percent": 55, "per_core": [50, 60]},
            "memory": {"used_mb": 12000},
            "disk": {"free_gb": 140 - i},
            "top_processes": [{"name": "ffmpeg.exe", "cpu": 30.0}] if i else [],
        })
    s = summarize(samples)
    assert s["samples"] == 3
    assert s["gpu_util_pct"]["max"] == 90
    assert s["real_throttles"] == {"sw_power_cap": 1}
    assert set(s["phases"]) == {"render", "overlay"}
    assert s["phases"]["render"]["samples"] == 2
    assert s["disk_free_gb"]["min"] == 138
    assert any("throttling" in n for n in s["verdict"])
    assert s["busiest_processes"][0]["name"] == "ffmpeg.exe"


def test_summarize_flags_a_starved_encoder():
    samples = [{"phase": "overlay",
                "gpu": {"util_gpu": 80, "util_encoder": 10, "real_throttles": []},
                "cpu": {"percent": 40}, "memory": {}, "disk": {},
                "top_processes": []}] * 3
    s = summarize(samples)
    assert any("encoder under-used" in n for n in s["verdict"])
