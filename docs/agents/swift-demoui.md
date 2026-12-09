# Swift DemoUI Pro speaker indicators

CS2Archive integrates **Swift DemoUI Pro v0.1.6** (MIT, niceday_zhu) into the existing
CSDM/HLAE capture. It uses the actual upstream compiled Panorama layout/styles and
voice indexer, with a small runtime adaptation for unattended POV recording.

- Lower-left speaker icon, Steam avatar and name rows come from recorded voice packets.
- Canonical look (user decision, re-confirmed 2026-12-04) is the **native in-game
  restyle**: Swift's detection/data pipeline with the rows restyled to the plain
  CS2 HUD look (transparent bar, bold team-colored name, small avatar) — NOT
  Swift's own dark-bar demo-UI rows. Swift's format remains available via
  `prepare(..., native=False)` and is identified by the `-chrome` profile suffix.
- Only the POV team's SteamIDs appear; selection survives halftime and slot changes.
- Canonical names from the render's `--rename` map also apply to speaker labels.
- Swift's interactive controls stay hidden. The adaptation does not alter voice masks
  or native mute state; CS2Archive's existing team audio mix remains responsible for comms.
- The game resources are mounted only around a CSDM invocation, including hook retries.
  The original `gameinfo.gi` bytes are journaled and restored on success or failure.
- No Steam restart, alternative game launcher, source demo rewrite or DLL patch is needed.

## How the mount actually works (upstream-faithful, 2026-12-04)

The mount replicates **Swift's own Windows launcher** (`Cs2Manager::addOverrideSearchPath`
in upstream `launcher/src/Cs2Manager.cpp`) — the one mechanism with upstream evidence
behind it on the live engine build. Earlier archive-3 experiments (dir SearchPaths,
`Mod` mounts, merged `pak01_dir.vpk`, `movie`/`csdm` symlinks, the CSDM `server.js`
lookup redirect) are all retired; the "VPK-file SearchPaths are silently ignored"
measurement from 2026-12-03 was wrong — it was made with our own malformed VPK writer.
The shipped pieces:

- **`game/csgo/overrides/swift_demo_menu_override.vpk`** — upstream's shipped VPK,
  copied verbatim (compiled `huddemocontroller.vxml_c` layout, styles, its compiled
  runtime, fallback voice data, its `resource/platform_*.txt` localization subset).
- **`game/csgo/overrides/swift_demo_voice_session.vpk`** — a VPK **v1** (12-byte
  header, signature `0x55aa1234`) with two entries: the generated
  `panorama/scripts/hud/swift_demo_voice_data.vjs_c` (built by upstream's
  `swift-demo-voice-indexer build-session-vpk` via Proton/Wine on Linux, byte-identical
  to the Windows flow) and our adapted `swift_demo_voice.vjs_c` runtime override.
- **`gameinfo.gi`: two `Game` SearchPaths inserted directly above the stock
  `Game csgo`** (session first — it overrides files inside the menu VPK):

  ```
  	Game csgo/overrides/swift_demo_voice_session.vpk
  	Game csgo/overrides/swift_demo_menu_override.vpk
  	Game	csgo
  ```

  A VPK-*file* entry is not a writable directory, so the engine's write root stays
  stock `csgo` — no symlink hacks, no `server.js` patch. Our lines use a SPACE after
  `Game` so CSDM's Linux plugin installer `replace("Game\\tcsgo", …)` cannot mangle them.
- **vjs_c overrides need no resource compiler**: the upstream sidecar's
  `compile_panorama_vjs` format is a 48-byte Source 2 vjs [Version 4] header (empty
  RED2 block, DATA block) around raw UTF-8 JS — Panorama executes it directly
  (`_vjs_resource` in our adapter is a byte-for-byte port).
- **No `hidehud 128` in the sequence cfg while the HUD is mounted** — that bit is
  HIDEHUD_DEMO and hides the `CSGOHudDemoController` subtree the speaker rows live in.
  Chat stays hidden via the remaining CHAT_HIDE_CFG lines (`render_pov._sequence_cfg(voice_hud=True)`).
- **`demo_ui_mode 0`** in the same cfg: the engine's `DemoControllerHidden` state
  CSS-collapses the native demo UI (seek bar, settings) and Swift's interactive
  DEMO VOICE dock + its toggle (both gated on `.DemoControllerFull/Minimal`), while
  Swift's lower-left speaking rows are NOT controller-state gated — a render shows
  rows only, exactly the shipped look.

## Installation

```powershell
& "C:\Users\jembo\anaconda3\envs\cs2archive\python.exe" cs2archive/overlay/swift_demoui.py --install
```

Downloads the official Windows release into `.cache/swift-demoui/package/SwiftDemoUIPro-v0.1.6/`.
The ZIP and tagged JavaScript are SHA-256 pinned; runtime binaries are checked before use.
The package retains upstream `LICENSE.txt` and third-party notices. It is local tooling,
not committed binaries. Installing only downloads into the project; mounting occurs at render time.

Source: <https://github.com/nicedayzhu/SwiftDemoUIPro/releases/tag/v0.1.6>.
Our adapter in `cs2archive/overlay/swift_demoui.py` patches six checked runtime locations:
team filtering, canonical names, native HUD restyle, menu visibility, audio commands and native unmuting.
Unexpected source versions fail explicitly rather than guessing compatible replacements.

## Pipeline use

`pipeline.py` defaults to `--voice-indicators swift` **when voice comms are enabled**.
That is the native in-game HUD restyle (canonical). `--voice-indicators shade` is the old scoreboard-avatar effect.
The existing FACEIT eligibility threshold still applies; `--enable-voice-comms` forces it.
Swift and shade are mutually exclusive in a normal new pipeline render.

For a separate manual render:

```powershell
python cs2archive/pov/render_pov.py <demo.dem> <steam64> --voice-indicators swift --output renders/<new-folder>
# Native in-game HUD restyle (canonical)
```

The renderer defaults to `off` when called directly; the production pipeline selects Swift.
Both ordinary rounds and trimmed tick windows use the same temporary resource mount.
Existing render flags and CSDM's offline `-insecure` launch remain in use.

Prepare and inspect the resources without launching CS2:

```powershell
python cs2archive/overlay/swift_demoui.py --demo <demo.dem> --steam-id <steam64> --output renders/<new-folder>
```

The cache under `<output>/.swift-demoui/` includes the voice-data VPK, adapted runtime,
compiled runtime, combined session VPK and manifest. Cache identity includes demo path,
size/mtime, POV team, name map and adapter version. Changing the adapter requires bumping
`PROFILE` so cached resources cannot retain old logic.

## Resume and recovery

Indicators are baked into the game capture. Old MP4s cannot acquire them by resuming at
step 3 or 4. `voice_indicators.json` marks a render's style/player; mismatched or unmarked
old footage is rejected for Swift. Keep saved progress and select `shade` to finish an old
run, or use a fresh render directory for Swift. Check `.pipeline/<run_id>.json` before
any manual re-render/cleanup. The integration never deletes old clips to force migration.

If a render process is forcibly terminated, first make sure that CS2 session has exited,
then recover its resource mount:

```powershell
python cs2archive/overlay/swift_demoui.py --restore
```

The journal is `<CS2 game/csgo>/.cs2archive-swift-session.json`; resources are the two
override VPKs under `game/csgo/overrides/` (`swift_demo_menu_override.vpk`,
`swift_demo_voice_session.vpk`). A second mount refuses to run. Recovery will not
overwrite a concurrently edited `gameinfo.gi`; preserve the journal for manual recovery
if this happens. Atomic replacement avoids partially written game configuration files.
No recursive directory or demo deletion is part of cleanup.

## Validation

`tests/test_swift_demoui.py` covers VPK v1 format + CRCs, the vjs_c resource wrap,
mount cleanup after failure, concurrent edits, resume compatibility and the
actual adapted JavaScript. With the installed package and Node available,
`tests/swift_demoui_runtime.cjs` exercises the upstream runtime for team
filtering, slot changes, simultaneous speakers, expiry, hidden controls and
audio isolation.

Real-game verification (2026-12-04, round 3 of the xKacpersky Mirage demo,
machine-checked — never eyeballed; every earlier "I can see the rows" claim
in this project's history was false):

- `CS2ARCHIVE_SWIFT_PROBE=1` injects an unmissable green box into the adapted
  runtime; a render measured **39,240 green pixels per frame** — the session
  VPK loads and the adapted script executes.
- The lower-left speaking row appears during the known talk window
  (slot4 3.23–4.67s: 46k dark-bar pixels + 701 white text pixels + CT-blue
  team stripe) and is absent in quiet spans (3 dark pixels).
- Production renders (probe off) must re-verify the same way after any
  CS2/Swift update: extract frames at demo voice ticks, pixel-count the row
  region; see `tmp/arch4-verify` scripts for the pattern.
