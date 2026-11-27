# Handoff — CS2Archive render pipeline (2026-11-13)

**Successor: do nothing else.** The task is quoted under *The user's ask*. Everything under
*Not requested* is off-limits until the user says otherwise.

---

## The user's ask (verbatim, newest first)

> "ok ykw just /handoff to another agent just give it the context and tell it to do nothing else, Ill proceed later. after that you just continue with the rendering"

> "can you not sleep the monitor yourself??? the pipeline is suppsed to be fucking automatic, why are you requireing me to press the power button of the monitor"

> "Ill give you admin bro"

> "then how the fuck do I get ddc back on?"

> "whatever, Ill do it later just set it to 100 for me"

> "envia is up"

> "ok I think the rendered stopped when on standby for too long?"

> "is there an easy way to cahnge the monitors brightness? using the hot key on my laptop just changes the laptops brightnesss not the monitor'"

> "can you not sleep the monitor yourself???"

The operative instruction for the successor is the **first** quote: take this context, do nothing
else. The monitor/brightness thread is **finished** (brightness is at 100, verified) and must not be
re-opened.

---

## Where we are

**Repo:** `D:\Projects\CS2Archive` (Windows, PowerShell + Git Bash). Python:
`C:\Users\jembo\anaconda3\envs\cs2archive\python.exe`.

### Done and verified
| item | status |
|---|---|
| Native 1440p capture | **verified live** — YEKINDAR (16:10) captured `2304x1440`, `VERIFY-OK weapon 88%, frozen 0%`; 16:9 POVs now capture the exact 2560×1440 export so concat skips the scale pass |
| `capture_res` policy | desktop-driven, capped at the 2560×1440 export; 1080p machines unchanged. 13 tests pass |
| Resource recorder | `cs2archive/resource_monitor.py` — NVML (0.03 ms/sample) + nvidia-smi fallback; per-sample GPU/CPU/RAM/disk/process data, throttle decode, per-phase rollups, plain verdict; **2.85% of one core** at defaults |
| CLI flags | `--resource-log` (default on) / `--no-resource-log` / `--resource-interval 5` / `--resource-process-interval 60` |
| Monitor brightness | DDC/CI tool `tools/monitor_ddc.py` (list / brightness / step / power); brightness set to **100/100, verified** |
| Hotkeys | `tools/monitor_keys.ahk` (AutoHotkey v2, running PID 40168): Ctrl+Alt+Up/Down ±10, Ctrl+Alt+0 dark, Ctrl+Alt+9 = 100 |
| `keep_awake` | away-mode power request (`ES_CONTINUOUS|ES_SYSTEM_REQUIRED|ES_AWAYMODE_REQUIRED`), wired into `render_pov.main()` and `pipeline.run()` — **fixes the Modern Standby death** |
| Content-only hook scoring | tiers are detectors/labels; kills on screen dominate. `INSTA_RULE_VERSION=14`, `HOOK_RENDER_VERSION=4` |
| Silent-fallback policy | documented in `docs/agents/silent-fallbacks.md`; render-path fallbacks now hard-fail |

### In flight
**YEKINDAR Cache (2399759, GF, 1.69)** render is parked at **pipeline step 4 (overlay)**:

```
renders/pov-nemiga-vs-furia-m3-cache_YEKINDAR/
  combined.mp4                    19.9 GB  (15 rounds captured @2304x1440, scaled)
  .overlay_work/video.mp4         19.9 GB  (working copy)
  utility_cams/                   33 flight clips across 24 spots, done
  resource_log.jsonl + resource_summary.json
```
Interrupted at 23:03:33 by Modern Standby (Windows event log: entering S0ix 23:00–23:04, suspended
until 06:49). Resume with
`--backlog backlog/2399759-nemiga-vs-furia-pgl-masters-bucharest/high/yekindar-cache-2399759-nemiga-vs-furia-pgl-masters-bucharest.json --step 4 --no-upload`.

### Blocked / unfinished
- **wicadia Cache (2399731)** — `combined.mp4` (1784.6 s) has the appended round-24 tail at **native
  1440×1080 inside a 2560×1440 stream**; the decoder hits the mid-stream change at 1729.7 s and
  overlay ffmpeg dies there every time. Repair plan: re-render round 24, scale it to 2560×1440 with
  the mezzanine profile (`encode.SCALE`), re-join behind the good 1730.343 s head. Not started.
- `--screen off` (pipeline-driven DPMS) was being added to `keep_awake.py` — `display_off`/`display_on`/
  `DisplayDarkener` exist, **not yet wired into the pipeline CLI**. The auto-test run was interrupted.
- Daemon is **stopped**. Queue: `wicadia Cache`, `b1t Nuke` (b1t fails the demand gate).

---

## Decisions and dead ends

- **Never DDC standby (VCP 0xD6)** for "screen off": it wedges this Philips Evnia's DDC interface
  until a **physical power cycle** (measured tonight; recovery confirmed). Use DPMS
  (`SC_MONITORPOWER`) — reversible from software — and only with away-mode held.
- **AAA: the render must never depend on the monitor.** Capture works with the panel dark/standby
  (verified: desktop stayed 2560×1440, CS2 kept writing frames). What killed a run was *system*
  Modern Standby, not the display.
- **No silent fallbacks on the pixel path.** Wrong aspect, wrong viewmodel, unresolved names, missing
  spec-lock, guessed tick mapping → hard fail with a `[PIPELINE_ERROR]` code. `docs/agents/silent-fallbacks.md`.
- **Hook quality is content, not category** (kills on screen, compression, headshot/reaction/hardness).
  Do not reintroduce tier-based scoring.
- `punch_up_single` is documented in AGENTS.md but **does not exist in code** (dead doc claim).
- Fixed tonight: `process_iter(attrs)` costs 1.3 s → process scans on their own cadence; NVML replaced
  nvidia-smi spawns; a busy-loop in the monitor (15% of a core); `pntputil` restart of the monitor
  device needs admin and did **not** revive DDC (only the power cycle did).

## Constraints (user stated)

- **Never render POVs on CPU** — GPU (`scale_cuda`/NVENC) only; a GPU failure retries once then exits.
- Don't start/stop Steam or toggle it unless the user says it is down.
- Retry policy: **cap 3**, log each attempt, exhaustion is terminal.
- Stop the daemon before editing `.listener/hltv.json`.
- The user prefers a **hard fail** over any silent fallback.
- House style: terse, factual, no filler; quote real numbers.

## Not requested — do NOT act on these

- Finishing `--screen off` wiring, the wicadia seam repair, resuming the daemon, adding pin rows for
  CS2 1.41.9.5/.6, populating IEM Beijing, the `punch_up_single` detector, or the deferred ideas in
  `docs/agents/silent-fallbacks.md`.

## Open questions (user only)

- Does the user want `--screen off` wired as a pipeline default, and is DPMS acceptable?
- Which cards should take the two daily upload slots next?
