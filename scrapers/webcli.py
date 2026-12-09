"""Browser driver for Cloudflare-protected sites, via the shared ``web`` CLI.

Replaces the per-project stealth browsers (CloakBrowser / raw Playwright) for
HLTV. The ``web`` tool (agent-web) keeps a persistent, logged-in Chromium
running as a daemon, so a scraping run behaves like a person with a browser
open: cookies survive restarts, and a page fetch is a real navigation instead
of an HTTP request that Cloudflare is free to reset.

Scope of this module is exactly what the scrapers need:

* :func:`fetch_page_html` — navigate and return the rendered HTML.
* :func:`download` — let the browser download a file (Cloudflare-signed
  endpoints only work when the download starts *inside* the session).

Configuration (all optional):

``CS2ARCHIVE_WEB_CLI``     path to the CLI (default: ``web`` on PATH)
``CS2ARCHIVE_WEB_SESSION`` agent-web session key (default ``cs2archive-listener``),
                           so the listener's browser never competes with a
                           developer's interactive one
``CS2ARCHIVE_WEB_TIMEOUT`` seconds for a navigation/download (default 180)
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

DEFAULT_SESSION = "cs2archive-listener"

# agent-web drives ONE active tab per session, so two threads navigating at the
# same time hijack each other: a 575 MB demo download reported "saved" while the
# file was still empty because another call navigated the tab away mid-transfer
# (2026-12-07). Every CLI call goes through this lock — cheap, and the browser
# is the bottleneck anyway.
_CLI_LOCK = threading.RLock()


def _cross_process_lock():
    """Serialise browser use across *processes* too.

    The listener calls into this module from the parent process and from worker
    subprocesses (backlog creation, avatar fetch). A thread lock cannot see the
    other process, and agent-web drives a single tab per session: a nav from one
    process cancels the other's in-flight download — observed as a 0-byte
    archive reported as "saved" (2026-12-07). An advisory flock on a file in the
    session directory keeps both sides honest; the lock is released by the OS if
    a process dies.
    """
    import contextlib
    import fcntl
    import tempfile

    path = Path(tempfile.gettempdir()) / (
        "cs2archive-agent-web-" + os.environ.get(
            "AGENT_WEB_SESSION",
            os.environ.get("CS2ARCHIVE_WEB_SESSION", DEFAULT_SESSION)).replace("/", "_")
        + ".lock")
    @contextlib.contextmanager
    def _guard():
        fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)
    return _guard()


class WebCliError(RuntimeError):
    """The browser CLI is missing, or the action failed."""


def _cli() -> str:
    exe = os.environ.get("CS2ARCHIVE_WEB_CLI", "web")
    path = shutil.which(exe) or (exe if Path(exe).is_file() else None)
    if not path:
        raise WebCliError(
            "agent-web CLI not found (looked for 'web'). Install it with "
            "~/Projects/agent-web/install.sh or set CS2ARCHIVE_WEB_CLI."
        )
    return path


def _env() -> dict[str, str]:
    env = dict(os.environ)
    env.setdefault("AGENT_WEB_SESSION",
                   os.environ.get("CS2ARCHIVE_WEB_SESSION", DEFAULT_SESSION))
    return env


_MODE_READY = False


def ensure_headed() -> None:
    """Cloudflare's interstitial never clears in headless Chromium here.

    Measured 2026-12-06: a fresh profile in headless mode sits on "Just a
    moment…" indefinitely; the same profile in headed mode loads HLTV on the
    first navigation. Switching is idempotent and costs one daemon restart per
    process.

    The status/switch sequence MUST be inside the same cross-process lock as
    every other browser call: two processes racing ``web headed`` restart the
    daemon while another is mid-navigation, which closes the browser context
    and fails every poll with ``Target page, context or browser has been
    closed`` (2026-12-08).
    """
    global _MODE_READY
    if _MODE_READY:
        return
    env = _env()
    with _CLI_LOCK, _cross_process_lock():
        status = subprocess.run([_cli(), "status", "--json"], capture_output=True,
                                text=True, timeout=60, env=env)
        mode = ""
        try:
            mode = str((json.loads(status.stdout or "{}") or {}).get("mode") or "")
        except (json.JSONDecodeError, TypeError):
            mode = ""
        if mode != "headed":
            subprocess.run([_cli(), "headed"], capture_output=True, text=True,
                           timeout=180, env=env)
    _MODE_READY = True


def _restart_browser_session() -> None:
    """Restart the agent-web daemon after its Playwright context dies.

    The HTTP health endpoint stays up while ``page()`` fails, so the CLI's
    normal auto-start logic never fires. A stop + open forces the daemon and
    its Chromium context to be recreated.
    """
    env = _env()
    try:
        subprocess.run([_cli(), "recover"], capture_output=True, text=True,
                       timeout=120, env=env)
    except (OSError, subprocess.SubprocessError):
        # Fallback for an older agent-web without the recover command.
        for cmd in ([_cli(), "stop"], [_cli(), "open", "about:blank"]):
            try:
                subprocess.run(cmd, capture_output=True, text=True, timeout=60, env=env)
            except (OSError, subprocess.SubprocessError):
                pass
        time.sleep(1.0)


def _run(*args: str, timeout: float | None = None) -> subprocess.CompletedProcess:
    cmd = [_cli(), *args, "--json"]
    with _CLI_LOCK, _cross_process_lock():
        for attempt in (0, 1):
            try:
                result = subprocess.run(
                    cmd, capture_output=True, text=True,
                    timeout=timeout or float(os.environ.get("CS2ARCHIVE_WEB_TIMEOUT", 180)),
                    env=_env(),
                )
            except subprocess.TimeoutExpired as exc:
                raise WebCliError(f"web {' '.join(args[:2])} timed out") from exc
            if (attempt == 0 and result.returncode != 0
                    and _BROWSER_CLOSED in (result.stderr or result.stdout or "").lower()):
                _restart_browser_session()
                continue
            return result
    raise WebCliError("web browser restart failed")


_BROWSER_CLOSED = "target page, context or browser has been closed"


def _json(result: subprocess.CompletedProcess) -> dict:
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip().splitlines()
        raise WebCliError(detail[-1] if detail else "web CLI failed")
    raw = (result.stdout or "").strip()
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return {"raw": raw}


def available() -> bool:
    try:
        _cli()
        return True
    except WebCliError:
        return False


def open_url(url: str, *, timeout: float | None = None) -> dict:
    """Navigate the session's tab to ``url`` and report status."""
    return _json(_run("open", url, timeout=timeout))


def page_html(*, max_chars: int = 20_000_000) -> str:
    data = _json(_run("html", "--max-chars", str(max_chars)))
    html = data.get("html") or ""
    if not html:
        raise WebCliError("browser returned an empty page")
    return html


def eval_js(expression: str) -> object:
    """Evaluate JS in the page; the CLI returns {"value": <result>}."""
    data = _json(_run("eval", expression))
    if isinstance(data, dict):
        if "value" in data:
            return data["value"]
        if "result" in data:
            return data["result"]
    return data


def fetch_page_html(
    url: str,
    *,
    wait_selector: str | None = None,
    timeout_ms: int = 60_000,
    poll_s: float = 0.5,
) -> str:
    """Navigate to ``url`` and return the rendered HTML.

    ``wait_selector`` is polled in the page (Cloudflare's interstitial and
    HLTV's client-side rendering both resolve out of band), which is what the
    old Playwright ``wait_for_selector`` did.
    """
    ensure_headed()
    deadline = time.monotonic() + timeout_ms / 1000.0
    open_url(url, timeout=max(30.0, timeout_ms / 1000.0))
    if wait_selector:
        probe = ("!!document.querySelector(" + json.dumps(wait_selector) + ")")
        while True:
            try:
                if eval_js(probe):
                    break
            except WebCliError:
                pass
            if time.monotonic() > deadline:
                raise WebCliError(
                    f"{wait_selector!r} never appeared on {url} "
                    f"({timeout_ms / 1000:.0f}s)")
            time.sleep(poll_s)
    # HLTV renders progressively; give late panels a beat after the selector.
    time.sleep(1.0)
    return page_html()


def download(
    url: str,
    dest: Path | str,
    *,
    click: str | None = None,
    timeout_ms: int = 180_000,
) -> Path:
    """Let the browser download ``url`` (optionally after clicking) to ``dest``."""
    ensure_headed()
    # Absolute path or nothing: the browser daemon resolves the destination
    # against ITS cwd (the agent-web checkout), so a relative path silently
    # writes the archive somewhere else — the caller then sees an empty file,
    # retries, and downloads hundreds of MB per attempt (2026-12-07: 12 GB of
    # Playwright artifacts and a 575 MB archive in Projects/agent-web/demos).
    dest = Path(dest).expanduser()
    if not dest.is_absolute():
        dest = (Path.cwd() / dest).resolve()
    dest.parent.mkdir(parents=True, exist_ok=True)
    args = ["download", url, str(dest),
            "--timeout", str(timeout_ms)]
    if click:
        args += ["--click", click]
    data = _json(_run(*args, timeout=max(120.0, timeout_ms / 1000.0 + 120)))
    saved = Path(data.get("path") or dest)
    # Playwright's saveAs has already returned, but the page can still be
    # holding the handle for a moment on a big archive; poll briefly before
    # declaring failure so a slow flush is not read as an empty download.
    for _ in range(20):
        if saved.is_file() and saved.stat().st_size > 0:
            return saved
        time.sleep(0.25)
    raise WebCliError(f"browser reported a download but {saved} is empty")


def fetch_bytes(url: str, *, timeout: float | None = None) -> bytes | None:
    """Fetch a binary asset (image) through the browser session.

    Playwright only reports a *download* for ``Content-Disposition: attachment``
    navigations, and ``fetch()`` from an HLTV page is blocked by CORS on the
    image CDN. So: navigate the tab to the image itself (same-origin), redraw it
    into a canvas and read the data URL back. Cookies and Cloudflare clearance
    still apply, which is what the HLTV CDN needs.
    """
    import base64
    import html as _html

    # URLs scraped out of HTML carry &amp; — the CDN's signature check rejects
    # the escaped form (403 sig_invalid), so unescape before navigating.
    url = _html.unescape(url)
    open_url(url, timeout=timeout or 120)
    # An image "page" is a single <img>; wait for it to finish decoding before
    # the canvas copy (a blank canvas returns a fully transparent PNG otherwise).
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        try:
            if eval_js("(() => { const i = document.images[0];"
                       " return !!(i && i.complete && i.naturalWidth); })()"):
                break
        except WebCliError:
            pass
        time.sleep(0.25)
    js = (
        "(() => {"
        "  const img = document.querySelector('img');"
        "  if (!img || !img.naturalWidth) return null;"
        "  const c = document.createElement('canvas');"
        "  c.width = img.naturalWidth; c.height = img.naturalHeight;"
        "  c.getContext('2d').drawImage(img, 0, 0);"
        "  try { return c.toDataURL('image/png'); } catch (e) { return null; }"
        "})()"
    )
    value = eval_js(js)
    if not isinstance(value, str) or "base64," not in value:
        return None
    return base64.b64decode(value.split("base64,", 1)[1])
