"""Make stdout/stderr UTF-8-safe before anything prints.

A player nick with a non-cp1252 character (e.g. the Turkish dotless i in
"Wıcadia") raised UnicodeEncodeError inside a `print` and killed the render at
step 2 — a multi-hour job lost to a log line. Console encodings are a property of
the host shell, not of our data, so every entry point reconfigures its streams
once instead of sanitising each f-string.
"""
from __future__ import annotations

import sys


def safe_stdio() -> None:
    """Reconfigure stdout/stderr to UTF-8 with replacement (idempotent, safe)."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError, ValueError):
            # Piped/older streams may not support reconfigure; the
            # errors="replace" policy is what matters, and PYTHONIOENCODING
            # covers children we spawn.
            pass
