"""
Prosettings.net CS2 video settings (resolution / aspect / scaling).

No public API — scrapes https://prosettings.net/lists/cs2/ into a local cache.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path

import requests
from bs4 import BeautifulSoup

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CACHE_PATH = PROJECT_ROOT / ".data" / "pro_video_settings.json"
LIST_URL = "https://prosettings.net/lists/cs2/"

DEFAULT_SETTINGS = {
    "resolution": "1920x1080",
    "width": 1920,
    "height": 1080,
    "aspect_ratio": "16:9",
    "scaling_mode": "Native",
    "viewmodel_fov": None,
    "viewmodel_offset_x": None,
    "viewmodel_offset_y": None,
    "viewmodel_offset_z": None,
    "viewmodel_presetpos": None,
    "hud_scaling": None,
}

_RES_RE = re.compile(r"^(\d+)\s*[x×]\s*(\d+)$", re.I)
_NUM_RE = re.compile(r"^-?\d+(?:\.\d+)?$")
_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
_PLAYER_URL = "https://prosettings.net/players/{slug}/"
_SEARCH_URL = "https://prosettings.net/wp-json/wp/v2/search"


def _slug_for(nick: str) -> str:
    return nick.lower().replace(" ", "-")


def _search_slug(nick: str, sess: requests.Session) -> str | None:
    """Resolve a nickname to its prosettings slug via the site's own search.

    Nicknames and slugs drift (cobrazera is indexed as /players/cobra/), so a
    direct-slug 404 is not proof the player is missing. Only a hit whose title
    matches the nickname is accepted, so a fuzzy search can't swap in another
    player's settings.
    """
    try:
        resp = sess.get(_SEARCH_URL, params={"search": nick}, headers=_UA, timeout=60)
        if resp.status_code != 200:
            return None
        for hit in resp.json():
            if str(hit.get("title") or "").strip().lower() != nick.lower():
                continue
            m = re.search(r"/players/([^/]+)/?$", str(hit.get("url") or ""))
            if m:
                return m.group(1)
    except Exception:
        return None
    return None


def _player_page(nick: str, sess: requests.Session):
    """GET a player's page, retrying once via search when the slug 404s."""
    resp = sess.get(_PLAYER_URL.format(slug=_slug_for(nick)), headers=_UA, timeout=60)
    if resp.status_code == 200:
        return resp
    slug = _search_slug(nick, sess)
    if slug and slug != _slug_for(nick):
        resp = sess.get(_PLAYER_URL.format(slug=slug), headers=_UA, timeout=60)
    return resp


def _parse_resolution(text: str) -> tuple[int, int] | None:
    m = _RES_RE.match((text or "").strip())
    if not m:
        return None
    return int(m.group(1)), int(m.group(2))


def _normalize_scaling(text: str) -> str:
    t = (text or "").strip().lower()
    if "black" in t:
        return "Black Bars"
    if "stretch" in t:
        return "Stretched"
    if "native" in t:
        return "Native"
    return text.strip() or "Native"


def _parse_num(text: str) -> float | int | None:
    t = (text or "").strip().replace(",", "")
    if not _NUM_RE.match(t):
        return None
    return float(t) if "." in t else int(t)


def _label_value_map(soup: BeautifulSoup) -> dict[str, str]:
    """Flatten common prosettings label/value pairs (table rows or dl)."""
    out: dict[str, str] = {}
    for tr in soup.find_all("tr"):
        cells = [c.get_text(strip=True) for c in tr.find_all(["th", "td"])]
        if len(cells) >= 2 and cells[0] and cells[1]:
            out[cells[0].lower()] = cells[1]
    for dl in soup.find_all("dl"):
        dts = dl.find_all("dt")
        dds = dl.find_all("dd")
        for dt, dd in zip(dts, dds):
            k, v = dt.get_text(strip=True), dd.get_text(strip=True)
            if k and v:
                out[k.lower()] = v
    return out


def scrape_player_viewmodel(
    nickname: str,
    session: requests.Session | None = None,
) -> dict:
    """Fetch viewmodel fields from a player's prosettings page.

    Returns keys: viewmodel_fov, viewmodel_offset_x/y/z, viewmodel_presetpos
    (missing keys omitted). Empty dict on failure.
    """
    nick = (nickname or "").strip()
    if not nick:
        return {}
    sess = session or requests.Session()
    try:
        resp = _player_page(nick, sess)
        if resp.status_code != 200:
            return {}
        soup = BeautifulSoup(resp.text, "lxml")
    except Exception:
        return {}

    # Prefer the Viewmodel section's following table; fall back to page-wide map.
    section_map: dict[str, str] = {}
    for h in soup.find_all(["h2", "h3", "h4"]):
        if h.get_text(strip=True).lower() == "viewmodel":
            sib = h.find_next(["table", "dl"])
            if sib is not None:
                section_map = _label_value_map(BeautifulSoup(str(sib), "lxml"))
            break
    labels = section_map or _label_value_map(soup)

    key_map = {
        "fov": "viewmodel_fov",
        "offset x": "viewmodel_offset_x",
        "offset y": "viewmodel_offset_y",
        "offset z": "viewmodel_offset_z",
        "presetpos": "viewmodel_presetpos",
        "preset pos": "viewmodel_presetpos",
    }
    out: dict = {}
    for lab, field in key_map.items():
        raw = labels.get(lab)
        if raw is None:
            continue
        num = _parse_num(raw)
        if num is None:
            continue
        out[field] = num
    return out


def scrape_player_crosshair(
    nickname: str,
    session: requests.Session | None = None,
) -> dict:
    """Fetch crosshair fields from a player's prosettings page.

    Reads the Crosshair section's ``data-field="cl_*"`` rows, so the keys
    are already CS2 convar names (values are raw display strings).
    Empty dict on failure.
    """
    nick = (nickname or "").strip()
    if not nick:
        return {}
    sess = session or requests.Session()
    try:
        resp = _player_page(nick, sess)
        if resp.status_code != 200:
            return {}
        soup = BeautifulSoup(resp.text, "lxml")
    except Exception:
        return {}
    section = None
    for h in soup.find_all(["h2", "h3", "h4"]):
        if h.get_text(strip=True).lower() == "crosshair":
            section = h.find_parent("section") or h.find_next(["table", "dl"])
            break
    root = section if section is not None else soup
    out: dict = {}
    for tag in root.find_all(["tr", "dt"]):
        field = tag.get("data-field", "") if tag.name == "tr" else ""
        if tag.name == "tr":
            cells = [c.get_text(strip=True) for c in tag.find_all(["th", "td"])]
            if field and len(cells) >= 2 and cells[1]:
                out[field] = cells[1]
        else:
            dd = tag.find_next_sibling("dd")
            if dd and dd.get_text(strip=True):
                out[tag.get_text(strip=True).lower()] = dd.get_text(strip=True)
    return out


_CROSSHAIR_STYLE_CVARS = {
    "default": 0,
    "default static": 1,
    "classic": 2,
    "classic dynamic": 3,
    "classic static": 4,
    "static cross": 4,
    "legacy": 5,
    "hybrid": 5,
    # Prosettings' display label for the legacy dynamic style (flameZ,
    # Oct 2026; independently confirmed by a style-5 share-code command
    # for the same player). Without this the style line is silently
    # dropped and renders fall back to whatever style was already set.
    "dynamic cross (legacy/shot feedback)": 5,
    # "Dot Only" has no dedicated style value (CS2 styles 0-5 all draw
    # lines; a lone dot is Classic Static + center dot + ~zero length).
    # Map it to 4 and let the converter zero the length below, so the
    # rendered crosshair is the dot the player actually uses.
    "dot only": 4,
}
# Styles rendered as a lone center dot: line length is forced to 0 even
# when the scraped settings carry a nonzero length (a dot-only crosshair
# with visible lines contradicts itself; the dot is the spec).
_DOT_ONLY_STYLES = frozenset({"dot only"})

_PRESET_COLOR_CVARS = {
    "red": 0, "green": 1, "yellow": 2, "blue": 3, "cyan": 4, "teal": 4,
    "ltblue": 4, "lightblue": 4,
}


def _yes_no(value: str | None) -> int | None:
    t = (value or "").strip().lower()
    if t in ("yes", "true", "1", "on"):
        return 1
    if t in ("no", "false", "0", "off"):
        return 0
    return None


def _outline_mode(value: str | None) -> int | None:
    """``cl_crosshair_drawoutline`` from a prosettings value.

    "Half" is the game's partial outline (share-code outline mode 2) and must
    not be collapsed to None or to the full-outline default.
    """
    t = (value or "").strip().lower()
    if t in ("half", "2"):
        return 2
    return _yes_no(t)


def crosshair_convars(settings: dict, *, screen_height: int = 1440) -> list[str]:
    """CS2 1.41.8+ convars for crosshair fields in prosettings *settings*.

    Pre–Rush Hour Length/Thickness/Gap (incl. negative gap) are converted to
    pixel ``cl_crosshair_length`` / ``_thickness`` / ``_gap`` for the capture
    resolution. Same shape as ``crosshair_code.crosshair_to_convars``.
    """
    if not settings:
        return []
    settings = dict(settings)
    if ((settings.get("cl_crosshairstyle") or "").strip().lower()
            in _DOT_ONLY_STYLES):
        # A lone dot has no visible lines: force length 0 even when the
        # scraped page carries a nonzero length (the style is the spec).
        settings["cl_crosshairsize"] = "0"
        settings["cl_crosshair_length"] = "0"
    # Prefer the share-code path when we have enough fields to build a dict;
    # otherwise emit renamed/converted lines piecemeal.
    try:
        from cs2archive.crosshair_code import (
            PRESET_RGB,
            STYLE_OLD_TO_NEW,
            looks_like_old_scale,
            old_scale_to_pixels,
        )
    except ImportError:
        import sys
        from cs2archive.crosshair_code import (
            PRESET_RGB,
            STYLE_OLD_TO_NEW,
            looks_like_old_scale,
            old_scale_to_pixels,
        )

    lines: list[str] = []
    style = _CROSSHAIR_STYLE_CVARS.get((settings.get("cl_crosshairstyle") or "").strip().lower())
    if style is not None:
        lines.append(f"cl_crosshairstyle {STYLE_OLD_TO_NEW.get(style, style)}")

    length_s = settings.get("cl_crosshairsize")
    thick_s = settings.get("cl_crosshairthickness")
    gap_s = settings.get("cl_crosshairgap")
    # Also accept already-migrated field names from newer prosettings pages.
    if length_s in (None, ""):
        length_s = settings.get("cl_crosshair_length")
    if thick_s in (None, ""):
        thick_s = settings.get("cl_crosshair_thickness")
    if gap_s in (None, ""):
        gap_s = settings.get("cl_crosshair_gap")
    if length_s not in (None, "") and thick_s not in (None, "") and gap_s not in (None, ""):
        length_f, thick_f, gap_f = float(length_s), float(thick_s), float(gap_s)
        if looks_like_old_scale(length_f, thick_f, gap_f):
            length_i, thick_i, gap_i = old_scale_to_pixels(
                length_f, thick_f, gap_f, screen_height=screen_height,
            )
        else:
            # Post-Rush Hour values are plain pixels: use the numbers the pro
            # actually has in game. Do NOT rescale by screen height — that
            # inflates the crosshair (e.g. ZywOo 3/2/2 became 4/3/3) and made
            # renders look bigger than the player's own POV.
            length_i = max(0, min(255, int(round(length_f))))
            thick_i = max(0, min(31, int(round(thick_f))))
            gap_i = max(0, min(128, int(round(gap_f))))
        lines += [
            f"cl_crosshair_length {length_i}",
            f"cl_crosshair_thickness {thick_i}",
            f"cl_crosshair_gap {gap_i}",
        ]
    else:
        for old_key, new_key, lo, hi in (
            ("cl_crosshairsize", "cl_crosshair_length", 0, 255),
            ("cl_crosshairthickness", "cl_crosshair_thickness", 0, 31),
            ("cl_crosshairgap", "cl_crosshair_gap", 0, 128),
        ):
            val = settings.get(old_key)
            if val in (None, ""):
                val = settings.get(new_key)
            if val in (None, ""):
                continue
            # Single-field: rename only (can't convert gap without thickness).
            lines.append(f"{new_key} {max(lo, min(hi, int(round(float(val)))))}")

    for key, cvar in (
        ("cl_crosshairdot", "cl_crosshairdot"),
        ("cl_crosshair_recoil", "cl_crosshair_recoil"),
        ("cl_crosshair_t", "cl_crosshair_t"),
    ):
        bit = _yes_no(settings.get(key))
        if bit is not None:
            lines.append(f"{cvar} {bit}")

    # Outline is not a yes/no: prosettings reports "Half" (the game's 2-bit
    # outline mode) as well as Yes/No. Dropping "Half" left the game default
    # (full opaque outline) in place, which is invisible at 960p but clearly
    # wrong at 1440p.
    outline = _outline_mode(settings.get("cl_crosshair_drawoutline"))
    if outline is not None:
        lines.append(f"cl_crosshair_drawoutline {outline}")
    for key in ("cl_crosshairoutline_r", "cl_crosshairoutline_g",
                "cl_crosshairoutline_b", "cl_crosshairoutline_a"):
        val = settings.get(key)
        if val not in (None, ""):
            lines.append(f"{key} {val}")

    for key in (
        "cl_crosshair_dynamic_splitdist",
        "cl_crosshair_dynamic_splitalpha_innermod",
        "cl_crosshair_dynamic_splitalpha_outermod",
        "cl_crosshair_dynamic_maxdist_splitratio",
        "cl_crosshair_sniper_width",
    ):
        val = settings.get(key)
        if val is not None and val != "":
            lines.append(f"{key} {val}")

    color = (settings.get("cl_crosshaircolor") or "").strip().lower()
    if color in _PRESET_COLOR_CVARS:
        r, g, b = PRESET_RGB[_PRESET_COLOR_CVARS[color]]
        lines += [
            f"cl_crosshaircolor_r {r}",
            f"cl_crosshaircolor_g {g}",
            f"cl_crosshaircolor_b {b}",
        ]
    else:
        # "Custom" or no color name at all: raw RGB components are the
        # color (some pages carry r/g/b without a name field — dropping
        # them leaves the game's default color).
        for key in ("cl_crosshaircolor_r", "cl_crosshaircolor_g", "cl_crosshaircolor_b"):
            val = settings.get(key)
            if val not in (None, ""):
                lines.append(f"{key} {val}")
    alpha = settings.get("cl_crosshairalpha") or settings.get("cl_crosshaircolor_a")
    use_alpha = _yes_no(settings.get("cl_crosshairusealpha"))
    if alpha not in (None, "") and use_alpha != 0:
        lines.append(f"cl_crosshaircolor_a {alpha}")
    elif use_alpha == 0:
        lines.append("cl_crosshaircolor_a 255")
    return lines


def crosshair_summary(settings: dict) -> str | None:
    """Compact one-line crosshair summary from prosettings fields, or None."""
    if not settings:
        return None
    parts = []
    style = (settings.get("cl_crosshairstyle") or "").strip()
    if style:
        parts.append(style)
    for key, label in (
        ("cl_crosshairsize", "size"), ("cl_crosshairthickness", "thickness"),
        ("cl_crosshairgap", "gap"),
    ):
        if settings.get(key) not in (None, ""):
            parts.append(f"{label} {settings[key]}")
    if _yes_no(settings.get("cl_crosshairdot")) == 1:
        parts.append("dot")
    if _yes_no(settings.get("cl_crosshair_drawoutline")) == 1:
        parts.append("outline")
    color = (settings.get("cl_crosshaircolor") or "").strip()
    if color.lower() in _PRESET_COLOR_CVARS:
        parts.append(color.lower())
    elif color.lower() == "custom":
        parts.append("custom rgb(%s,%s,%s)" % (
            settings.get("cl_crosshaircolor_r", "?"),
            settings.get("cl_crosshaircolor_g", "?"),
            settings.get("cl_crosshaircolor_b", "?"),
        ))
    return ", ".join(parts) or None


def resolve_crosshair_settings(nickname: str, *, retries: int = 3) -> dict:
    """Scraped crosshair fields for a player ({} when unknown/offline).

    Retries transient network flakes: a single failed fetch must not silently
    downgrade a render to the demo fallback crosshair.
    """
    import time

    for attempt in range(max(1, retries)):
        try:
            settings = scrape_player_crosshair(nickname)
            if settings:
                return settings
        except Exception as e:
            print(f"  [WARN] prosettings crosshair lookup failed (attempt {attempt + 1}): {e}")
        time.sleep(5)
    return {}


def resolve_crosshair(
    nickname: str,
    fallback: "callable[[], list[str]] | None" = None,
    *,
    screen_height: int = 1440,
) -> tuple[list[str], dict]:
    """Prosettings crosshair first, demo share code fallback.

    Returns (cvars, info) where info is {"source": "prosettings", "settings"}
    or {"source": "demo"}. Empty cvars + {"source": "none"} when neither hits.
    """
    settings = resolve_crosshair_settings(nickname) if (nickname or "").strip() else {}
    cvars = crosshair_convars(settings, screen_height=screen_height)
    if cvars:
        print(f"  Crosshair: prosettings ({nickname})")
        return cvars, {"source": "prosettings", "settings": settings}
    if fallback is not None:
        cvars = fallback() or []
        if cvars:
            print("  Crosshair: demo share code")
            return cvars, {"source": "demo"}
    return [], {"source": "none"}


def viewmodel_convars(settings: dict) -> list[str]:
    """CS2 convars for viewmodel and HUD fields present in *settings*."""
    lines: list[str] = []
    mapping = (
        ("viewmodel_fov", "viewmodel_fov"),
        ("viewmodel_offset_x", "viewmodel_offset_x"),
        ("viewmodel_offset_y", "viewmodel_offset_y"),
        ("viewmodel_offset_z", "viewmodel_offset_z"),
        ("viewmodel_presetpos", "viewmodel_presetpos"),
        ("hud_scaling", "hud_scaling"),
    )
    for key, cvar in mapping:
        val = settings.get(key)
        if val is None or val == "":
            continue
        lines.append(f"{cvar} {val}")
    return lines


def scrape_list(session: requests.Session | None = None) -> dict[str, list[dict]]:
    """Fetch the CS2 list page and return nickname_lower -> list of settings."""
    sess = session or requests.Session()
    resp = sess.get(LIST_URL, headers=_UA, timeout=90)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "lxml")
    table = soup.find("table")
    if table is None:
        raise RuntimeError("prosettings CS2 list: no <table> found")

    headers = [th.get_text(strip=True) for th in table.find_all("th")]

    def col(*names: str) -> int:
        for n in names:
            if n in headers:
                return headers.index(n)
        raise KeyError(f"column not found among {headers}: {names}")

    i_team = col("Team")
    i_player = col("Player")
    i_res = col("Resolution")
    i_aspect = col("Aspect Ratio")
    i_scale = col("Scaling Mode")

    out: dict[str, list[dict]] = {}
    for tr in table.find_all("tr"):
        cells = [td.get_text(strip=True) for td in tr.find_all("td")]
        if len(cells) <= max(i_player, i_res, i_aspect, i_scale, i_team):
            continue
        nick = cells[i_player].strip()
        if not nick:
            continue
        parsed = _parse_resolution(cells[i_res])
        if not parsed:
            continue
        w, h = parsed
        key = nick.lower()
        entry = {
            "nickname": nick,
            "team": cells[i_team].strip(),
            "resolution": f"{w}x{h}",
            "width": w,
            "height": h,
            "aspect_ratio": cells[i_aspect].strip() or "",
            "scaling_mode": _normalize_scaling(cells[i_scale]),
        }
        out.setdefault(key, []).append(entry)
    if not out:
        raise RuntimeError("prosettings CS2 list: parsed 0 players")
    return out


def save_cache(players: dict[str, list[dict]], path: Path = CACHE_PATH) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    count = sum(len(v) for v in players.values())
    payload = {
        "source": LIST_URL,
        "scraped_at": datetime.now(timezone.utc).isoformat(),
        "count": count,
        "players": players,
    }
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


def load_cache(path: Path = CACHE_PATH) -> dict[str, list[dict]]:
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    raw = data.get("players") or {}
    # Migrate legacy flat dict values -> list
    out: dict[str, list[dict]] = {}
    for k, v in raw.items():
        if isinstance(v, list):
            out[k] = v
        elif isinstance(v, dict):
            out[k] = [v]
    return out


def scrape_and_cache(*, force: bool = False, path: Path = CACHE_PATH) -> dict[str, list[dict]]:
    if path.exists() and not force:
        players = load_cache(path)
        if players:
            return players
    players = scrape_list()
    save_cache(players, path)
    return players


def _pick_entry(nickname: str, entries: list[dict]) -> dict:
    if len(entries) == 1:
        return entries[0]
    # Prefer exact case match (NiKo vs niko).
    exact = [e for e in entries if e.get("nickname") == nickname]
    if len(exact) == 1:
        # If the exact-case entry is legacy 4:3 stretched but a same-nick
        # 16:9 Native entry exists, prefer the modern native settings.
        if exact[0].get("aspect_ratio") != "16:9":
            native = [e for e in entries
                      if e.get("aspect_ratio") == "16:9"
                      and e.get("scaling_mode", "").lower() == "native"]
            if native:
                return native[0]
        return exact[0]
    if exact:
        entries = exact
    # Prefer 16:9 Native (modern default) over legacy 4:3 stretched when ambiguous.
    native = [e for e in entries if e.get("aspect_ratio") == "16:9"
              and e.get("scaling_mode", "").lower() == "native"]
    if len(native) == 1:
        return native[0]
    if not entries:
        return exact[0] if exact else entries[0]
    print(f"  [WARN] ambiguous prosettings nick {nickname!r}: "
          f"{[(e.get('nickname'), e.get('team')) for e in entries]} — using first")
    return entries[0]


def _ensure_viewmodel(entry: dict, nickname: str, *, force: bool = False) -> dict:
    """Attach viewmodel fields to a cache entry (scrapes player page if needed)."""
    vm_keys = (
        "viewmodel_fov", "viewmodel_offset_x", "viewmodel_offset_y",
        "viewmodel_offset_z", "viewmodel_presetpos",
    )
    if not force and any(entry.get(k) is not None for k in vm_keys):
        return entry
    vm = scrape_player_viewmodel(entry.get("nickname") or nickname)
    if vm:
        entry.update(vm)
    return entry


class VideoSettingsUnresolved(RuntimeError):
    """prosettings has no usable video settings for this player.

    Raised instead of silently returning 1920x1080 Native. That fallback shipped
    a whole render at the wrong aspect on 2026-11-07: dem0n's card claimed
    1920x1080 / 16:9 Native (the default) while he actually plays 1280x960 /
    4:3 Stretched, so the capture was started at the wrong aspect and had to be
    killed. A wrong-aspect POV is worse than no POV, and the failure is silent
    until someone eyeballs the video.
    """

    def __init__(self, nickname: str, reason: str = "not found on prosettings"):
        self.nickname = nickname
        self.reason = reason
        super().__init__(
            f"no video settings for {nickname!r} ({reason}). "
            f"Rendering at the fallback aspect would ship a wrong-looking POV; "
            f"set the resolution/aspect/scaling on the player account "
            f"('python main.py player add') or add the player to "
            f"{CACHE_PATH.name}, then re-run."
        )


def _ordered_label_values(soup: BeautifulSoup) -> list[tuple[str, str]]:
    """All label/value pairs in document order (first occurrence matters).

    prosettings repeats labels: a player page carries the player's own
    Resolution/Aspect Ratio *and* the monitor's. ``_label_value_map`` keeps the
    LAST value, which silently selected 1920x1080 16:9 (the monitor) instead of
    dem0n's real 1280x960 4:3 Stretched.
    """
    pairs: list[tuple[str, str]] = []
    for tr in soup.find_all("tr"):
        cells = [c.get_text(" ", strip=True) for c in tr.find_all(["th", "td"])]
        if len(cells) >= 2 and cells[0] and cells[1]:
            pairs.append((cells[0].lower(), cells[1]))
    for dl in soup.find_all("dl"):
        dts, dds = dl.find_all("dt"), dl.find_all("dd")
        for dt, dd in zip(dts, dds):
            k, v = dt.get_text(" ", strip=True), dd.get_text(" ", strip=True)
            if k and v:
                pairs.append((k.lower(), v))
    return pairs


def _video_section_pairs(soup: BeautifulSoup) -> list[tuple[str, str]]:
    """Label/value pairs inside the page's "Video Settings" section, if any."""
    for h in soup.find_all(["h2", "h3", "h4"]):
        if "video" in h.get_text(" ", strip=True).lower():
            table = h.find_next("table")
            if table is None:
                continue
            pairs: list[tuple[str, str]] = []
            for tr in table.find_all("tr"):
                cells = [c.get_text(" ", strip=True) for c in tr.find_all(["th", "td"])]
                if len(cells) >= 2 and cells[0] and cells[1]:
                    pairs.append((cells[0].lower(), cells[1]))
            if pairs:
                return pairs
    return []


def scrape_player_video_settings(
    nickname: str,
    session: requests.Session | None = None,
) -> dict | None:
    """Fetch resolution/aspect/scaling from a player's own prosettings page.

    The LIST cache only holds the players prosettings features; a player who is
    missing from the list can still have a page (dem0n does). The Video Settings
    section wins over page-wide labels, and the FIRST value wins within a scope,
    because pages repeat the labels for the monitor's native mode. Returns None
    when the page is missing or carries no resolution.
    """
    nick = (nickname or "").strip()
    if not nick:
        return None
    sess = session or requests.Session()
    try:
        resp = _player_page(nick, sess)
        if resp.status_code != 200:
            return None
        soup = BeautifulSoup(resp.text, "lxml")
    except Exception:
        return None

    pairs = _video_section_pairs(soup) or _ordered_label_values(soup)

    def first(label: str) -> str | None:
        return next((v for k, v in pairs if k == label), None)

    raw_res = first("resolution")
    if not raw_res:
        return None
    parsed = _parse_resolution(raw_res)
    if not parsed:
        return None
    width, height = parsed
    res = f"{width}x{height}"
    return {
        "resolution": res,
        "width": width,
        "height": height,
        "aspect_ratio": first("aspect ratio") or _aspect_for(width, height),
        "scaling_mode": _normalize_scaling(first("scaling mode") or "Native"),
        "hud_scaling": _parse_num(first("hud scaling") or ""),
        "source": "prosettings",
    }


def _aspect_for(width: int, height: int) -> str:
    """Canonical aspect label for a pixel size (16:9, 4:3, 5:4, 16:10)."""
    if not width or not height:
        return ""
    ratio = width / height
    for label, target in (("16:9", 16 / 9), ("16:10", 16 / 10),
                          ("4:3", 4 / 3), ("5:4", 5 / 4)):
        if abs(ratio - target) < 0.02:
            return label
    return f"{width}:{height}"


def resolve_video_settings(
    nickname: str,
    *,
    refresh_if_missing: bool = True,
    fetch_viewmodel: bool = True,
) -> dict:
    """Return video settings for a player, or raise VideoSettingsUnresolved.

    Lookup order: scraped LIST cache -> the player's own prosettings page.
    There is deliberately no default fallback: an unverified aspect ratio used
    to render whole POVs at the wrong shape (see VideoSettingsUnresolved).
    """
    nick = (nickname or "").strip()
    key = nick.lower()
    players = load_cache()
    if key not in players and refresh_if_missing:
        try:
            players = scrape_and_cache(force=True)
        except Exception as e:
            print(f"  [WARN] prosettings scrape failed: {e}")
            players = load_cache()

    entries = players.get(key) or []
    if not entries:
        direct = scrape_player_video_settings(nick)
        if direct is None:
            raise VideoSettingsUnresolved(nick)
        print(f"  [prosettings] {nick}: not in the list cache, used the player "
              f"page ({direct['resolution']} {direct['aspect_ratio']} "
              f"{direct['scaling_mode']})")
        if fetch_viewmodel:
            direct.update(scrape_player_viewmodel(nick))
        direct["nickname"] = nick
        direct.setdefault("team", "")
        return direct

    hit = dict(_pick_entry(nick, entries))
    if fetch_viewmodel:
        before = {k: hit.get(k) for k in (
            "viewmodel_fov", "viewmodel_offset_x", "viewmodel_offset_y",
            "viewmodel_offset_z", "viewmodel_presetpos",
        )}
        hit = _ensure_viewmodel(hit, nick)
        if any(hit.get(k) != before[k] for k in before):
            # Replace matching cache row and persist.
            for i, e in enumerate(entries):
                if (
                    e.get("nickname") == hit.get("nickname")
                    and e.get("team") == hit.get("team")
                    and e.get("resolution") == hit.get("resolution")
                ):
                    entries[i] = hit
                    players[key] = entries
                    try:
                        save_cache(players)
                    except Exception:
                        pass
                    break

    return {
        "nickname": hit.get("nickname", nick),
        "team": hit.get("team", ""),
        "resolution": hit["resolution"],
        "width": int(hit["width"]),
        "height": int(hit["height"]),
        "aspect_ratio": hit.get("aspect_ratio", ""),
        "scaling_mode": hit.get("scaling_mode", "Native"),
        "viewmodel_fov": hit.get("viewmodel_fov"),
        "viewmodel_offset_x": hit.get("viewmodel_offset_x"),
        "viewmodel_offset_y": hit.get("viewmodel_offset_y"),
        "viewmodel_offset_z": hit.get("viewmodel_offset_z"),
        "viewmodel_presetpos": hit.get("viewmodel_presetpos"),
        "hud_scaling": hit.get("hud_scaling"),
        "source": "prosettings",
    }


def backlog_video_fields(nickname: str) -> dict:
    """Fields to merge into a backlog entry."""
    s = resolve_video_settings(nickname)
    fields = {
        "resolution": s["resolution"],
        "aspect_ratio": s["aspect_ratio"],
        "scaling_mode": s["scaling_mode"],
        "capture_width": s["width"],
        "capture_height": s["height"],
        "video_settings_source": s.get("source", "prosettings"),
    }
    for k in (
        "viewmodel_fov", "viewmodel_offset_x", "viewmodel_offset_y",
        "viewmodel_offset_z", "viewmodel_presetpos", "hud_scaling",
    ):
        if s.get(k) is not None:
            fields[k] = s[k]
    return fields


def sync_player_accounts(*, force_scrape: bool = True) -> dict:
    """Scrape prosettings (optional) and write video fields onto every player_accounts row.

    Returns a summary dict with matched / defaulted / accounts lists.
    """
    from cs2archive.player_accounts import _load_accounts, _save_accounts

    if force_scrape:
        scrape_and_cache(force=True)
    else:
        scrape_and_cache(force=False)

    records = _load_accounts()
    matched: list[dict] = []
    defaulted: list[dict] = []

    for rec in records:
        nick = (rec.get("nickname") or "").strip()
        if not nick:
            continue
        s = resolve_video_settings(nick, refresh_if_missing=False)
        rec["resolution"] = s["resolution"]
        rec["aspect_ratio"] = s["aspect_ratio"]
        rec["scaling_mode"] = s["scaling_mode"]
        rec["capture_width"] = int(s["width"])
        rec["capture_height"] = int(s["height"])
        rec["video_settings_source"] = s.get("source", "default")
        for k in (
            "viewmodel_fov", "viewmodel_offset_x", "viewmodel_offset_y",
            "viewmodel_offset_z", "viewmodel_presetpos", "hud_scaling",
        ):
            if s.get(k) is not None:
                rec[k] = s[k]
        row = {
            "nickname": nick,
            "steam_id": rec.get("steam_id") or "",
            "resolution": rec["resolution"],
            "aspect_ratio": rec["aspect_ratio"],
            "scaling_mode": rec["scaling_mode"],
            "source": rec["video_settings_source"],
            "team": s.get("team", ""),
            "viewmodel_fov": s.get("viewmodel_fov"),
        }
        if s.get("source") == "prosettings":
            matched.append(row)
        else:
            defaulted.append(row)

    _save_accounts(records)
    return {
        "total": len(records),
        "matched": matched,
        "defaulted": defaulted,
    }


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="Scrape prosettings.net CS2 video settings")
    parser.add_argument("--force", action="store_true", help="Re-scrape even if cache exists")
    parser.add_argument("--lookup", metavar="NICK", help="Print settings for one player")
    parser.add_argument(
        "--sync-accounts",
        action="store_true",
        help="Write video settings onto every .data/player_accounts.json entry",
    )
    args = parser.parse_args()

    if args.lookup:
        s = resolve_video_settings(args.lookup, refresh_if_missing=True)
        print(json.dumps(s, indent=2))
        return

    if args.sync_accounts:
        summary = sync_player_accounts(force_scrape=True)
        print(f"Synced {summary['total']} accounts "
              f"({len(summary['matched'])} prosettings, "
              f"{len(summary['defaulted'])} default 1920x1080)")
        print("\nMatched:")
        for r in sorted(summary["matched"], key=lambda x: x["nickname"].lower()):
            print(f"  {r['nickname']:20} {r['resolution']:12} {r['aspect_ratio']:6} "
                  f"{r['scaling_mode']:12} steam={r['steam_id'] or '-'}  {r.get('team','')}")
        if summary["defaulted"]:
            print("\nDefaulted (not on prosettings list):")
            for r in sorted(summary["defaulted"], key=lambda x: x["nickname"].lower()):
                print(f"  {r['nickname']:20} steam={r['steam_id'] or '-'}")
        return

    players = scrape_and_cache(force=args.force)
    n = sum(len(v) for v in players.values())
    print(f"Cached {n} player entries ({len(players)} unique nicks) -> {CACHE_PATH}")


if __name__ == "__main__":
    main()
