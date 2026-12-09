"""Per-render resource recorder — a detailed forensic trail of the machine.

Rendering is GPU-bound on a shared box (other renders, RTSS, Parsec, browsers).
When a render is slow, nothing recorded *why*, so every slowdown was re-diagnosed
from scratch. This samples the machine throughout a render and writes:

* ``resource_log.jsonl`` — one JSON object per sample
* ``resource_summary.json`` — averages / peaks / throttle hits / busiest processes
* a printed summary at the end

Per sample it records, so far as the machine allows:

GPU (NVML via nvidia-smi): name, driver, utilisation (gpu / memory / encoder /
decoder / jpeg), VRAM used/total/free, temperature (gpu + memory), power draw and
limit, fan %, performance state, clocks (graphics / SM / memory / video), PCIe
link gen+width, encoder session count and FPS, and NVML's throttle bitmask
decoded into names — including which reasons are *real* throttles versus idle.

CPU/RAM/disk: total CPU %, every per-core %, RAM used/total/%, swap, per-volume
free space, and the top processes by CPU with their own memory and GPU memory.

Phase labels: the caller marks render / concat / overlay so a slow phase is
obvious rather than an average over everything.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import threading
import time
from pathlib import Path

# NVML clocks_event_reasons active bitmask -> human name.
THROTTLE_BITS: dict[int, str] = {
    0x0000000000000001: "gpu_idle",
    0x0000000000000002: "applications_clocks_setting",
    0x0000000000000004: "sw_power_cap",
    0x0000000000000008: "hw_slowdown",
    0x0000000000000010: "sync_boost",
    0x0000000000000020: "sw_thermal_slowdown",
    0x0000000000000040: "hw_thermal_slowdown",
    0x0000000000000080: "hw_power_brake_slowdown",
    0x0000000000000100: "display_clock_setting",
}

# Bits that are NOT performance problems: idle means nothing was queued,
# applications_clocks_setting / sync_boost / display_clock_setting are operator
# or display preferences. Everything else costs frames.
_BENIGN_BITS = (
    0x0000000000000001   # gpu_idle
    | 0x0000000000000002  # applications_clocks_setting
    | 0x0000000000000010  # sync_boost
    | 0x0000000000000100  # display_clock_setting
)

# Some fields (utilization.jpeg, encoder.stats.*, pcie.*) are not supported by
# every driver/GPU: asking for one unsupported field makes nvidia-smi fail the
# whole query, which silently produced empty GPU samples. Probe the full set and
# fall back to a widely-supported one.
_NVML_FIELDS_CORE = [
    "name", "driver_version", "pstate",
    "utilization.gpu", "utilization.memory", "utilization.encoder",
    "memory.used", "memory.total",
    "temperature.gpu", "power.draw", "power.limit", "fan.speed",
    "clocks.sm", "clocks.mem", "clocks_throttle_reasons.active",
]

_NVML_FIELDS = [
    "name", "driver_version", "pstate",
    "utilization.gpu", "utilization.memory", "utilization.encoder",
    "utilization.decoder", "utilization.jpeg",
    "memory.used", "memory.total", "memory.free",
    "temperature.gpu", "temperature.memory",
    "power.draw", "power.limit", "fan.speed",
    "clocks.graphics", "clocks.sm", "clocks.mem", "clocks.video",
    "pcie.link.gen.current", "pcie.link.width.current",
    "encoder.stats.sessionCount", "encoder.stats.averageFps",
    "clocks_throttle_reasons.active",
]


def _name_gpu_apps(apps: list[dict]) -> list[dict]:
    """Attach a process name to NVML pid rows (names are cheap once per scan)."""
    if not apps:
        return []
    try:
        import psutil
    except ImportError:
        return apps
    for app in apps:
        if app.get("name"):
            continue
        try:
            app["name"] = psutil.Process(app["pid"]).name()
        except Exception:
            app["name"] = "?"
    return apps


def throttle_reasons(mask: int) -> list[str]:
    """Names of the throttle reasons set in an NVML active-mask (pure)."""
    try:
        mask = int(mask)
    except (TypeError, ValueError):
        return []
    return [name for bit, name in THROTTLE_BITS.items() if mask & bit]


def real_throttles(mask: int) -> list[str]:
    """Throttle reasons that actually cost performance (pure)."""
    try:
        mask = int(mask)
    except (TypeError, ValueError):
        return []
    return throttle_reasons(mask & ~_BENIGN_BITS)


def _num(value: str):
    """Parse an nvidia-smi cell: number, None for N/A, str for text fields."""
    v = (value or "").strip()
    if not v or v.upper() in ("N/A", "[N/A]", "[Not Supported]"):
        return None
    try:
        f = float(v)
        return int(f) if f.is_integer() else f
    except ValueError:
        return v


def parse_nvidia_smi(line: str, fields: list[str] | None = None) -> dict:
    """Parse one ``--format=csv,noheader,nounits`` row into a flat dict (pure).

    Keys are the field names with their group prefixes preserved
    (``util_gpu``, ``mem_used``, ``clock_sm``, ``power_draw`` …) so the JSONL is
    self-describing, plus ``throttle_active``, ``throttle_reasons`` and
    ``real_throttles``.
    """
    fields = fields or _NVML_FIELDS
    raw = [part.strip() for part in (line or "").strip().split(",")]
    if len(raw) < len(fields):
        return {}
    alias = {
        "utilization.gpu": "util_gpu",
        "utilization.memory": "util_memory",
        "utilization.encoder": "util_encoder",
        "utilization.decoder": "util_decoder",
        "utilization.jpeg": "util_jpeg",
        "memory.used": "mem_used_mb",
        "memory.total": "mem_total_mb",
        "memory.free": "mem_free_mb",
        "temperature.gpu": "temp_gpu_c",
        "temperature.memory": "temp_mem_c",
        "power.draw": "power_draw_w",
        "power.limit": "power_limit_w",
        "fan.speed": "fan_pct",
        "clocks.graphics": "clock_graphics_mhz",
        "clocks.sm": "clock_sm_mhz",
        "clocks.mem": "clock_mem_mhz",
        "clocks.video": "clock_video_mhz",
        "pcie.link.gen.current": "pcie_gen",
        "pcie.link.width.current": "pcie_width",
        "encoder.stats.sessionCount": "encoder_sessions",
        "encoder.stats.averageFps": "encoder_fps",
        "name": "gpu_name",
        "driver_version": "driver",
        "pstate": "pstate",
    }
    out: dict = {}
    for field, value in zip(fields, raw):
        if field == "clocks_throttle_reasons.active":
            try:
                mask = int(value, 0)
            except ValueError:
                mask = 0
            out["throttle_active"] = mask
            out["throttle_reasons"] = throttle_reasons(mask)
            out["real_throttles"] = real_throttles(mask)
            continue
        out[alias.get(field, field)] = _num(value)
    return out


def summarize(samples: list[dict], *, top_n: int = 8) -> dict:
    """Aggregate samples into the numbers that answer "what slowed it down?" (pure).

    Averages/peaks per metric overall *and per phase*, every real throttle with
    a hit count, the busiest processes by average CPU, and the minimum free disk
    seen (the space wall that killed two renders this month).
    """
    if not samples:
        return {}

    def _col(path: tuple[str, str]) -> list[float]:
        out = []
        for s in samples:
            cur = s
            for key in path:
                cur = (cur or {}).get(key) if isinstance(cur, dict) else None
            if isinstance(cur, (int, float)):
                out.append(float(cur))
        return out

    def _stats(seq: list[float]) -> dict:
        return {"avg": round(sum(seq) / len(seq), 1), "max": round(max(seq), 1),
                "min": round(min(seq), 1)} if seq else {}

    metrics = {
        "gpu_util_pct": ("gpu", "util_gpu"),
        "gpu_mem_util_pct": ("gpu", "util_memory"),
        "encoder_util_pct": ("gpu", "util_encoder"),
        "decoder_util_pct": ("gpu", "util_decoder"),
        "vram_used_mb": ("gpu", "mem_used_mb"),
        "gpu_temp_c": ("gpu", "temp_gpu_c"),
        "gpu_power_w": ("gpu", "power_draw_w"),
        "clock_sm_mhz": ("gpu", "clock_sm_mhz"),
        "clock_mem_mhz": ("gpu", "clock_mem_mhz"),
        "cpu_pct": ("cpu", "percent"),
        "ram_used_mb": ("memory", "used_mb"),
        "disk_free_gb": ("disk", "free_gb"),
        "render_fps": ("render_fps",),
    }
    monitor_ms = [s.get("monitor_cost_ms") for s in samples
                  if isinstance(s.get("monitor_cost_ms"), (int, float))]
    summary: dict = {"samples": len(samples),
                     "monitor_cost_ms": _stats([float(v) for v in monitor_ms]),
                     "started_at": samples[0].get("at"),
                     "ended_at": samples[-1].get("at"),
                     "duration_s": samples[-1].get("elapsed_s")}
    for key, path in metrics.items():
        summary[key] = _stats(_col(path))

    # per-phase rollup: a slow overlay must not hide behind a fast render
    phases: dict[str, list[dict]] = {}
    for s in samples:
        phases.setdefault(str(s.get("phase") or "unspecified"), []).append(s)
    summary["phases"] = {
        name: {
            "samples": len(group),
            "gpu_util_pct": _stats([g["gpu"].get("util_gpu") for g in group
                                    if isinstance(g.get("gpu", {}).get("util_gpu"), (int, float))]),
            "encoder_util_pct": _stats([g["gpu"].get("util_encoder") for g in group
                                        if isinstance(g.get("gpu", {}).get("util_encoder"), (int, float))]),
            "cpu_pct": _stats([g["cpu"].get("percent") for g in group
                               if isinstance(g.get("cpu", {}).get("percent"), (int, float))]),
        }
        for name, group in phases.items()
    }

    throttles: dict[str, int] = {}
    for s in samples:
        for name in s.get("gpu", {}).get("real_throttles") or []:
            throttles[name] = throttles.get(name, 0) + 1
    summary["real_throttles"] = throttles

    proc_cpu: dict[str, list[float]] = {}
    for s in samples:
        for p in s.get("top_processes") or []:
            proc_cpu.setdefault(f"{p.get('name', '?')}", []).append(float(p.get("cpu") or 0.0))
    summary["busiest_processes"] = sorted(
        ({"name": name, "avg_cpu": round(sum(v) / len(v), 1), "peak_cpu": round(max(v), 1)}
         for name, v in proc_cpu.items()),
        key=lambda d: -d["avg_cpu"])[:top_n]

    # A plain-language verdict so the log answers the question it exists for.
    enc_avg = summary["encoder_util_pct"].get("avg")
    gpu_avg = summary["gpu_util_pct"].get("avg")
    cpu_avg = summary["cpu_pct"].get("avg")
    notes: list[str] = []
    if throttles:
        notes.append("hardware throttling observed: "
                     + ", ".join(f"{k} ({v} samples)" for k, v in throttles.items()))
    if enc_avg is not None and enc_avg < 40 and (gpu_avg or 0) > 30:
        notes.append(f"encoder under-used (avg {enc_avg}%) while the GPU was busy "
                     f"({gpu_avg}%): the bottleneck is not NVENC — look at the "
                     f"filter graph, VRAM or the source decode")
    if cpu_avg is not None and cpu_avg > 85:
        notes.append(f"CPU saturated (avg {cpu_avg}%): capture/encode is starved")
    summary["verdict"] = notes or ["no throttling or starvation observed"]
    return summary



# ── NVML (in-process) sampler ───────────────────────────────────────────────
# Spawning `nvidia-smi` costs ~200 ms per sample (two processes on the frame
# cadence), which is 4% of a core at a 5 s interval — the monitor competing with
# the render. NVML in-process is ~0.03 ms for the same fields, so it is used when
# available and nvidia-smi remains the fallback.
_nvml_lock = threading.Lock()
_nvml_handle = None
_nvml_state = {"tried": False}


def _nvml():
    """(pynvml module, device handle) or (None, None) when unavailable."""
    global _nvml_handle
    with _nvml_lock:
        if _nvml_handle is not None:
            return _nvml_handle
        if _nvml_state["tried"]:
            return None, None
        _nvml_state["tried"] = True
        try:
            import pynvml as nv

            nv.nvmlInit()
            handle = nv.nvmlDeviceGetHandleByIndex(0)
        except Exception:
            return None, None
        _nvml_handle = (nv, handle)
        return _nvml_handle


# ── amdgpu (Linux sysfs) sampler ────────────────────────────────────────────
# This box renders on a Radeon (RADV); NVML/nvidia-smi do not exist here and the
# GPU column was silently empty. amdgpu exposes the load-bearing numbers through
# /sys/class/drm/card*/device — keys match the NVML ones so summarize() works.
_AMD_SYSFS = Path("/sys/class/drm")


def sample_gpu_amdgpu() -> dict:
    """One GPU sample from amdgpu sysfs (NVML-compatible keys)."""
    for device in sorted(_AMD_SYSFS.glob("card*/device")):
        if not (device / "gpu_busy_percent").is_file():
            continue
        out: dict = {"driver": "amdgpu"}

        def _read(name: str) -> str:
            try:
                return (device / name).read_text().strip()
            except OSError:
                return ""

        try:
            out["util_gpu"] = _num(_read("gpu_busy_percent"))
            out["util_memory"] = _num(_read("mem_busy_percent"))
        except (TypeError, ValueError):
            continue
        try:
            out["mem_used_mb"] = round(int(_read("mem_info_vram_used")) / 1e6)
            out["mem_total_mb"] = round(int(_read("mem_info_vram_total")) / 1e6)
        except (OSError, ValueError):
            pass
        for name in ("product_name",):
            value = _read(name)
            if value:
                out["gpu_name"] = f"AMD {value}"
                break
        else:
            out["gpu_name"] = "AMD GPU (amdgpu)"
        for hwmon in device.glob("hwmon/hwmon*/temp1_input"):
            try:
                out["temp_gpu_c"] = round(int(hwmon.read_text()) / 1000.0)
            except (OSError, ValueError):
                pass
            break
        for power in ("power1_average", "power1_input"):
            try:
                out["power_draw_w"] = round(int(_read(power)) / 1e6, 2)
                break
            except (OSError, ValueError):
                continue
        return out
    return {}


def sample_gpu_nvml() -> dict:
    """One GPU sample from NVML (same keys as ``parse_nvidia_smi``)."""
    nv, h = _nvml()
    if nv is None:
        return {}
    out: dict = {}

    def _get(fn, *args, key=None):
        try:
            return fn(*args)
        except Exception:
            return None

    name = _get(nv.nvmlDeviceGetName, h)
    out["gpu_name"] = name.decode() if isinstance(name, bytes) else name
    out["driver"] = _get(nv.nvmlSystemGetDriverVersion)
    if isinstance(out["driver"], bytes):
        out["driver"] = out["driver"].decode()
    util = _get(nv.nvmlDeviceGetUtilizationRates, h)
    if util is not None:
        out["util_gpu"] = util.gpu
        out["util_memory"] = util.memory
    enc = _get(nv.nvmlDeviceGetEncoderUtilization, h)
    if enc is not None:
        out["util_encoder"] = enc[0]
    dec = _get(nv.nvmlDeviceGetDecoderUtilization, h)
    if dec is not None:
        out["util_decoder"] = dec[0]
    mem = _get(nv.nvmlDeviceGetMemoryInfo, h)
    if mem is not None:
        out["mem_used_mb"] = round(mem.used / 1e6)
        out["mem_total_mb"] = round(mem.total / 1e6)
        out["mem_free_mb"] = round(mem.free / 1e6)
    out["temp_gpu_c"] = _get(nv.nvmlDeviceGetTemperature, h, nv.NVML_TEMPERATURE_GPU)
    try:
        out["temp_mem_c"] = nv.nvmlDeviceGetTemperature(h, nv.NVML_TEMPERATURE_MEMORY)
    except Exception:
        pass
    power = _get(nv.nvmlDeviceGetPowerUsage, h)
    if power is not None:
        out["power_draw_w"] = round(power / 1000.0, 2)
    limit = _get(nv.nvmlDeviceGetEnforcedPowerLimit, h)
    if limit is not None:
        out["power_limit_w"] = round(limit / 1000.0, 1)
    out["fan_pct"] = _get(nv.nvmlDeviceGetFanSpeed, h)
    for field, clock in (("clock_graphics_mhz", "NVML_CLOCK_GRAPHICS"),
                         ("clock_sm_mhz", "NVML_CLOCK_SM"),
                         ("clock_mem_mhz", "NVML_CLOCK_MEM"),
                         ("clock_video_mhz", "NVML_CLOCK_VIDEO")):
        const = getattr(nv, clock, None)
        if const is not None:
            val = _get(nv.nvmlDeviceGetClockInfo, h, const)
            if val is not None:
                out[field] = val
    out["pcie_gen"] = _get(nv.nvmlDeviceGetCurrPcieLinkGeneration, h)
    out["pcie_width"] = _get(nv.nvmlDeviceGetCurrPcieLinkWidth, h)
    pstate = _get(nv.nvmlDeviceGetPerformanceState, h)
    if pstate is not None:
        out["pstate"] = f"P{pstate}"
    try:
        stats = nv.nvmlDeviceGetEncoderStats(h)
        out["encoder_sessions"] = stats.sessionCount
        out["encoder_fps"] = stats.averageFps
    except Exception:
        pass
    mask = _get(nv.nvmlDeviceGetCurrentClocksEventReasons, h)
    if mask is None:
        mask = _get(nv.nvmlDeviceGetCurrentClocksThrottleReasons, h)
    if mask is not None:
        out["throttle_active"] = int(mask)
        out["throttle_reasons"] = throttle_reasons(mask)
        out["real_throttles"] = real_throttles(mask)
    return out


def sample_gpu_processes_nvml() -> list[dict]:
    """Per-process GPU memory via NVML (compute + graphics clients)."""
    nv, h = _nvml()
    if nv is None:
        return []
    apps: list[dict] = []
    for fn in ("nvmlDeviceGetComputeRunningProcesses", "nvmlDeviceGetGraphicsRunningProcesses"):
        try:
            procs = getattr(nv, fn)(h)
        except Exception:
            continue
        for p in procs:
            vram = getattr(p, "usedGpuMemory", None)
            if not isinstance(vram, int) or vram <= 0:
                continue
            apps.append({"pid": p.pid, "vram_mb": round(vram / 1e6, 1)})
    return apps

class ResourceMonitor(threading.Thread):
    """Sample GPU + CPU + RAM + disk + top processes every ``interval`` seconds."""

    def __init__(self, out_path: Path, *, interval: float = 5.0,
                 disk_path: Path | None = None, verbose: bool = True,
                 process_interval: float = 60.0,
                 capture_dir: Path | None = None):
        super().__init__(daemon=True)
        self.out_path = Path(out_path)
        self.interval = max(1.0, float(interval))
        self.disk_path = Path(disk_path) if disk_path else self.out_path.parent
        self.verbose = verbose
        # Linux CSDM writes startmovie TGAs (one per rendered frame) under the
        # csgo capture dirs — movie/ and csdm/movie/. Counting them per tick
        # yields the actual render FPS, the number a slow render is asked for.
        self.capture_dir = Path(capture_dir) if capture_dir else None
        self._prev_tga_count: int | None = None
        # A full process scan is the ONLY expensive probe here: process_iter()
        # alone is ~3 ms, but asking for cpu_percent/memory_info opens a handle
        # per process (~1.3 s with ~370 processes on this box). Sampling it every
        # tick made the monitor itself the top CPU consumer, which is exactly
        # what it exists to detect — so processes are sampled on their own,
        # slower cadence.
        self.process_interval = max(float(process_interval), self.interval)
        self._last_process_scan = 0.0
        self._stop_event = threading.Event()
        self._t0 = time.time()
        self._phase = "startup"
        self.samples: list[dict] = []

    def set_phase(self, phase: str) -> None:
        """Label subsequent samples (render / concat / overlay / hook / upload)."""
        self._phase = str(phase)

    # -- samplers ---------------------------------------------------------
    def _gpu(self, *, scan_apps: bool = True) -> dict:
        nvml = sample_gpu_nvml()
        if nvml:
            if scan_apps:
                apps = sample_gpu_processes_nvml()
                nvml["compute_apps"] = _name_gpu_apps(apps)
            return nvml
        exe = shutil.which("nvidia-smi")
        if not exe:
            return sample_gpu_amdgpu()
        data: dict = {}
        for fields in (_NVML_FIELDS, _NVML_FIELDS_CORE):
            try:
                r = subprocess.run(
                    [exe, f"--query-gpu={','.join(fields)}",
                     "--format=csv,noheader,nounits"],
                    capture_output=True, text=True, timeout=10)
            except (OSError, subprocess.SubprocessError):
                continue
            lines = (r.stdout or "").splitlines()
            if r.returncode == 0 and lines:
                data = parse_nvidia_smi(lines[0], fields)
                if data:
                    break
        if not data:
            return sample_gpu_amdgpu()
        if scan_apps:
            data["compute_apps"] = _name_gpu_apps(data.get("compute_apps") or [])
        return data

    @staticmethod
    def _gpu_processes(exe: str) -> list[dict]:
        """Per-process GPU memory — who else is on the card during this render."""
        try:
            r = subprocess.run(
                [exe, "--query-compute-apps=pid,process_name,used_memory",
                 "--format=csv,noheader,nounits"],
                capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            return []
        apps = []
        for line in (r.stdout or "").splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) < 3:
                continue
            try:
                vram = _num(parts[2])
                # "[Insufficient Permissions]" rows and GPU-less D3D clients
                # report no VRAM; they are noise, not contenders for the card.
                if isinstance(vram, (int, float)) and vram > 0:
                    apps.append({"pid": int(parts[0]),
                                 "name": Path(parts[1]).name,
                                 "vram_mb": vram})
            except ValueError:
                continue
        return apps

    def _system(self, *, scan_processes: bool = True) -> tuple[dict, list[dict]]:
        try:
            import psutil
        except ImportError:
            return {}, []
        cpu: dict = {}
        procs: list[dict] = []
        try:
            cpu["percent"] = psutil.cpu_percent(interval=None)
            per_core = psutil.cpu_percent(interval=None, percpu=True)
            cpu["per_core"] = [round(float(c), 1) for c in per_core]
            freq = psutil.cpu_freq()
            if freq:
                cpu["freq_mhz"] = round(float(freq.current), 0)
            vm = psutil.virtual_memory()
            swap = psutil.swap_memory()
        except Exception:
            return cpu, procs
        if not scan_processes:
            cpu["_memory"] = {"used_mb": round(vm.used / 1e6, 0),
                              "total_mb": round(vm.total / 1e6, 0),
                              "percent": round(vm.percent, 1),
                              "swap_used_mb": round(swap.used / 1e6, 0)}
            cpu["_disk"] = self._disk_block(psutil)
            return cpu, []
        try:
            gpu_names = set()
            for p in psutil.process_iter(["pid", "name", "cpu_percent", "memory_info"]):
                pct = p.info.get("cpu_percent") or 0.0
                name = (p.info.get("name") or "?")
                if pct <= 1.0 or name == "System Idle Process":
                    continue
                info = p.info.get("memory_info")
                procs.append({
                    "pid": p.info.get("pid"),
                    "name": p.info.get("name") or "?",
                    "cpu": round(float(pct), 1),
                    "ram_mb": round(float(getattr(info, "rss", 0)) / 1e6, 1) if info else None,
                })
                gpu_names.add(p.info.get("name"))
            procs.sort(key=lambda d: -d["cpu"])
            procs = procs[:12]
        except Exception:
            procs = []

        disk = self._disk_block(psutil)

        mem = {"used_mb": round(vm.used / 1e6, 0),
               "total_mb": round(vm.total / 1e6, 0),
               "percent": round(vm.percent, 1),
               "swap_used_mb": round(swap.used / 1e6, 0)}
        cpu_block = dict(cpu)
        # stash memory + disk alongside CPU for a single flat sample
        cpu_block["_memory"] = mem
        cpu_block["_disk"] = disk
        return cpu_block, procs

    def _disk_block(self, psutil) -> dict:
        """Free space + throughput on the render volume (cheap: no handles)."""
        try:
            usage = psutil.disk_usage(str(self.disk_path))
            disk = {"path": str(self.disk_path),
                    "free_gb": round(usage.free / 1e9, 1),
                    "used_pct": round(usage.percent, 1)}
            io = psutil.disk_io_counters()
            if io:
                prev = getattr(self, "_prev_io", None)
                if prev is not None:
                    disk["read_mb_per_s"] = round(
                        max(0, io.read_bytes - prev[0]) / 1e6 / self.interval, 1)
                    disk["write_mb_per_s"] = round(
                        max(0, io.write_bytes - prev[1]) / 1e6 / self.interval, 1)
                self._prev_io = (io.read_bytes, io.write_bytes)
            return disk
        except Exception:
            return {}

    def _capture_count(self) -> int:
        """Total startmovie capture frames sitting in the capture dirs."""
        if self.capture_dir is None:
            return 0
        import os
        total = 0
        for sub in ("movie", "csdm/movie"):
            root = self.capture_dir / sub
            # os.walk resolves the root (a tmpfs symlink walks its target);
            # inner symlinks are not followed, which the capture tree does not use.
            for _dirpath, _dirnames, filenames in os.walk(root):
                total += sum(1 for f in filenames if f.endswith((".tga", ".jpg")))
        return total

    # -- thread -----------------------------------------------------------
    def run(self) -> None:
        self.out_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            import psutil

            psutil.cpu_percent(interval=None)  # prime the CPU counters
            # One warm-up scan does double duty: it primes psutil's per-process
            # counters (without it the first real scan reports since-boot
            # averages) and seeds the disk-IO baseline. Doing it twice cost 2.5s.
            self._system(scan_processes=True)
            self._last_process_scan = time.time()
        except ImportError:
            pass
        with open(self.out_path, "w", encoding="utf-8") as fh:
            while True:
                tick_t0 = time.perf_counter()
                now = time.time()
                want_processes = (now - self._last_process_scan) >= self.process_interval
                if want_processes:
                    self._last_process_scan = now
                gpu = self._gpu(scan_apps=want_processes)
                sysinfo, procs = self._system(scan_processes=want_processes)
                memory = sysinfo.pop("_memory", {})
                disk = sysinfo.pop("_disk", {})
                tga_count = self._capture_count()
                sample = {
                    "at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "elapsed_s": round(time.time() - self._t0, 1),
                    "phase": self._phase,
                    "gpu": gpu,
                    "cpu": sysinfo,
                    "memory": memory,
                    "disk": disk,
                    "top_processes": procs,
                }
                if self._prev_tga_count is not None and tga_count >= self._prev_tga_count:
                    sample["render_fps"] = round(
                        (tga_count - self._prev_tga_count) / self.interval, 1)
                    sample["capture_tgas"] = tga_count
                self._prev_tga_count = tga_count
                sample["monitor_cost_ms"] = round(
                    (time.perf_counter() - tick_t0) * 1000.0, 1)
                self.samples.append(sample)
                fh.write(json.dumps(sample) + "\n")
                fh.flush()
                # The wait must be the loop's break condition: a bare
                # wait() after an unconditional loop spun at ~3 Hz (measured
                # 152 samples in 50 s = 15% of a core, so the monitor became
                # the CPU hog it exists to detect).
                if self._stop_event.wait(self.interval):
                    break

    def stop(self) -> None:
        self._stop_event.set()
        if self.is_alive():
            self.join(timeout=20)

    def report(self) -> dict:
        summary = summarize(self.samples)
        if self.verbose and summary:
            g = summary.get("gpu_util_pct", {})
            e = summary.get("encoder_util_pct", {})
            v = summary.get("vram_used_mb", {})
            t = summary.get("gpu_temp_c", {})
            p = summary.get("gpu_power_w", {})
            c = summary.get("cpu_pct", {})
            d = summary.get("disk_free_gb", {})
            fps = summary.get("render_fps", {})
            print(f"  [resources] {summary['samples']} samples over "
                  f"{summary.get('duration_s')}s -> {self.out_path.name}")
            print(f"    GPU {g.get('avg')}% avg / {g.get('max')}% max | "
                  f"encoder {e.get('avg')}% avg / {e.get('max')}% max | "
                  f"VRAM peak {v.get('max')} MB")
            print(f"    temp {t.get('max')} C | power {p.get('max')} W | "
                  f"CPU {c.get('avg')}% avg / {c.get('max')}% max | "
                  f"disk free min {d.get('min')} GB")
            if fps:
                print(f"    render fps {fps.get('avg')} avg / {fps.get('max')} max "
                      f"(capture frames per wall second)")
            for note in summary.get("verdict") or []:
                print(f"    -> {note}")
            busy = summary.get("busiest_processes") or []
            if busy:
                print("    busiest: " + ", ".join(
                    f"{b['name']} {b['avg_cpu']}%" for b in busy[:6]))
        if not summary:
            return summary
        for name, payload in (("resource_summary.json", summary),):
            try:
                (self.out_path.parent / name).write_text(
                    json.dumps(payload, indent=2), encoding="utf-8")
            except OSError:
                pass
        return summary
