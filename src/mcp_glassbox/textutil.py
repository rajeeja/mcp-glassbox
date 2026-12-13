"""Small text helpers shared by the extract core and extractor plugins."""

from __future__ import annotations

import re
import signal
import threading
from typing import Any

UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")

_GLOBUS_TUPLE_RE = re.compile(
    r"Remote execution failed on ([a-zA-Z0-9_.-]+).*?(\d{3}),\s*'([A-Z_]+)',\s*'([^']+)'"
)


def clean_error_message(raw: str, max_len: int = 160) -> str:
    """Turn raw HTTP/Globus tuple error dumps into a clean one-line human message."""
    m = _GLOBUS_TUPLE_RE.search(raw)
    if m:
        ep, code, kind, msg = m.groups()
        out = f"{ep}: HTTP {code} {kind} — {UUID_RE.sub(ep, msg)}"
        return out if len(out) <= max_len else out[: max_len - 1].rstrip() + "…"
    single = " ".join(raw.split())
    if len(single) <= max_len:
        return single
    cut = single[: max_len - 1]
    if " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    return cut + "…"


def short_name(val: Any) -> str:
    """Shorten paths to their basename and long strings to ~32 chars."""
    s = str(val)
    if ("/" in s or "\\" in s) and len(s) > 28:
        parts = [p for p in re.split(r"[\\/]", s) if p]
        return parts[-1] if parts else s
    return s[:32] + ("…" if len(s) > 32 else "")


class StopSignals:
    """Turn SIGTERM (and SIGINT/SIGBREAK) into ``KeyboardInterrupt``.

    MCP clients stop servers with SIGTERM; without this the proxy dies before it
    can write the final report. Install it before setup starts so an early
    signal is not lost; until :meth:`arm` is called a signal is only remembered,
    and ``arm()`` raises it then. Does nothing off the main thread.
    """

    def __init__(self) -> None:
        self._armed = False
        self._pending = False
        self._saved: dict[int, Any] = {}
        if threading.current_thread() is not threading.main_thread():
            return
        for name in ("SIGTERM", "SIGINT", "SIGBREAK"):
            sig = getattr(signal, name, None)
            if sig is None:
                continue
            try:
                self._saved[sig] = signal.signal(sig, self._handle)
            except (OSError, ValueError):
                continue

    def _handle(self, signum: int, frame: Any) -> None:
        if self._armed:
            raise KeyboardInterrupt
        self._pending = True

    def arm(self) -> None:
        self._armed = True
        if self._pending:
            raise KeyboardInterrupt

    def restore(self) -> None:
        self._armed = False
        for sig, handler in self._saved.items():
            try:
                signal.signal(sig, handler)
            except (OSError, ValueError):
                pass
        self._saved.clear()
