"""
HLTV demo acquisition via Playwright Chromium (download + extract + map selection).
Used by pipeline step 1 and `main.py hltv match`.
"""

from __future__ import annotations

import re
import shutil
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from rich.console import Console

from cs2archive.config import settings
from cs2archive.downloader import extract_demo, file_size_mb, is_already_downloaded, record_download
from cs2archive.models import DemoSource, DownloadResult, DownloadStatus, MatchInfo

console = Console(force_terminal=True)

ARCHIVE_EXTENSIONS = {".rar", ".zip", ".7z"}
MIN_ARCHIVE_BYTES = 1_000_000
DEFAULT_PROFILE_DIR = Path(".sessions/hltv-cloak")


def _navigate_with_retry(
    page,
    url: str,
    *,
    wait_selector: str | None,
    timeout_ms: int,
    max_retries: int = 3,
) -> str:
    """Navigate to URL, retry on network errors (ERR_CONNECTION_RESET etc)."""
    import time

    for attempt in range(1, max_retries + 1):
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            page.wait_for_timeout(3000)
            if wait_selector:
                page.wait_for_selector(wait_selector, timeout=timeout_ms)
            return page.content()
        except Exception as e:
            if attempt < max_retries:
                delay = min(2 * attempt, 60)
                time.sleep(delay)
            else:
                raise


@contextmanager
def _hltv_context(profile: Path, *, headless: bool):
    """Open an anti-automation Playwright Chromium persistent context.

    Prefers a real Chrome/Chromium binary on PATH. ``--enable-automation`` is
    removed and ``--disable-blink-features=AutomationControlled`` is added —
    the documented Playwright setup for Cloudflare-protected HLTV pages.
    """
    from playwright.sync_api import sync_playwright

    options: dict = {
        "headless": headless,
        "viewport": {"width": 1920, "height": 1080},
        "locale": "en-US",
        "ignore_default_args": ["--enable-automation"],
        "args": ["--disable-blink-features=AutomationControlled"],
    }
    if shutil.which("google-chrome") or shutil.which("google-chrome-stable"):
        options["channel"] = "chrome"
    else:
        chromium = shutil.which("chromium") or shutil.which("chromium-browser")
        if chromium:
            options["executable_path"] = chromium

    profile.mkdir(parents=True, exist_ok=True)
    playwright = sync_playwright().start()
    context = None
    try:
        context = playwright.chromium.launch_persistent_context(str(profile.resolve()), **options)
        yield context
    finally:
        if context is not None:
            try:
                context.close()
            except Exception:
                pass
        playwright.stop()


def fetch_hltv_page_html(
    url: str,
    *,
    wait_selector: str = 'a[href*="/matches/"]',
    headless: bool = False,
    profile_dir: Path | None = None,
    timeout_ms: int = 60_000,
) -> str:
    """Fetch an HLTV page HTML through the shared ``web`` browser.

    agent-web keeps one persistent, logged-in Chromium per session, so HLTV
    (Cloudflare) is a real navigation instead of a request that gets reset.
    ``profile_dir`` is accepted for backwards compatibility and ignored — the
    browser profile now belongs to the agent-web session.
    """
    from scrapers import webcli

    return webcli.fetch_page_html(
        url, wait_selector=wait_selector or None, timeout_ms=timeout_ms)


def match_slug_from_url(url: str) -> str:
    """Match folder slug from HLTV URL, prefixed with match ID for uniqueness."""
    m = re.search(r"/matches/(\d+)/([^/?#]+)", url)
    if not m:
        raise ValueError(f"Could not extract match slug from URL: {url}")
    mid = m.group(1)
    path = m.group(2)
    path = re.sub(r"-cs-.*", "", path, flags=re.IGNORECASE)
    path = re.sub(r"-\d{4}$", "", path)
    return f"{mid}-{path}"


def match_id_from_url(url: str) -> str:
    m = re.search(r"/matches/(\d+)/", url)
    return m.group(1) if m else ""


def match_demo_dir(slug: str) -> Path:
    return settings.hltv_demo_dir / slug


def _match_info(url: str) -> MatchInfo:
    slug = match_slug_from_url(url)
    parts = slug.split("-vs-", 1)
    team1 = parts[0].replace("-", " ").title() if parts else slug
    team2 = parts[1].replace("-", " ").title() if len(parts) > 1 else ""
    return MatchInfo(
        match_id=match_id_from_url(url),
        source=DemoSource.HLTV,
        url=url,
        team1=team1,
        team2=team2,
    )


def find_valid_archive(folder: Path) -> Path | None:
    if not folder.is_dir():
        return None
    best: Path | None = None
    for p in folder.iterdir():
        if p.suffix.lower() not in ARCHIVE_EXTENSIONS:
            continue
        try:
            size = p.stat().st_size
        except OSError:
            continue
        if size >= MIN_ARCHIVE_BYTES and (best is None or size > best.stat().st_size):
            best = p
    return best


def remove_invalid_archives(folder: Path) -> None:
    if not folder.is_dir():
        return
    for p in folder.iterdir():
        if p.suffix.lower() not in ARCHIVE_EXTENSIONS:
            continue
        try:
            if p.stat().st_size < MIN_ARCHIVE_BYTES:
                p.unlink()
                console.print(f"[yellow]   Removed undersized archive: {p.name}[/yellow]")
        except OSError:
            pass


def find_dem_for_map(folder: Path, map_name: str) -> Path | None:
    if not folder.is_dir():
        return None
    needle = map_name.lower()
    matches = sorted(
        (p for p in folder.glob("*.dem") if needle in p.name.lower()),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    return matches[0] if matches else None


def _download_with_browser(
    match_url: str,
    dest_path: Path,
    profile_dir: Path,
    *,
    headless: bool,
    max_retries: int = 3,
) -> Path:
    """Download the demo archive through the shared ``web`` browser.

    The endpoint is Cloudflare-signed and only yields a file when the download
    is started from inside the logged-in browser session, so this is a real
    click on "Demo download" in agent-web, not an HTTP GET.
    """
    import random
    import time

    from scrapers import webcli

    dest_path.parent.mkdir(parents=True, exist_ok=True)
    # The match page carries the signed endpoint on the Rewatch button
    # (``<a data-demo-link="/download/demo/<id>">``). Asking the browser for
    # that URL directly is one navigation instead of clicking a control that
    # sits under a sticky header.
    download_url = match_url
    try:
        _page = webcli.fetch_page_html(match_url, wait_selector="a[data-demo-link-button]",
                                       timeout_ms=90_000)
        _m = re.search(r'data-demo-link="(/download/demo/\d+)"', _page)
        if _m:
            download_url = "https://www.hltv.org" + _m.group(1)
    except Exception:  # noqa: BLE001 - fall back to clicking the page
        download_url = match_url
    last: Exception | None = None
    for attempt in range(1, max_retries + 1):
        try:
            console.print(f"  [cyan]Downloading demo (attempt "
                          f"{attempt}/{max_retries}): {download_url}[/cyan]")
            # A GOTV archive is several hundred MB; the CLI's HTTP timeout has
            # to cover the whole transfer, not just the click (measured 575 MB,
            # ~2-3 min on this line — 3 min timed out mid-transfer).
            saved = webcli.download(
                download_url, dest_path,
                click=None if download_url != match_url else "css=[data-demo-link-button]",
                timeout_ms=900_000)
            if saved.suffix.lower() not in ARCHIVE_EXTENSIONS:
                saved = saved.rename(saved.with_suffix(".rar"))
            mb = saved.stat().st_size / 1024 / 1024
            console.print(f"  [green]Downloaded: {saved.name} ({mb:.0f} MB)[/green]")
            return saved
        except Exception as exc:  # noqa: BLE001 - retried below, re-raised after
            last = exc
            console.print(f"  [yellow]Attempt {attempt} failed: {exc}[/yellow]")
            if attempt < max_retries:
                wait = random.uniform(4, 8)
                console.print(f"  [yellow]Retrying in {wait:.0f}s...[/yellow]")
                time.sleep(wait)
    raise RuntimeError(f"Download failed after {max_retries} attempts: {last}")


def _ensure_extracted(archive_path: Path, folder: Path) -> list[Path]:
    existing = list(folder.glob("*.dem"))
    if existing:
        return existing
    console.print(f"[cyan]   [EXTRACT] {archive_path.name} -> {folder.name}/[/cyan]")
    return extract_demo(archive_path, folder)


def resolve_demo_for_pov(
    match_url: str,
    map_name: str,
    *,
    demo_override: Path | None = None,
    force: bool = False,
    headless: bool = False,
    profile_dir: Path | None = None,
) -> Path:
    """Resolve the .dem path for a POV: download (if needed), extract, pick map."""
    profile = profile_dir or DEFAULT_PROFILE_DIR
    slug = match_slug_from_url(match_url)
    folder = match_demo_dir(slug)
    folder.mkdir(parents=True, exist_ok=True)

    if demo_override is not None:
        src = demo_override.resolve()
        if not src.exists():
            raise FileNotFoundError(f"Demo override not found: {src}")
        if src.suffix.lower() == ".dem":
            return src
        if src.suffix.lower() in ARCHIVE_EXTENSIONS:
            _ensure_extracted(src, folder)
            dem = find_dem_for_map(folder, map_name)
            if dem is None:
                raise ValueError(f"No .dem for map '{map_name}' after extracting {src.name}")
            return dem
        raise ValueError(f"Unsupported demo override: {src.suffix}")

    dem = find_dem_for_map(folder, map_name)
    if dem is not None and not force:
        console.print(f"[green]   [OK] Using existing demo: {dem.name}[/green]")
        return dem

    remove_invalid_archives(folder)
    archive = find_valid_archive(folder)

    if force and archive is not None:
        archive.unlink()
        archive = None

    if archive is None:
        console.print(f"[cyan]   [DL] Downloading match archive via agent-web...[/cyan]")
        dest = folder / slug  # extension filled by browser
        archive = _download_with_browser(match_url, dest, profile, headless=headless)
        if archive.stat().st_size < MIN_ARCHIVE_BYTES:
            archive.unlink(missing_ok=True)
            raise ValueError("Downloaded archive is too small (incomplete download)")

    _ensure_extracted(archive, folder)

    dem = find_dem_for_map(folder, map_name)
    if dem is None:
        available = ", ".join(p.name for p in sorted(folder.glob("*.dem")))
        raise ValueError(
            f"No .dem for map '{map_name}' in {folder}. Available: {available or '(none)'}"
        )
    return dem


def acquire_match(
    match_url: str,
    *,
    force: bool = False,
    headless: bool = False,
    profile_dir: Path | None = None,
) -> DownloadResult:
    """Download and extract all demos for a match (no map filter)."""
    started = datetime.now()
    match_info = _match_info(match_url)
    profile = profile_dir or DEFAULT_PROFILE_DIR
    slug = match_slug_from_url(match_url)
    folder = match_demo_dir(slug)
    folder.mkdir(parents=True, exist_ok=True)

    try:
        console.print(f"\n[bold cyan][>>] Acquiring:[/bold cyan] {match_url}")

        existing = is_already_downloaded(match_info.match_id, DemoSource.HLTV)
        if existing and existing.exists() and not force:
            console.print(f"[yellow]   [SKIP] Already in history: {existing}[/yellow]")
            return DownloadResult(
                match=match_info,
                status=DownloadStatus.SKIPPED,
                demo_path=existing,
                file_size_mb=file_size_mb(existing),
                started_at=started,
                completed_at=datetime.now(),
            )

        remove_invalid_archives(folder)
        archive = find_valid_archive(folder)

        if force and archive is not None:
            archive.unlink()
            archive = None

        if archive is None:
            console.print("[cyan]   [DL] Downloading via agent-web...[/cyan]")
            dest = folder / slug
            archive = _download_with_browser(match_url, dest, profile, headless=headless)
            if archive.stat().st_size < MIN_ARCHIVE_BYTES:
                archive.unlink(missing_ok=True)
                raise ValueError("Downloaded archive is too small (incomplete download)")
        else:
            console.print(f"[green]   [OK] Using archive: {archive.name}[/green]")

        dem_paths = _ensure_extracted(archive, folder)
        demo_path = dem_paths[0] if dem_paths else archive

        result = DownloadResult(
            match=match_info,
            status=DownloadStatus.COMPLETED,
            demo_path=demo_path,
            file_size_mb=file_size_mb(archive),
            started_at=started,
            completed_at=datetime.now(),
        )
        record_download(result)
        console.print(
            f"[bold green]   [DONE] {folder} ({len(dem_paths)} .dem file(s))[/bold green]"
        )
        return result

    except Exception as e:
        console.print(f"[bold red]   [ERR] {e}[/bold red]")
        return DownloadResult(
            match=match_info,
            status=DownloadStatus.FAILED,
            error=str(e),
            started_at=started,
            completed_at=datetime.now(),
        )
