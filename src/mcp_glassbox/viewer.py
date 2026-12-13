"""Local HTTP server to browse all captured MCP trace sessions."""

from __future__ import annotations

import functools
import sys
import webbrowser
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from mcp_glassbox.html_report import rebuild_index
from mcp_glassbox.schema import default_home_dir


def serve_ui(
    *,
    trace_dir: Path | str | None = None,
    host: str = "127.0.0.1",
    port: int = 8765,
    open_browser: bool = False,
) -> int:
    """Serve ``<trace_dir>/index.html`` and session HTML reports locally."""
    root = Path(trace_dir) if trace_dir is not None else default_home_dir()
    rebuild_index(root)

    class _Handler(SimpleHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # pragma: no cover
            pass

        def do_GET(self) -> None:  # noqa: N802
            if self.path in ("/", "/index.html"):
                rebuild_index(root)
            super().do_GET()

    handler = functools.partial(_Handler, directory=str(root))
    httpd = ThreadingHTTPServer((host, port), handler)
    url = f"http://{host}:{port}/"
    print(f"[mcp-glassbox] Glassbox history UI running at {url}", file=sys.stderr)
    if open_browser:
        webbrowser.open(url)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0
