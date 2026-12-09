## Named encode profiles (CR-04)

`cs2archive/encode.py` is the single source for every hardware-encode rate-control combination.
Each profile carries its NVENC numbers plus a VAAPI equivalent (`qp` / `av1_quality` / `vaapi_vbr`
/ `codec`); `args()` picks by host, so on Linux/AMD every profile resolves to a hardware VAAPI
encoder and `hw_upload()` supplies the `format=nv12,hwupload` a VAAPI encoder needs at the end of
each filter graph. This page used to claim "two profiles"; the code actually used **eight**, so
they are now named and pinned by a golden test (`tests/test_encode_profiles.py`).

## AV1 delivery on the AMD/RDNA4 box

The Arch box (RX 9060 XT) advertises `av1_vaapi`, so every **delivery** profile (`FINAL`,
`FINAL_NOCAP`, `EDIT`, `EDIT_BARE`) encodes **AV1** there instead of H.264; mezzanine profiles
(`CAPTURE`, `SCALE`, `DISSOLVE`), `PREVIEW` and `BILIBILI` stay H.264. Measured on real 1440p CS2
footage (2304x1440@60, 8 s, vs the mezzanine source):

| encoder | size | PSNR | encode speed |
|---|---|---|---|
| `h264_vaapi` CQP qp 19 | 53 MB | 45.20 dB | 138 fps |
| `av1_vaapi` `-global_quality 44` | 51 MB | 45.74 dB | 121 fps |
| `av1_vaapi` `-global_quality 48` | 46 MB | 45.29 dB | 121 fps |

Two encoding facts that cost real time to find:

- **`av1_vaapi` ignores `-qp`.** `qp 1`, `qp 60` and `qp 255` all produced a *byte-identical*
  file, and the log said `No quality level set; using default (25)`. VAAPI AV1 must be driven by
  `-global_quality` (`-rc_mode CQP -global_quality N`); the 0-51 quality scale maps onto AV1's
  0-255 quantisers, so the equal-quality point for H.264 qp 19 is quality **44**.
- **VAAPI never auto-uploads frames.** A software filter chain feeding `h264_vaapi`/`av1_vaapi`
  fails with `Impossible to convert between the formats` (or `A hardware device reference is
  required`) unless the graph ends in `format=nv12,hwupload`. `encode.hw_upload()` is the only
  sanctioned way to write that tail; graph-building sites splice it, they never type it.
- `-profile:v high` / `-pix_fmt yuv420p` / `-level` are H.264 syntax and are rejected on an AV1
  stream, so delivery sites ask `encode.delivery_tags(profile)` (empty for AV1) instead of typing
  those tags.
- Container side is unaffected: `av01` in MP4 / `-movflags +faststart` / `-g 60` all work, and
  `-c copy` joins (hook prepend, outro append) work across AV1 files — verified end to end.

| Profile | preset / cq | rate | Used by |
|---|---|---|---|
| `CAPTURE` | p7 / cq15 | none | `render_pov` CSDM capture config (mezzanine) |
| `SCALE` | p5 / cq8 | maxrate 200M (bufsize 400M) | `concat_rounds` opt-in resize (`--width/--height` only) |
| `DISSOLVE` | p5 / cq8 | maxrate 200M (bufsize 400M) | `concat_rounds` obvious-defuse junction pass (same numbers as SCALE, distinct name) |
| `FINAL` | p7 / cq15 | maxrate 60M (bufsize 120M) | delivered export: `overlay_encode`, prepends, `assemble_reel` |
| `FINAL_NOCAP` | p7 / cq15 | none | intermediates that get re-encoded later |
| `EDIT` | p7 / cq14 | none, **with** `-b:v 0` | `render_edit_timeline` segments |
| `EDIT_BARE` | p7 / cq14 | none, **without** `-b:v 0` | `render_shorts` (both sites) |
| `BILIBILI` | p4 | maxrate 18M | bilibili.tv ingest spec |
| `PREVIEW` | p7 | none | dev-only preview renders |

**CR-12 note, so the change is not silent:** `assemble_reel` used to encode the delivered reel
at CQ13/CQ14 **with no rate cap**. It now uses `FINAL` (CQ15 + 60M/120M cap), matching every
other delivered artifact. That is a rate-control change to a shipped file, not just a
quantiser fix.

# Demo Video Rendering

> Reference doc extracted from `AGENTS.md`. Read this when rendering POV videos, debugging HLAE capture failures, or touching CSDM/ffmpeg commands.

Uses **CS2 Demo Manager (csdm)** CLI to render POV videos. Installed at:
```
C:\Users\jembo\AppData\Local\Programs\cs-demo-manager\csdm.cmd
```

## Recording Mode

Uses `--recording-system HLAE` — csdm drives HLAE `mirv_streams` to encode directly to video via FFmpeg (no TGA/PNG sequence on disk).

**Critical:** `--output` must be an **absolute** path. Relative paths (e.g. `renders/...`) resolve from the CS2 install directory and cause `AFXERROR: Failed writing image for screen recording` → csdm **Raw files not found**. `render_pov.py` and the pipeline always pass `Path.resolve()` output dirs.

HLAE must match the running CS2 build: `render_version_check.py` hard-fails before launch (`RENDER_HLAE_CS2_MISMATCH` / `RENDER_CS2_UNPINNED`). It reads the binary CSDM actually launches — `~/.csdm/settings.json` `video.hlae.customExecutableLocation`, falling back to `C:\Program Files (x86)\HLAE\HLAE.exe`. Pins, install steps and the `CS2_MIN_HLAE` table: `docs/bugs/hlae-steam-online-hook.md`. Disable RTSS/MSI OSD and Steam/Xbox overlays if capture fails. After CS2 updates, if HLAE breaks again, test one round with absolute output before full pipeline runs.

**Steam-online hook flake (long-running):** HLAE sometimes injects (`AfxHookSource2` in `cs2.exe`) but never starts ffmpeg — vanilla `+playdemo` / `Raw files not found`. Mitigations and what is *not* proven live in `docs/bugs/hlae-steam-online-hook.md`. Code: `scripts/hook_aware.py`. Do not toggle Steam offline from an agent.

## Resolution policy (capture the aspect at machine max, deliver 2560x1440)

Two separate sizes, and only one of them is negotiable.

**Delivery is always 2560x1440** (`capture_res.delivery_size()`). Every long-form POV
ships on that canvas whatever CS2 rendered: a 4:3 pro's 1280x960 master is **stretched**
to fill 16:9 — aspect deliberately not preserved, which is what the player's own
`Stretched` setting looks like on their monitor. The stretch is one `scale=W:H` resample
folded into the **overlay's own encode** (`overlay_pov(target_size=...)`), never a second
pass over the master. `--raw-only` has no overlay encode, so `concat_rounds` carries the
canvas instead. `_overlay_target_size` returns `None` only when the master already *is*
2560x1440 (16:9 pro captured at 1440p) or its size cannot be probed.

Measured 2026-12 on the VAAPI box (300 frames, 1280x960 source): native encode 671 ms;
resample to 2560x1440 with no encode 538 ms; encode at 2560x1440 with no filter 668 ms;
lanczos stretch folded into the 1440p encode 1439 ms. So the stretch is a resample, and
3x the pixels costs nothing on the hardware encoder — the only real cost is the software
lanczos itself. `startmovie` dumps the backbuffer 1:1, so there is no capture-side stretch
to be had: gamescope's `-S stretch` only affects what the operator sees during a render
(measured: inner 1280x960 with `-W 2560 -H 1440 -S stretch` still lands 1280x960 frames),
and capture-side blitting was rejected — it would change the HUD/crosshair pixel geometry
away from what the player actually saw.

**Capture is the POV's aspect ratio at this machine's maximum**
(`cs2archive/capture_res.py`, 2026-12): the pro's aspect drives framing and the pixel count
is the highest even size that fits the desktop and the 2560x1440 export cap
(`capture_size_for_aspect`) — 1920x1440 for 4:3 on a 1440p desktop, 1440x1080 on a 1080p
one, 2560x1440 for 16:9. The pro's recorded `resolution` from `player_accounts.json` is
only an aspect source when `aspect_ratio` is missing. At a fixed aspect the view, FOV and
model proportions are identical at every resolution. The crosshair was the open question
(post-1.41.8 CVars are pixel values), so it was A/B'd against pro-res footage of the same
round (`frozen`, Inferno): the 1440p capture draws it at thickness 3 / span 7 vs 2 / 4 at
960p, and 2 / 5 after downscaling the 1440p frame back to 960p. CS2 therefore scales the
crosshair with the backbuffer; the capture policy does not change its apparent size.

Height must stay within the desktop height: **HLAE clamps height but keeps the
requested width**, so `--width 1920 --height 1440` on a 1080p desktop yields a
1920x1080 (16:9) clip — the 4:3 framing is silently lost. Width is capped at the
desktop width by the same reasoning. `--width/--height` are therefore a **capture**
override only; delivery stays 2560x1440. Per-round render and concat use
**CQ 15-equivalent** hardware encode (match quality end-to-end).

Everything downstream reads the delivered size instead of assuming one: hook assembly
scales its clips to the POV video it is prepended to, and the outro / intro card follow
the same probe, so they land on 2560x1440 automatically.

## Scoreboard Avatar-Box Calibration

The legacy **voice-shade** indicator (dimming the scoreboard to highlight the POV
team) has been removed — the voice HUD is now the Swift indicators, baked into the
captured frames in step 2. What remains relevant: avatar rectangles live in
`cs2archive/overlay/detect_avatar_boxes.py` and must be measured in the **capture**
resolution. The delivered frame is a stretch of that (2560x1440), so a box measured in
the capture frame is correct for the detector tool; the overlay itself computes its own
geometry against the delivery canvas (`canvas_w/canvas_h`).

When a box is offset or clips a neighbouring avatar:

1. Render one round only at the POV's capture resolution, into an isolated
   calibration directory:

   ```powershell
   $env:PYTHONPATH="."
   & "C:\Users\jembo\anaconda3\envs\cs2archive\python.exe" scripts/pov/render_pov.py `
     "<demo>.dem" <steam64> --rounds 1 --width <native_width> --height <native_height> `
     --output "renders/avatar_calibration_<player>" --batches 1
   ```

2. Extract a buy-phase/match-start frame (the top HUD has all ten colored
   frames), for example:

   ```powershell
   ffmpeg -ss 5 -i "renders/avatar_calibration_<player>\round-*.mp4" `
     -frames:v 1 "renders/avatar_calibration_<player>\hud_calibration.png"
   ```

3. Measure each colored frame directly in that capture frame. Use the
   rectangle's outer bounds: `x0` inclusive, `x1` inclusive, `y0` inclusive,
   `y1` inclusive. Put the five left-team ranges in `LEFT`, then the five
   right-team ranges in `RIGHT`.

4. Make a contact sheet of the ten crops before editing the config. Every
   crop must contain exactly one full colored frame—no adjacent frame, empty
   gap, or clipped border. Then repeat the same crop test after stretching the
   source to the final output resolution, using the scale applied by the
   pipeline.

Do not use `detect_avatar_boxes.py` as the authority for final coordinates:
its broad HSV mask can mistake saturated portrait artwork for a colored HUD
border. It is a starting probe only; the rendered contact-sheet check is the
acceptance test.

## Rounds-Only POV (full HUD, no x-ray, batch rendering)

For rendering a player's POV with full HUD (radar, health, ammo) and no x-ray, in configurable batch sizes (default 3 rounds per csdm call):

```powershell
& "C:\Users\jembo\AppData\Local\Programs\cs-demo-manager\csdm.cmd" video "<demo_path>" --mode player --steamids <steam64_id> --event rounds --rounds <N> --perspective player --no-show-x-ray --output "C:\full\path\to\renders\pov-folder" --framerate 60 --width 2560 --height 1440 --recording-system HLAE --close-game-after-recording --no-show-only-death-notices --show-assists --record-audio --concatenate-sequences --ffmpeg-video-codec h264_nvenc --ffmpeg-crf 15 --ffmpeg-output-parameters "-cq 15 -preset p7 -profile:v high -pix_fmt yuv420p -level 5.1" --cfg "C:\full\path\to\assets\cs2_pov.cfg"
```

Use `python scripts/pov/render_pov.py <demo_path> <steam_id>` instead — it wraps the above command with auto round-detection, p1/p2 split handling, and batch output naming.

## POV verification (auto, tier 1)

Every batch is POV-checked after rendering (`scripts/pov/verify_pov.py`):
samples each round clip across the POV-ALIVE window only (death tick from
analysis, +2s grace), scoring viewmodel-corner edge density + inter-frame
motion, skipping flashed/smoked/scoped frames. Frozen majority (>50%) or
weapon pass-rate (<40%) = BAD → clip deleted + re-rendered once → still bad
= `VERIFY_ROUNDS_FAILED` loud fail (never ships silently). Validated
2026-09-11: kensizor broken r1 flagged (frozen 78%, weapon 16%), good/death
rounds pass. Blind spots (need nameplate OCR): director cuts to a teammate
clutch, third-person chase with visible viewmodel. Opt out with
`render_pov.py --no-verify`. The sampled frames are fetched concurrently
(`FRAME_GRAB_WORKERS = 6`) while the feature/motion pass stays in sample
order, so the verdict is unchanged: one ffmpeg seek per sample into a ~200MB
clip cost 9-12s per round and now costs ~5s (measured 9.0s -> 2.5s for the
grabs alone, VERIFY-OK verdict identical).

Render scripts pass a generated per-render `--cfg` (`render_pov.py` writes `pov_sequence.cfg` per batch; the intro writes `intro_sequence.cfg`) which configures HUD and restores keybinds via `exec autoexec`. The crosshair comes from CS2's `autoexec.cfg` in the game's `csgo/cfg/` directory — `render_pov.py` swaps `autoexec_render.cfg` (pro's crosshair, extracted from demo) and `autoexec_personal.cfg` (your crosshair) before/after rendering.

## Split demos (p1, p2)

HLTV sometimes splits match demos into parts. The render script auto-detects companion parts and renders them sequentially.

To manually concatenate split renders:
```powershell
ffmpeg -f concat -safe 0 -i <filelist.txt> -c copy "renders\combined.mp4"
```

## Concatenating rendered rounds

After rendering all rounds with `python scripts/pov/render_pov.py`, join them into one video:
```powershell
python scripts/pov/concat_rounds.py <renders_folder>
```
Output is `combined.mp4` in the same folder. Concat is incremental (one batch at a time with ffmpeg stream copy), kept at the capture resolution (no resize stage). Each batch file is deleted after successful append — remaining `batch-*.mp4` files on disk indicate which batches still need to be concat'd on resume. Rounds trimmed as obvious defuses (`round_windows.json`) are dissolved into the next round pre-scale in one uniform NVENC pass (xfade 1.2s + audio acrossfade, `DISSOLVE` profile, AAC audio); each dissolve shortens the timeline by the fade, so later `round_offsets` shift — tracked idempotently in `combined.dissolves.json`.

## Linux capture path (tmpfs + GPU streaming encoder)

`cs2archive/render/capture_tmpfs.py` runs before every CSDM render entry point
(render_pov, render_hook, render_shorts, render_intro, render_edit_timeline):

- **`csgo/movie` and `csgo/csdm/movie` are symlinks into `/dev/shm/cs2archive-capture/`.**
  Measured 2026-12-04: TGA capture to either SSD falls to 8-13 fps once the drive's
  write cache fills (a 24-round job writes ~600GB); to tmpfs it holds ~40 fps.
  JPEG capture is a dead end — flat 11 fps on RAM *and* SSD at q75 and q90, i.e.
  the engine's own JPEG encoder is the wall. `render_pov` therefore asks for a
  4GB staging budget so tmpfs is always chosen.
- **Util-cam flight clips are captured at a fixed 1920x1080 source**
  (`CS2ARCHIVE_PIP_CAPTURE_WIDTH/HEIGHT`, default 1920x1080 — the original pipeline
  default), independent of the delivered POV resolution. The overlay Lanczos-downscales
  them into the small square PiP; deriving the source from a 1280x960 POV produced
  540x304 clips and visibly soft PiPs (2026-12-07). `.pip_capture_size.json` in
  `utility_cams/` invalidates clips rendered at the old size.

- **`cs2archive/render/stream_encoder.py` drains those frames into VAAPI while
  CS2 captures** (every Linux render path; opt out with `CS2ARCHIVE_NO_STREAM_ENCODE=1`).
  TGA frames are uncompressed: 18-byte header + 2560×1440×4 = 14,745,618 bytes.
  The drainer strips the header, writes the pixels into ffmpeg's `rawvideo` input
  as **rgba** (CS2 writes RGBA bytes under a BGRA header, so declaring `rgba`
  performs the R/B swap for free — no `colorchannelmixer` pass), converts
  RGB→YUV in swscale with an explicit matrix/range
  (`scale=in_range=pc:out_range=tv:out_color_matrix=bt709`), uploads the NV12
  frames and encodes with `h264_vaapi` CQP qp 20, then unlinks each frame.
  Peak tmpfs is **0.3GB** (vs ~27GB without draining).

  **The RGB→YUV conversion must NOT move back onto the GPU.** `hwupload,
  scale_vaapi=format=nv12` is faster (19% vs 68% CPU at 1440p) but the driver's
  conversion sprays isolated dark-purple 1x2 px chroma dashes through smooth
  gradients — measured 2026-12-06 on Nuke's sky (round 3, 1:55), reproduced in
  two independent VAAPI renders of the same tick, absent from the identical
  frame captured through libx264 and from the same frame converted in swscale.
  The same conversion also has to write the delivery tags
  (`-colorspace/-color_primaries/-color_trc bt709 -color_range tv`); without
  them the mezzanine inherits the TGA's `yuvj420p` + `color_space=gbr` +
  full-range tagging and players run an RGB plane-order conversion on YUV
  planes (pink patches, washed cast).

  **Audio is remuxed after the sequence finishes**: CSDM writes
  `<n>-sequence.wav` while the sequence records, so the encoder only ever sees a
  partial file (measured 1.14s of audio on an 8.67s capture). `_finish` notices
  the WAV grew and copies the video bitstream into a fresh file with audio
  re-encoded from the completed WAV — otherwise any `-shortest` consumer crops
  the clip to the audio.
  CSDM's own batch encode still uses the explicit `colorchannelmixer` because it
  decodes TGA itself. A dropped frame, bad header, missing WAV or encode failure
  is a hard error — never a silent fallback to CSDM's batch encode.
- **CSDM is patched to stay out of the way** (same `server.js` directory): `_I`
  publishes its resolved windows to `.cs2archive-sequences.json`, `gI` waits
  for `.cs2archive-streaming-done`, `OM` skips any sequence whose streamed mp4
  already exists, and `eF` leaves raw files alone while the sentinel lives.
  **`OM`'s config object is its first parameter** (`e`); the abort context is
  `t` and carries no `outputFolderPath` — reading it there threw
  `The "path" argument must be of type string. Received undefined` at `$j`
  before the exists() check could run (first Linux util-cam batch, 2026-12-05).
  `ensure_csdm_stream_patch` repairs that landed-but-wrong patch in place.
  **The sentinel must be in `dirname(outputFolderPath)`**: the CLI/config-file
  path nests the real output one level down (`<label>/<uuid>/`), so it belongs
  in `<label>/`, not in the batch work dir — otherwise `_I` publishes nothing and
  the drainer waits forever while CSDM accumulates every frame.
  Backup `server.js.cs2archive-stream-bak`; `ensure_capture_tmpfs` re-applies all
  four patches after a CSDM update and warns if the minified anchors moved. NB the
  bundle shadows the path module as `p`, so patch code uses `require('path')`.
  `ensure_capture_tmpfs` also wipes stale capture dirs at render start.
- **`Game\tcsgo/csdm` is pre-installed in gameinfo.gi.** CSDM's plugin installer
  normally adds that SearchPath *after* launching CS2 — when the engine wins that
  race it never sees the search path, `startmovie` falls back to `csgo/movie/<ts>/`,
  and the render dies with `Folder does not exist …csdm/movie`. Pre-installing the
  exact line makes CSDM's own installer skip its edit (its `includes` check), so
  gameinfo is stable from before boot. The line persists between renders by design.
- **`server.js` ZP cleanup patch** (`~/.local/share/cs2archive/csdm-patched/app/`):
  CSDM removes both capture dirs per video job, which would unlink the tmpfs
  symlinks; the patch makes it `emptyDir` a symlinked capture dir instead of
  removing it (backup `server.js.cs2archive-zp-bak`; a CSDM app update reverts it
  and `ensure_csdm_cleanup_patch` re-applies — it warns if the anchor is gone).

### Util-cam PiPs on Linux

`cs2archive/overlay/render_util_cams.py` does its own staging (`_start_stream_capture`)
because it renders through CS2UtilArchive's `render_spot_batch`, not through the POV
entry points: `ensure_capture_tmpfs(csgo, tga_burst_bytes(chunk_seconds, w, h, 64))`
then a `StreamCapture` keyed on `<work_dir>/<label>`, wrapped around the batch call.

- **CS2UtilArchive is no longer Windows-only for this path.** `scripts/render/csdm.py`
  resolves CSDM (`CS2UTIL_CSDM` → the Windows install → `~/.local/share/cs2archive/
  csdm-patched/csdm`, which is the *patched* copy the streaming handshake needs), and
  `_run_csdm_batch` runs CSDM directly on POSIX instead of `run_csdm_hook_aware`
  (HLAE hook detection has nothing to detect when CSDM's own `"CS"` recording system
  writes the clips). `_run_csdm_direct` accepts both output layouts — CSDM now writes
  into `<label>/<uuid>/`.
- **Camera inject gate.** `_csdm_actions_file_complete` / `_is_csdm_generated_actions`
  used to require HLAE's `mirv_streams record start`, which CSDM's `"CS"` system never
  emits — so on Linux the inject login never ran and **every PiP recorded the thrower's
  POV instead of the flight cam**. `_is_capture_start` now accepts `startmovie <n>-sequence`
  too; the injected `spec_goto` ticks are plain CS2 and work under either system.
- **Two silent truncations of the delivered clip.** (1) `stream_encoder` opens
  `<n>-sequence.wav` while CSDM is still writing it, so the muxed audio was a fraction
  of the picture (measured 1.14s of audio on an 8.67s/555-frame capture); `_finish` now
  remuxes the audio from the completed WAV when it grew (`-c:v copy`). (2)
  `traj_overlay.burn_world_trajectories` passed `-shortest`, so that short audio cropped
  an 8.7s clip to **31 frames**; it now labels the graph output (`[vout]`), maps
  `[vout]` + optional audio explicitly, and drops `-shortest`. The label is also what
  `gpu_encode._hw_upload_graph` extends — an unlabelled `-filter_complex` used to get a
  `-vf` appended, which ffmpeg rejects ("Simple and complex filtering cannot be used
  together").
- **Map collision needs the VPK, and a Windows-only CLI.** `versions.CS2_GAME_DIR` was
  hardcoded to `D:\Steam\…`, so `map_collision` found no VPK and *every* clearance check
  failed open (chase cams parked inside roofs). It now resolves the host's Steam library
  (`CS2UTIL_GAME_DIR` override first) and `map_collision` fetches the `cli-linux-x64.zip`
  Source2Viewer build into `~/.cs2utilarchive/vrf-cli/linux/` instead of requiring a
  .NET runtime for the Windows .exe. Triangle cache: `~/.cs2utilarchive/map_tris/`.
- **`compute_flight_spec_goto_commands` was ignoring its own camera arguments.** It
  overwrote `cam_offset`/`cam_height` with the module constants (128 / 32), so every
  caller's tuned chase framing was dead — `render_util_cams` asks for 380 back / 96 up
  and got a 32-unit-above-the-grenade cam. The override is gone; the parameters are
  authoritative again.
- Measured 2026-12-05, 3 FalleN Dust2 throws (826×464, 64fps, 1127 frames,
  one CS2 launch): **tmpfs peak 0.043GB with the drainer vs 1.731GB without**, wall
  53–95s (the spread is the camera-inject poll and the collision mesh build), same
  3/3 clips. Without draining the footprint scales with chunk length (~1.7GB per
  3 spots ≈ 17GB for a 30-spot chunk), which is what overflowed the old path onto
  the QLC volume.

## Direct frame capture (Vulkan layer + TGA shim) — `CS2ARCHIVE_FRAMECAP=1`

`cs2archive/render/framecap.py` + `tools/framecap/` are the Linux analogue of HLAE's
`mirv_streams`: the frame CS2 rendered goes straight into ffmpeg instead of through
`startmovie`'s uncompressed TGA. **Opt-in for now** (`CS2ARCHIVE_FRAMECAP=1`;
`CS2ARCHIVE_NO_FRAMECAP=1` wins over it). Everything below is measured on the Arch box
2026-12-06; it is *not* yet signed off end to end (see "State" at the end).

- **How a frame is identified.** While a movie records, CS2 reads every rendered frame
  back with `vkCmdCopyImageToBuffer` (extent == render size) to encode the TGA —
  exactly one call per frame CSDM's own encode produces (**1465 == 1465**, round 1 of
  `liquid-vs-bc-game-nuke`), and none while the demo sits paused. That readback is the
  frame-exact "this is a recorded frame" marker; the `vkQueuePresentKHR` that follows
  carries the frame. No wall-clock guessing, no frame counting heuristics.
- **`tools/framecap/framecap_layer.c`** is an implicit Vulkan layer loaded into the
  game, hooked at `vkGetDeviceProcAddr` for `vkQueuePresentKHR`, `vkCreateSwapchainKHR`,
  `vkGetDeviceQueue` and `vkCmdCopyImageToBuffer`. On a marked present it waits for the
  queue to go idle, copies the presented image into a host-visible buffer
  (`PRESENT_SRC_KHR → TRANSFER_SRC_OPTIMAL → back`, legal because CS2 asks for
  `TRANSFER_SRC` on its swapchain — the string "Vulkan swapchain does not support
  VK_IMAGE_USAGE_TRANSFER_SRC_BIT" is the engine's own complaint when it cannot), and
  writes one fixed-size record into a FIFO.
- **Transport is a FIFO, not shared memory.** The game runs inside Steam's
  pressure-vessel container where `/dev/shm` is private; a blocking pipe also gives the
  backpressure we want (the game can never run more than a pipe buffer ahead, and no
  frame is dropped). Record = 40-byte header (magic/size/frame id/monotonic ns/`w`/`h`/
  `VkFormat`) + raw pixels. Pixel format comes from the driver: CS2 renders
  `R8G8B8A8_SRGB` here (`-pix_fmt rgba`), and `B8G8R8A8*` / `A2B10G10R10_PACK32` are
  mapped too instead of silently colour-swapping.
- **`tools/framecap/framecap_shim.c` is the piece that makes it worth doing**: it is
  `LD_PRELOAD`ed into the game and turns `open/open64/openat/openat64/fopen/fopen64/creat`
  of `…-sequence%08d.tga` into `/dev/null`, so `startmovie` still runs (it is what
  delimits sequences and writes the audio WAV) but **writes no frame bytes at all** —
  no 4.9 MB/frame, no tmpfs staging, no SSD. Anything else is passed straight through.
  `#include "framecap_conf.h"` reads its config with raw syscalls on purpose: a
  `fopen`-based reader re-entered the shim and hung every preloaded process.
- **Handshake is a config file, not environment.** CSDM's *server* process (not the CLI
  a render spawns) is what launches CS2, so a render's environment never reaches the
  game. `<csgo>/csdm/vulkan/framecap.conf` (written by the drainer, deleted on stop)
  carries `fifo/ctl/log/mode`; both libraries resolve it "next to my own .so". Absent
  config ⇒ both are completely inert, which is what every other CS2 launch sees.
  The launcher (`~/.csdm/settings.json` → `playback.cs2SteamRuntimeScriptPath`) is
  patched idempotently by `ensure_launch_preload` to export
  `ENABLE_CS2ARCHIVE_FRAMECAP=1`, `CS2ARCHIVE_FRAMECAP_CONF` and `LD_PRELOAD=<shim>`,
  and **the shim must live outside the game directory**: `LD_PRELOAD` splits on spaces
  with no escaping, so `…/Counter-Strike Global Offensive/…` can never be preloaded
  (measured: ld.so truncated it to `Offensive/game/…` and ignored it). It lives in
  `/home/bao/cs2archive-capture/framecap/`.
- **The layer needs an `enable_environment`.** With none, the loader finds the manifest
  and never inserts the layer (measured). `ENABLE_CS2ARCHIVE_FRAMECAP=1` comes from the
  launcher; `DISABLE_CS2ARCHIVE_FRAMECAP=1` kills it.
- **Deliverable is unchanged**: `FrameCapture` writes the same
  `sequence-N-tick-A-to-B.mp4` names CSDM produces (via a `.part.mp4` live encode, then
  video stream-copy + AAC 256k muxed from the *completed* WAV — the WAV is still being
  written while the last frames arrive, which is what truncated audio to 1.14 s of an
  8.67 s clip in the TGA drainer). It also publishes the same
  `.cs2archive-streaming` / `-done` sentinels so CSDM skips its own batch encode.
- **Failures are loud and terminal**: a truncated record, a broken pipe, a missing WAV,
  a self-encode that does not probe as playable, or *no frames at all* raise out of
  `stop()`. `stop()` never reports "0 frames" as success.
- **State (2026-12-06).** Verified in-process: the layer loads inside CS2 under
  gamescope (swapchain 1280x960, `fmt=43`, usage `0x17` = has `TRANSFER_SRC`), the
  readback marker matches CSDM's frame count exactly, the shim stops every TGA write
  (0 files on tmpfs) and `FrameCapture` -> ffmpeg -> muxed mp4 is covered by
  `tests/test_framecap.py`. **Not yet verified end to end**: after several CSDM server
  restarts the box's renders stopped reaching `startmovie` at all (CSDM's
  ClientFullyConnect race, `cs2PluginVersion: None`, and its startup-fix installer is
  Windows-only), so no full pipeline render has been signed off with this backend.
  That is why it is opt-in. Next step: one `render_pov --rounds 1` with
  `CS2ARCHIVE_FRAMECAP=1` on a healthy CSDM, then compare frame count/size against the
  TGA path and flip the default.
