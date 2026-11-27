# Reliable CS2 demo acquisition: replacing the HLTV browser-scraping path

Researched 8 November 2026. Scope: find more reliable ways to acquire up-to-date CS2 demos than the current CloakBrowser/Playwright click-and-capture path in `scrapers/hltv_acquire.py`; test the HLTV download endpoint, the Cloudflare boundary, Valve's Game Coordinator, tournament-organizer archives and third-party mirrors. No production code changed; no pipeline run; no packages installed.

## Main finding

**HLTV has no non-browser API, but the browser is only needed for one thing: minting a `cf_clearance` cookie. Everything else — page HTML, the demo redirect, and the 430 MB file itself — works over plain HTTP with `curl_cffi`.**

Three facts, each measured in this session, collapse the current design:

1. `https://www.hltv.org/download/demo/<id>` answers **HTTP 302** with a `Location` pointing at a **plain, unsigned, non-expiring** R2 object: `https://r2-demos.hltv.org/demos/<n>/<slug>-<random>.rar`. There is no query string, no signature, no expiry parameter. The same URL was still serving bytes for a 2024 Major match.
2. The match page is **fully server-rendered**. The demo control is a literal anchor in the initial HTML: `<a class="stream-box" data-demo-link-button data-demo-link="/download/demo/113514">`. No JavaScript is required to find it — the current `wait_for_selector("[data-demo-link]")` succeeds because the element is in the first response, not because the browser rendered anything.
3. `curl_cffi` with `impersonate="chrome146"` and the `cf_clearance` cookie from a single headless browser visit returned **200** on `/results` and on a match page, **302** on the download endpoint, and **206 with real `Rar!` bytes** from R2. Total elapsed for the whole chain: **14.2 s**, of which ~13 s was the one-time Cloudflare challenge.

TLS impersonation alone is **not** enough for `www.hltv.org`: every fingerprint tested (`chrome`, `chrome146`, `chrome145`, `chrome142`, `chrome136`, `chrome133a`, `chrome131`, `safari`, `firefox`) got `403` with `cf-mitigated: challenge`, as did plain `httpx` and plain `curl`. Even `/robots.txt` is gated. So the browser cannot be removed — but it can be reduced from "one browser launch per page fetch, plus a click, plus a download event" to "one browser launch per clearance, then pure HTTP".

The secondary finding is that **no alternative source covers fresh pro matches**. Valve's Game Coordinator returns a demo URL only for a match you already have a share code for, and only for your own account's matches. No tournament organizer publishes a demo archive. The third-party mirrors either cover only your own matches (csstats.gg, Leetify, CS Demo Manager) or are static snapshots (the HuggingFace dataset was last modified 2026-06-24). HLTV remains the only practical source of fresh professional demos; the win is in hardening the transport, not in replacing the source.

## 1. HLTV without a browser

### 1.1 What `https://www.hltv.org/download/demo/<id>` actually returns

Observed redirect chain for demo id `113514` (MOUZ vs BETBOOM, IEM Beijing 2026), requested with `allow_redirects=False` so each hop is visible:

```text
hop0: 302 https://www.hltv.org/download/demo/113514
   location: https://r2-demos.hltv.org/demos/132835/iem-beijing-2026-mouz-vs-betboom-bo3-G43mIcBXnQFyevDdrebyOq.rar
   content-type: text/plain; charset=UTF-8
hop1: 200 https://r2-demos.hltv.org/demos/132835/iem-beijing-2026-mouz-vs-betboom-bo3-G43mIcBXnQFyevDdrebyOq.rar
   content-type: application/x-compressed
   content-length: 430614698
   cache-control: public, max-age=28800
```

The final URL has **no query string at all** — no `X-Amz-Signature`, no `Expires`, no token. It is a stable object path of the form `/demos/<numeric-id>/<event>-<team1>-vs-<team2>-bo<N>-<22-char-random>.rar`. The random suffix is the only unguessable part, and it is handed out by the 302.

The same shape holds for older matches. A 2024 Major match (`/matches/2370727/faze-vs-natus-vincere-pgl-cs2-major-copenhagen-2024`) yielded demo id `86188` → `https://r2-demos.hltv.org/demos/103576/pgl-cs2-major-copenhagen-2024-faze-vs-natus-vincere-bo3-QEOvW4A6iftqXM-MiRXq-9.rar`, `content-range: bytes 0-255/452612355`. Two years after the event the object is still there and still unsigned.

A non-existent demo id (`999999999`) returns **404** with a 235 KB HTML error page and no `Location` header — so a missing demo is distinguishable from a blocked request without parsing the body.

Practical consequences:

- The R2 URL is **not** a signed URL and does not expire. The only expiry in the system is HLTV deleting the object, which it evidently does not do quickly.
- Because the URL is a plain object path, a download can be resumed with `Range` and validated with `ETag`. A 5 MB range request returned `206`, `content-range: bytes 0-5242879/430614698`, `etag: "cda59b6332371c763f3dfbe332b5bf09"`, at **10.7 MB/s**.
- The current code's `_extract_cdn_url()` in `scrapers/hltv.py` looks for `r2-demos.hltv.org` **in the match page HTML**. It will never find one: the R2 URL only exists in the 302 response to `/download/demo/<id>`. That helper is dead code against the live site.

### 1.2 Is there a JSON/API surface on hltv.org?

No public one was found, and the evidence is structural rather than a single citation:

- The match page HTML (580,634 bytes) contains **no** `/api/` endpoint references, no `.json` data endpoints, and no XHR that fetches demo metadata. The only `.json` hits are `/img/static/favicon/manifest.json` and an ad-manager string. The demo control is a plain `<a href>`-equivalent (`data-demo-link`), i.e. a normal navigation, not a fetch.
- Every maintained unofficial client scrapes HTML. `gigobyte/HLTV`'s endpoint list contains no demo endpoint at all — it covers matches, events, players, teams, rankings, stats, news and the scorebot, and nothing else ([`src/index.ts`](https://github.com/gigobyte/HLTV/blob/master/src/index.ts)).
- `hltv.org/robots.txt` is itself behind the Cloudflare challenge (403, `cf-mitigated: challenge`), so even the crawl policy cannot be read without clearance.

The honest statement is: **there is no documented or discoverable JSON API for HLTV demos.** The demo id is embedded in server-rendered HTML and the file URL is obtained by following a 302. That is the whole protocol.

### 1.3 What maintained unofficial clients do

| Client | Transport | Browser? | Demo support |
| --- | --- | --- | --- |
| [`gigobyte/HLTV`](https://github.com/gigobyte/HLTV) (npm, the reference implementation) | `got-scraping` — header/TLS-ish fingerprinting, no browser ([`src/config.ts`](https://github.com/gigobyte/HLTV/blob/master/src/config.ts), dependency `got-scraping@4.1.1` in [`package.json`](https://github.com/gigobyte/HLTV/blob/master/package.json)) | No | None |
| [`BogdanPetrovi/HLTV`](https://github.com/BogdanPetrovi/HLTV) (fork, `@bogdanpet/hltv`) | Playwright driving real Google Chrome | **Yes** | None |
| [`hltv-async-api`](https://pypi.org/project/hltv-async-api/) (Python, 0.8.3) | plain async HTTP + retry/backoff + proxy rotation | No | `get_demo_id` planned, not shipped |

The fork's README is the clearest primary statement of the problem: *"The original package is no longer maintained. This fork uses **Playwright** driving a real Google Chrome instead of `got-scraping` to get past Cloudflare bot protection"* ([README](https://github.com/BogdanPetrovi/HLTV)). The original's own issue tracker has the matching report — a user IP-banned after ~2 hours of scraping ([issue #43](https://github.com/gigobyte/HLTV/issues/43)).

`hltv-async-api`'s documentation shows the plain-HTTP failure mode verbatim: repeated `403` responses, an increasing delay, and proxy switching as the only remedy ([PyPI description](https://pypi.org/project/hltv-async-api/)). It does not use a browser.

So the ecosystem's answer is binary: `got-scraping`/plain HTTP (broken), or a real browser (works). **Nobody in the ecosystem has published the middle path — browser for clearance, HTTP for everything else — which is what this research measured to work.**

### 1.4 Which Cloudflare-bypass technique actually works here

Measured against `https://www.hltv.org/results` with no cookies:

| Technique | Result |
| --- | --- |
| plain `curl` (no impersonation) | `403`, `cf-mitigated: challenge` |
| `httpx` + Chrome UA | `403`, `cf-mitigated: challenge` |
| `curl_cffi` `impersonate="chrome"` (= `chrome152` in 0.17.0) | `403`, `cf-mitigated: challenge` |
| `curl_cffi` `impersonate="chrome146"` / `chrome145` / `chrome142` / `chrome136` / `chrome133a` / `chrome131` | `403`, `cf-mitigated: challenge` |
| `curl_cffi` `impersonate="safari"` / `"firefox"` | `403`, `cf-mitigated: challenge` |
| CloakBrowser persistent context, **fresh profile**, headless | `403` initially, then the challenge **solves itself in ~9–13 s** and the page loads |
| `curl_cffi` + `cf_clearance` cookie from that browser visit | **`200`** |

Two things follow. First, **TLS impersonation is not a Cloudflare bypass for this site** — it is necessary but not sufficient. Second, the browser is not doing anything clever either: a *fresh* profile with `humanize=True` and `channel="chrome"` passes the managed challenge in about ten seconds, headless. The current code's non-headless default and its reliance on a warmed `.sessions/hltv-cloak` profile are not what makes it work; the challenge solve is.

The clearance cookie's shape, read from the browser context:

```text
cf_clearance   domain=.hltv.org  expires_in=8760.00h  httpOnly=True secure=True sameSite=None
__cf_bm        domain=.hltv.org  expires_in=0.50h     httpOnly=True secure=True sameSite=None
_cfuvid        domain=.hltv.org  session cookie
```

`cf_clearance` is nominally valid for a year; `__cf_bm` for 30 minutes. In practice `cf_clearance` is bound to the client IP and the User-Agent, so it survives process restarts but not an IP change.

### 1.5 The R2 host has a *different*, fingerprint-sensitive rule

`r2-demos.hltv.org` is also fronted by Cloudflare, but its policy is looser and — importantly — **not monotonic in browser version**:

| `impersonate` | R2 result |
| --- | --- |
| `chrome146` | `206`, real `Rar!` bytes |
| `chrome150` | `206`, real `Rar!` bytes |
| `chrome151` | `403`, challenge |
| `chrome152` (the `"chrome"` default) | `403`, challenge |
| `chrome142`, `chrome136`, `safari`, `firefox` | `403`, challenge |

Reproduced twice for `chrome146` (206) and `chrome152` (403). With the clearance cookie present, `impersonate="chrome"` also gets `200` on R2 — so the cookie is the reliable path and the fingerprint is the fallback. This is a genuine finding but a brittle one: it means the R2 host's allowlist is keyed on something like a JA4 fingerprint reputation list, and pinning a version that works today is a maintenance liability. **The recommendation below therefore sends the clearance cookie to R2 as well, rather than relying on the fingerprint trick.**

## 2. Valve first-party: Steam Game Coordinator

**The GC cannot supply pro or tournament demos.** It can supply *your own* matches, given a share code you already possess.

The authoritative message definitions are in SteamDatabase's dump of the shipped protobufs, [`Protobufs/cstrike15_gcmessages.proto`](https://github.com/SteamDatabase/GameTracking-CS2/blob/master/Protobufs/cstrike15_gcmessages.proto). Reading it directly:

- There is **no `GetDemoUrl` message**. Grepping the 1,501-line file for `demo`, `Demo`, `replay`, `demo_url` returns nothing outside of `report_from_demo` (a round-stats flag).
- `WatchableMatchInfo` (line 719) carries `server_ip`, `tv_port`, `tv_watch_password`, `cl_decryptdata_key`, `server_id`, `match_id`, `reservation_id` — GOTV connection data, **not** a demo URL.
- The demo URL is smuggled into `CMsgGCCStrike15_v2_MatchmakingServerRoundStats.map` (field 3), a string field whose name has nothing to do with its content. This is confirmed by the only public implementation that documents it: `steam-cm-protocol`'s `proto/cs2_gc.proto` annotates field 3 as *"Despite its name: the demo URL in the last round of a finished match"*, and `src/gc.rs` scans `roundstatsall` in reverse for the first value starting with `http` ([PR #6](https://github.com/OthersCantBeat/steam-cm-protocol/pull/6), [`src/gc.rs`](https://github.com/OthersCantBeat/steam-cm-protocol/blob/feat/cs2-gc-match/src/gc.rs)).
- The request that produces it is `CMsgGCCStrike15_v2_MatchListRequestFullGameInfo { matchid, outcomeid, token }` — i.e. **a decoded share code**. You must already know which match you want.

The operational cost is documented in the same source: *"The GC only talks to clients that play the game, so the first request starts 'playing' CS2 and says hello until the GC welcomes us"* (`src/gc.rs` header). SteamKit's maintainers say the same thing from the other direction — *"each game has its own set of messages, so you'll need to NetHook Steam while CS:GO is running"* ([SteamKit issue #110](https://github.com/SteamRE/SteamKit/issues/110)). The same thread shows the only way to *enumerate* your own matches: `ICSGOPlayers_730/GetNextMatchSharingCode` with your account's auth code.

CS Demo Manager's own documentation states the limits plainly: it *"communicates with the Steam Game Coordinator to retrieve the recent matches for the Steam account currently logged in… CS2 will be briefly launched in the background"*, only **the last 8 matches** are available, and *"the demo's download link for a match expires 1 month after the match ends"* ([CS Demo Manager — Download](https://cs-demo-manager.com/docs/guides/downloads)).

Verdict for CS2Archive: the GC path requires a Steam login, a fake "in game" presence, a share code you do not have for pro matches, and it expires after a month. It is not a source for tournament demos. It is only relevant if the project ever wants to archive *its own* matches.

## 3. Tournament organizers

**No organizer publishes a demo archive.** Checked directly:

| Organizer | Probe | Result |
| --- | --- | --- |
| ESL / ESL Pro Tour | `https://pro.eslgaming.com/tour/category/cs2/` | `200`, 260,694 bytes; **zero** `href` containing `demo`; the only `demo*` substring in the document is the word "Democratic" |
| BLAST | `https://blast.tv/` | `200`; **zero** `href` containing `demo` |
| PGL | `https://pgl.com/cs2` | DNS failure (`Could not resolve host`); `https://pgl.gg` → `404` |
| Esports World Cup | `https://esportsworldcup.com/en/games/cs2` | `404` |
| Perfect World | `https://www.pwesports.cn/` | `200` (homepage only; no demo surface found) |

The pattern is consistent with how the ecosystem actually works: organizers hand demos to HLTV, and HLTV is the distribution point. A Reddit answer from the BLAST era says exactly this — *"just go to HLTV after match ends… and you will download all demos"* ([r/csgo](https://www.reddit.com/r/csgo/comments/mthyjy/question_how_to_get_the_demo_replays_of_blast/)) — and every "how to watch pro demos" guide found points at HLTV rather than at an organizer ([Steam Community guide](https://steamcommunity.com/sharedfiles/filedetails/?id=3208488167)).

Valve itself publishes nothing: tournament demos are produced by the organizer's server and uploaded by the organizer.

## 4. Third-party mirrors and aggregators

| Source | Programmatic access | Coverage of **fresh pro** matches | Notes |
| --- | --- | --- | --- |
| **HLTV** | HTML + 302 (this document) | Full, ~minutes after match end | The de facto origin |
| **FACEIT** | Official Data API v4 + Downloads API v2 (already used by this repo) | FACEIT-hosted matches only | CS Demo Manager reports FACEIT *"restricted demo downloads to a private API and provided us a server-side API key"*, breaking third-party in-app downloads ([CSDM](https://cs-demo-manager.com/docs/guides/downloads)); FACEIT's own article says demos are available for **30 days** ([FACEIT support](https://support.faceit.com/hc/en-us/articles/10622392832412-How-to-download-and-watch-a-CS2-demo)) |
| **csstats.gg** (formerly csgostats.gg) | No public API; `csgostats.gg` now 302s to `csstats.gg` | Your own matches only (share-code driven) | Not a pro archive |
| **Leetify** | Public API for match *data*; demo *upload* endpoint for FACEIT CDN URLs ([Leetify blog](https://leetify.com/blog/faceit-demo-upload-api/)) | Your own matches | Ingests demos, does not redistribute pro demos |
| **CS Demo Manager** | Desktop app; sources = Valve GC, share code, FACEIT, Renown, 5EPlay | **No HLTV tab at all** | Confirms HLTV is not mirrored by the main desktop tool |
| **HuggingFace `cs2povarchive/cs2-demos`** | `huggingface_hub` / HTTP | **Static snapshot** | `lastModified: 2026-06-24`, 285 files, top-level dirs like `cac2026/` — five months stale as of today ([dataset API](https://huggingface.co/datasets/cs2povarchive/cs2-demos)) |
| **`Vasy7777/cs2-demo-archive`** | HF | Derived video/state archives, not `.dem` | ~113 GB of *rendered* output ([repo](https://github.com/vast7777/cs2-demo-to-dataset)) |

The HuggingFace dataset deserves a specific note because this repo already uses it as a fallback (`hf_root` on backlog cards). Its `lastModified` of 2026-06-24 means it cannot serve "up-to-date" demos; it is an archive of what someone scraped once. It is a fine fallback for *old* matches and useless for the freshness requirement.

**Conclusion for Q4: there is no third-party mirror that substitutes for HLTV on latency.** Every alternative is either scoped to your own matches or frozen in time.

## 5. Robustness engineering

### (a) Browser only for clearance, then plain HTTP — **works, measured**

This is the change that matters. The measured chain, end to end, in one process:

```text
[1] clearance minted in 12.8s; cookies=['MatchFilter','OptanonConsent','___nrbi','___nrbic','__cf_bm','__cf_ob','__cflb','_bs','_cfuvid','cf_clearance','compass_uid','dicbo_id','lift_uid']
[2] GET /results -> 200 len=274190
    match links: 116 first=/matches/2400009/mouz-vs-betboom-iem-beijing-2026
[3] GET https://www.hltv.org/matches/2400009/mouz-vs-betboom-iem-beijing-2026 -> 200 len=580634
    demo ids: ['113514']
    data-demo-link present: True
[4] GET /download/demo/113514 -> 302
    location: https://r2-demos.hltv.org/demos/132835/iem-beijing-2026-mouz-vs-betboom-bo3-G43mIcBXnQFyevDdrebyOq.rar
    has query string: False
[5] GET r2 (Range 0-1023) -> 206 bytes=1024 magic=b'Rar!' content-range=bytes 0-1023/430614698
total elapsed 14.2s
```

Compare with the current design: `fetch_hltv_page_html()` launches a persistent Chromium context **per call** (the daemon calls it for `/results`, each event tab, each match page, and `/ranking/teams`), and `_download_with_browser()` launches another, navigates, waits for a selector, clicks, and captures a Playwright download event with a 120 s timeout. The measured alternative does one browser launch per clearance and then ~1 s per page.

### (b) Direct HTTP GET of the resolved R2 URL instead of `expect_download()` — **works, measured**

The Playwright download-event capture is the most fragile part of the current code: it depends on a click landing on the right element, on the browser's download plumbing, on `suggested_filename`, and on a 120 s timeout that a 430 MB transfer can plausibly exceed on a slow link. Replacing it with `GET /download/demo/<id>` (no redirects) → read `Location` → stream that URL is strictly simpler and gives you `Content-Length`, `ETag` and `Range` for free.

Measured: `206`, 5,242,880 bytes in 0.49 s (**10.7 MB/s**), `content-range: bytes 0-5242879/430614698`, `etag: "cda59b6332371c763f3dfbe332b5bf09"`. A 430 MB file is ~40 s at that rate; the current 120 s `expect_download` timeout leaves little headroom on a slower connection.

### (c) JSON endpoint instead of HTML selectors — **not available**

See §1.2. There is nothing to switch to. The selector surface is small and stable, though: one attribute, `data-demo-link`, on one anchor, present in the server-rendered HTML. The current code's `wait_for_selector("[data-demo-link], [data-demo-link-button]")` is already correct; it just does not need a browser to be true.

### Additional fragility found in the current design

- **Persistent-profile lock contention.** Launching `.sessions/hltv-cloak` while another Chrome held it failed with `TargetClosedError: BrowserType.launch_persistent_context: Target page, context or browser has been closed`, and the profile's `Network/Cookies` SQLite file could not even be copied (`Device or resource busy`). The current code's docstring already warns that callers must not run concurrently; that constraint disappears if the profile is only touched when re-minting clearance.
- **Headless is fine.** The current download path defaults to `headless=False`. A fresh headless profile solved the challenge in ~9–13 s in every run. Non-headless is not required.
- **`_extract_cdn_url()` is dead code** (§1.1) — it searches the match page for an R2 URL that is never there.

## Empirical results

Environment: Python 3.10.9 (Anaconda), `curl_cffi 0.17.0`, `httpx 0.28.1`, `cloakbrowser 0.5.8`, Chrome 146.0.7680.177. All requests were made from this machine on 8 November 2026, a handful per host.

### E1 — plain HTTP against `/results` (no cookies)

```bash
python - <<'EOF'
from curl_cffi import requests as creq
import httpx
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
for tag, fn in [("curl_cffi chrome", lambda: creq.get("https://www.hltv.org/results", impersonate="chrome", timeout=25)),
                ("curl_cffi chrome131", lambda: creq.get("https://www.hltv.org/results", impersonate="chrome131", timeout=25)),
                ("httpx", lambda: httpx.get("https://www.hltv.org/results", headers={"User-Agent": UA}, timeout=25))]:
    r = fn(); print(tag, r.status_code, len(r.text), r.headers.get("cf-mitigated"))
EOF
```

```text
curl_cffi impersonate=chrome /results   status: 403  server: cloudflare  cf-mitigated: challenge  len: 5904
  MARKER: just a moment / challenge-platform / enable javascript and cookies
curl_cffi impersonate=chrome131 /results status: 403  cf-mitigated: challenge  len: 5925
httpx plain /results                     status: 403  cf-mitigated: challenge  len: 5647
```

### E2 — plain `curl` against the download endpoint

```bash
curl -sS -I -L --max-time 25 -A "Mozilla/5.0 ... Chrome/131.0.0.0 Safari/537.36" \
  "https://www.hltv.org/download/demo/123456"
```

```text
HTTP/1.1 403 Forbidden
Cf-Mitigated: challenge
Server: cloudflare
Content-Length: 5644
```

```bash
curl -sS -L -o /dev/null -w "final_url=%{url_effective}\ncode=%{http_code}\nredirects=%{num_redirects}\n" \
  "https://www.hltv.org/download/demo/123456"
```

```text
final_url=https://www.hltv.org/download/demo/123456
code=403
redirects=0
```

No redirect chain is observable without clearance — the request is stopped at the edge.

### E3 — fresh CloakBrowser profile, headless, challenge timing

```python
ctx = launch_persistent_context(tmpdir, headless=True, viewport={"width":1920,"height":1080},
                                humanize=True, channel="chrome")
page.goto("https://www.hltv.org/results", wait_until="domcontentloaded", timeout=60000)
# poll page.title() every 3s
```

```text
initial status: 403 title: Just a moment...
  t+5s  title='Just a moment...'
  t+10s title='Counter-Strike Results | HLTV.org'
final html len: 453522
match links: 116
cookies: [('__cf_ob','www.hltv.org'), ('__cflb','www.hltv.org'), ('_cfuvid','.hltv.org'), ('_bs','.hltv.org'),
          ('MatchFilter','www.hltv.org'), ('cf_clearance','.hltv.org'), ('__cf_bm','.hltv.org'), ...]
```

A second run solved at ~9 s; a third at ~6 s (title briefly read `Loading https://www.hltv.org/results` before settling — poll on the title, not on a fixed sleep).

### E4 — impersonation matrix, no cookies

```text
chrome       results  -> 403 cf-mitigated=challenge      chrome       r2 -> 403
chrome146    results  -> 403 cf-mitigated=challenge      chrome146    r2 -> 206 len=256
chrome145    results  -> 403 cf-mitigated=challenge      chrome145    r2 -> 206 len=256
chrome142    results  -> 403 cf-mitigated=challenge      chrome142    r2 -> 403
chrome136    results  -> 403 cf-mitigated=challenge      chrome136    r2 -> 403
chrome133a   results  -> 403 cf-mitigated=challenge      chrome133a   r2 -> 206 len=256
chrome131    results  -> 403 cf-mitigated=challenge      chrome131    r2 -> 206 len=256
safari       results  -> 403 cf-mitigated=challenge      safari       r2 -> 403
firefox      results  -> 403 cf-mitigated=challenge      firefox      r2 -> 403
```

`curl_cffi 0.17.0` maps `impersonate="chrome"` to `chrome152` (`DEFAULT_CHROME = chrome152`). Re-tested on R2: `chrome146` → 206, `chrome150` → 206, `chrome151` → 403, `chrome152` → 403, `chrome146` → 206.

### E5 — clearance cookie + `curl_cffi` (the recommended transport)

```text
[1] clearance minted in 12.8s
[2] GET /results -> 200 len=274190 ; 116 match links
[3] GET /matches/2400009/... -> 200 len=580634 ; demo ids ['113514'] ; data-demo-link present: True
[4] GET /download/demo/113514 -> 302
    location: https://r2-demos.hltv.org/demos/132835/iem-beijing-2026-mouz-vs-betboom-bo3-G43mIcBXnQFyevDdrebyOq.rar
    has query string: False
[5] GET r2 (Range 0-1023) -> 206 bytes=1024 magic=b'Rar!' content-range=bytes 0-1023/430614698
total elapsed 14.2s
```

### E6 — the demo anchor is server-rendered

From the saved match page HTML (580,839 bytes):

```html
<a class="stream-box" data-demo-link-button="" data-demo-link="/download/demo/113514">
  <div class="flexbox left-right-padding">Demo download</div>
</a>
```

`data-demo-link` occurs exactly once; `Demo download` occurs exactly once; there is no `demoid=` and no `r2-demos.hltv.org` anywhere in the document.

### E7 — older match, and a bogus id

```text
old match page: 200 2492074
demo ids: ['86188']
download hop: 302 https://r2-demos.hltv.org/demos/103576/pgl-cs2-major-copenhagen-2024-faze-vs-natus-vincere-bo3-QEOvW4A6iftqXM-MiRXq-9.rar
r2 range: 206 256 b'Rar!' bytes 0-255/452612355
bogus demo id: 404 loc= len= 235881
```

### E8 — R2 transfer characteristics

```text
status=206 bytes=5242880 in 0.49s = 10.73 MB/s
content-range: bytes 0-5242879/430614698
etag: "cda59b6332371c763f3dfbe332b5bf09"
cache-control: public, max-age=28800
server: cloudflare
```

### E9 — cookie lifetimes

```text
cf_clearance   domain=.hltv.org  expires_in=8760.00h  httpOnly=True secure=True sameSite=None
__cf_bm        domain=.hltv.org  expires_in=0.50h     httpOnly=True secure=True sameSite=None
_cfuvid        domain=.hltv.org  session cookie
```

### E10 — organizer and mirror probes

```text
https://pro.eslgaming.com/tour/category/cs2/  status=200 size=260694   (0 hrefs containing "demo")
https://blast.tv/                             status=200               (0 hrefs containing "demo")
https://pgl.com/cs2                           curl: (6) Could not resolve host: pgl.com
https://pgl.gg                                status=404
https://esportsworldcup.com/en/games/cs2      status=404
https://www.pwesports.cn/                     status=200
https://csgostats.gg/                         status=200 final=https://csstats.gg/
```

### E11 — HuggingFace dataset freshness

```text
id: cs2povarchive/cs2-demos
lastModified: 2026-06-24T12:06:19.000Z
num files: 285
  cac2026/2394199-legacy-vs-nrg/legacy-vs-nrg-nuke.dem
  ...
```

## Recommendation

### Ranked options

| # | Option | Reliability | Effort | Risk | Verdict |
| --- | --- | --- | --- | --- | --- |
| 1 | **Browser mints `cf_clearance` once → `curl_cffi` for all page fetches, the 302, and the R2 GET** | High — measured 200/302/206 end-to-end; one browser launch per clearance instead of per request | Medium — one new session module, `hltv_acquire.py` rewritten around it, `fetch_hltv_page_html` kept as a shim | Low — same origin, same rate limits, fewer browser launches than today | **Adopt.** |
| 2 | Keep the browser for pages, replace `expect_download()` with a direct R2 GET | Medium-high — removes the most fragile step but keeps a browser launch per page | Low — surgical change to `_download_with_browser` | Low | **Adopt as step 1 if you want a minimal diff**, then move to option 1. |
| 3 | Status quo, hardened (headless, longer timeouts, better retry classification) | Medium — works today, but every page fetch pays a browser launch and a challenge | Low | Medium — profile lock contention, 120 s download timeout on 430 MB files | Fallback only. |
| 4 | Steam GC / share codes | High for *your own* matches; **zero** for pro matches | High — Steam login, fake presence, share-code plumbing | Medium — ToS, account risk | **Reject** for this use case. |
| 5 | Tournament-organizer archives | N/A — none exist | — | — | **Reject.** |
| 6 | Third-party mirrors (csstats.gg, Leetify, CSDM, HF) | Low for freshness — own-matches-only or frozen snapshots | Low | Low | Keep HF as the existing *backlog* fallback only. |
| 7 | FlareSolverr / cloudscraper / proxy rotation | Low — adds a service or a proxy pool; `hltv-async-api` documents this failing | Medium-high | High — IP bans, moving parts | **Reject.** |

### Proposed change to `scrapers/hltv_acquire.py`

Describe only — not implemented.

**New module-level session object** (e.g. `_HltvSession`), holding: a `curl_cffi.Session(impersonate=<pinned>)`, the browser UA string, the cookie dict, and a `minted_at` timestamp.

1. **`ensure_clearance(force=False)`**
   - If a cached clearance exists (in memory, or persisted to `.sessions/hltv-clearance.json` with `minted_at`, `ua`, `cookies`) and is younger than a configurable TTL (start at 6 h), reuse it.
   - Otherwise launch `launch_persistent_context(DEFAULT_PROFILE_DIR, headless=True, humanize=True, channel="chrome")`, `goto("https://www.hltv.org/results", wait_until="domcontentloaded")`, then **poll `page.title()` every 2 s up to ~40 s** until it is neither `Just a moment...` nor `Loading ...`. Read `navigator.userAgent` and `ctx.cookies()`, close the context immediately, persist, and return.
   - This is the *only* place a browser is launched.

2. **`get(url, **kw)`** — `curl_cffi` GET with the cached cookies and UA. If the response is `403` **and** `cf-mitigated == "challenge"`, call `ensure_clearance(force=True)` once and retry. Any other 403 is a real error and should not be retried blindly.

3. **`fetch_hltv_page_html(url, wait_selector=None, headless=None, profile_dir=None, timeout_ms=None)`** — keep the exact signature so `cs2archive/listener/daemon.py` needs no changes; the selector/headless/profile arguments become accepted-but-ignored. Return `session.get(url).text`.

4. **`resolve_demo_url(match_url)`** — `GET` the match page, then `re.search(r'data-demo-link="(/download/demo/\d+)"', html)`, falling back to `re.search(r'/download/demo/(\d+)', html)`. Return the absolute URL. This replaces `_extract_demo_id` + `_extract_cdn_url` in `scrapers/hltv.py`; delete `_extract_cdn_url` (it can never match).

5. **`download_demo(demo_id_or_url, dest_path)`**
   - `GET https://www.hltv.org/download/demo/<id>` with `allow_redirects=False`; require `302` and a `Location` on `r2-demos.hltv.org`. A `404` means "no demo for this match" — raise a distinct, non-retryable error.
   - Stream the `Location` with `Range: bytes=<existing>-` when a partial file exists, so an interrupted 430 MB transfer resumes instead of restarting.
   - Verify the first four bytes are `Rar!` or `PK`, and compare the final size against `Content-Length` / `Content-Range` total. Keep the existing `MIN_ARCHIVE_BYTES` guard.

6. **Delete** `_download_with_browser`'s click/`expect_download` path entirely, and drop `headless=False` as the default.

7. **Pin the impersonation version** in one constant with an ordered fallback list (e.g. `["chrome146", "chrome150", "chrome"]`), and add a startup self-test that fetches `/results` and asserts `200`; on failure, re-mint clearance and try the next fingerprint. The R2 host's non-monotonic fingerprint policy (§1.5) makes a hard-coded single version a future breakage.

8. **Keep the rate limiter.** `settings.hltv_request_delay_min/max` (2–5 s) should still gate every request. The measured path is fast enough that the limiter, not the browser, becomes the dominant cost — which is the correct trade.

Expected effect: the daemon's per-page cost drops from "launch Chromium + solve challenge + wait for selector" to "one HTTP GET", and the download becomes a resumable, verifiable HTTP transfer instead of a browser download event.

## What I could not verify

- **How long a `cf_clearance` actually survives.** The cookie's nominal expiry is 8760 h, but Cloudflare can invalidate it on IP change, UA change, or policy change. I did not run a multi-hour or multi-IP test, so the 6 h TTL in the proposal is a guess, not a measurement.
- **Whether the R2 fingerprint allowlist is stable.** `chrome146`/`chrome150` passed and `chrome151`/`chrome152` failed, reproducibly, twice. I have no explanation from a primary source for *why*, and no evidence about how long that split will last. This is why the recommendation sends the clearance cookie to R2 rather than depending on the fingerprint.
- **Whether a full 430 MB download completes cleanly over `curl_cffi`.** I transferred 5 MB and 1 KB ranges, not a whole file. Resume behaviour, mid-transfer Cloudflare re-challenge, and long-connection stability are untested.
- **Whether HLTV ever deletes R2 objects.** A 2024 Major demo was still live in November 2026, which suggests long retention, but that is two data points, not a policy.
- **Whether HLTV's terms permit this.** `robots.txt` is itself behind the challenge, so I could not read the crawl policy. The unofficial clients' READMEs warn that abuse leads to IP bans ([BogdanPetrovi/HLTV](https://github.com/BogdanPetrovi/HLTV), [gigobyte/HLTV#43](https://github.com/gigobyte/HLTV/issues/43)). Rate limiting is a courtesy, not a licence.
- **Whether the GC demo URL works for tournament matches at all.** The proto has no demo field for tournament games and `MatchListRequestTournamentGames` returns pick'em data, but I did not run a GC session, so I cannot state from measurement that a pro match's share code yields nothing.
- **PGL and Perfect World.** `pgl.com` did not resolve from this machine and `pgl.gg` returned 404; I could not establish whether PGL publishes demos anywhere. Perfect World's homepage loaded but I did not search its site for a demo surface.
- **Leetify's API surface.** `https://api-public-docs.cs-prod.leetify.com/` returned 200 but rendered client-side, so I could not enumerate its endpoints; the FACEIT demo-upload claim rests on Leetify's own blog post, not on the API reference.
- **Whether `scl.gg/demos` or similar viewers expose a usable endpoint.** They were surfaced by search as HLTV consumers; I did not probe them.
