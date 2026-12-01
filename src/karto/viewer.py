"""The read-only session viewer: one static page plus the snapshot JSON.

A small stdlib HTTP server, bound to 127.0.0.1 by default, serves the page on
``GET /``, ``session_snapshot()`` on ``GET /api/graph``, the Hand off panel's
data on ``GET /api/handoff`` and the Connections projection on
``GET /api/connections``. Saved runs and digest-verified paths are available
on ``GET /api/incidents`` and ``GET /api/incidents/<run_id>``. Named graph views
are listed on ``GET /api/views`` and run read-only on ``GET /api/view/<name>``.
The session and incident endpoints are read-only.
The only write routes are the three explicit Connections POSTs (settings, Test,
Apply) and ``POST /api/session/new`` (a fresh graph); each checks Host (against the bound address, blocking DNS rebinding)
and same-origin Origin, and on a non-loopback bind the admin bearer token.
Every other method or path is refused. Both ``karto demo`` and ``karto serve``
run it; the demo's Connections page is read-only.

The Relate connection is thread-affine, so the graph is always read on the
thread that owns it: the event-loop thread while a scenario or the proxy is
running (reads are scheduled onto that loop), or the owner thread itself when
it calls in directly. Handler threads never touch the connection.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import errno
import ipaddress
import json
import os
import re
import secrets
import sys
import threading
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit

from .handoff import handoff_info
from .handoff_bundle import bundle_info
from .incidents import RUN_ID, list_incidents, read_incident
from .snapshot import session_snapshot
from .views import VIEWS, list_views, view_ids

PAGE_PATH = Path(__file__).with_name("viewer_page.html")
GALLERY_PATH = Path(__file__).with_name("gallery_page.html")
LANDING_PATH = Path(__file__).with_name("landing_page.html")


def _font_bytes(name: str):
    from .site_v3 import site_fonts_dir

    return lambda: (site_fonts_dir() / name).read_bytes()


def _favicon_bytes() -> bytes:
    from .site_v3 import FAVICON_SVG

    return FAVICON_SVG.encode("utf-8")


_SITE_ASSETS = {
    "/assets/fonts/instrument-sans-latin.woff2": ("font/woff2", _font_bytes("instrument-sans-latin.woff2")),
    "/assets/fonts/geist-mono-latin.woff2": ("font/woff2", _font_bytes("geist-mono-latin.woff2")),
    "/assets/fonts/momo-trust-display-karto.woff2": ("font/woff2", _font_bytes("momo-trust-display-karto.woff2")),
    "/assets/favicon.svg": ("image/svg+xml", _favicon_bytes),
}

SNAPSHOT_TIMEOUT = 5.0
DEFAULT_VIEWER_PORT = 8765


class SnapshotReader:
    """Reads the session graph on its owner thread, never on a handler thread."""

    def __init__(self, runtime: Any) -> None:
        self.runtime = runtime
        self.owner = threading.current_thread()
        self._lock = threading.Lock()
        self._loop: Any = None

    def attach_loop(self, loop: Any) -> None:
        with self._lock:
            self._loop = loop

    def detach_loop(self) -> None:
        with self._lock:
            self._loop = None

    def read(self, timeout: float = SNAPSHOT_TIMEOUT) -> dict[str, Any]:
        return self.call(lambda: session_snapshot(self.runtime), timeout)

    def _owner_loop(self) -> Any:
        with self._lock:
            loop = self._loop
        if loop is None or not loop.is_running():
            raise RuntimeError("the session graph's owner loop is not running")
        return loop

    def call(self, fn: Callable[[], Any], timeout: float = SNAPSHOT_TIMEOUT) -> Any:
        """Run ``fn`` on the owner thread and return its result."""
        if threading.current_thread() is self.owner:
            return fn()
        loop = self._owner_loop()
        future: concurrent.futures.Future = concurrent.futures.Future()

        def run() -> None:
            try:
                future.set_result(fn())
            except BaseException as exc:  # re-raised on the handler thread
                future.set_exception(exc)

        try:
            loop.call_soon_threadsafe(run)
        except RuntimeError as exc:
            raise RuntimeError("the session graph's owner loop is closed") from exc
        return future.result(timeout)

    def call_async(
        self, make_coro: Callable[[], Awaitable[Any]], timeout: float
    ) -> Any:
        """Run a coroutine on the owner loop (Test, Apply) and wait for it."""
        loop = self._owner_loop()

        async def run() -> Any:
            return await make_coro()

        return asyncio.run_coroutine_threadsafe(run(), loop).result(timeout)


WRITE_PATHS = frozenset(
    {
        "/api/connections/settings",
        "/api/connections/test",
        "/api/connections/apply",
        "/api/connections/reviewed-reads",
        "/api/connections/drafts/approve",
        "/api/connections/drafts/discard",
        "/api/session/new",
    }
)
MAX_BODY = 64 * 1024
_WILDCARD = ("0.0.0.0", "::", "")
_HOST_RE = re.compile(r"^(?:\[([0-9A-Fa-f:.]+)\]|([^:\[\]/@\s]+))(?::(\d{1,5}))?$")


def is_loopback(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def host_allowed(host_header: str | None, bind_host: str, bind_port: int) -> bool:
    """Block DNS rebinding: a write must name the bound address, never a DNS
    name that merely resolves to it. A wildcard bind accepts any IP literal
    (and skips the port, which a container port mapping may change)."""
    match = _HOST_RE.match(host_header or "")
    if match is None:
        return False
    name = (match.group(1) or match.group(2)).lower()
    port = match.group(3)
    wildcard = bind_host in _WILDCARD
    if not wildcard and (port is None or int(port) != bind_port):
        return False
    if name == bind_host.lower():
        return True
    if name == "localhost":
        return wildcard or is_loopback(bind_host)
    try:
        address = ipaddress.ip_address(name)
    except ValueError:
        return False
    if wildcard:
        return True
    if is_loopback(bind_host):
        return address.is_loopback
    try:
        return address == ipaddress.ip_address(bind_host)
    except ValueError:
        return False


def _make_handler(
    reader: SnapshotReader,
    connections: Any,
    bind_host: str,
    admin_token: str | None,
) -> type[BaseHTTPRequestHandler]:
    class ViewerHandler(BaseHTTPRequestHandler):
        server_version = "karto-viewer"
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:
            path = urlsplit(self.path).path
            if path == "/":
                self._send(200, "text/html; charset=utf-8", PAGE_PATH.read_bytes())
            elif path in _SITE_ASSETS:
                # Fixed allowlist of packaged fonts/favicon used by the page header.
                content_type, load = _SITE_ASSETS[path]
                self._send(200, content_type, load())
            elif path == "/api/graph":
                self._json_from(reader.read, "session graph unavailable")
            elif path == "/api/views":
                self._json(200, {"views": list_views()})
            elif path.startswith("/api/view/"):
                name = path.removeprefix("/api/view/")
                if name not in VIEWS:
                    self._json(
                        404,
                        {"error": "unknown view; valid views: " + ", ".join(VIEWS)},
                    )
                    return
                self._json_from(
                    lambda: reader.call(
                        lambda: self._run_view(name),
                        timeout=SNAPSHOT_TIMEOUT
                        + reader.runtime.settings.query_timeout,
                    ),
                    "view unavailable",
                )
            elif path == "/api/handoff":
                # Read-only: in-memory last answer plus file hashes; never
                # touches the thread-affine graph, so no owner-loop hop.
                self._json_from(self._handoff_info, "handoff unavailable")
            elif path == "/api/incidents":
                self._json_from(
                    lambda: list_incidents(reader.runtime.settings.evidence_root),
                    "incident history unavailable",
                )
            elif path.startswith("/api/incidents/"):
                run_id = path.removeprefix("/api/incidents/")
                if not RUN_ID.fullmatch(run_id):
                    self._json(400, {"error": "run ID must be 32 lowercase UUID hex characters"})
                    return
                try:
                    payload = read_incident(reader.runtime.settings.evidence_root, run_id)
                except FileNotFoundError:
                    self._json(404, {"error": "incident not found"})
                except Exception:
                    self._json(503, {"error": "incident unavailable"})
                else:
                    self._json(200, payload)
            elif path == "/api/connections" and connections is not None:
                self._json_from(
                    lambda: {
                        **reader.call(connections.projection),
                        "admin_token_required": admin_token is not None,
                    },
                    "connections unavailable",
                )
            else:
                self._json(404, {"error": "not found"})

        def _run_view(self, name: str) -> dict:
            """One named view through the graph_query read-only worker path,
            on the owner thread, plus the node/edge ids the page highlights."""
            result = reader.runtime.graph_query(view=name)
            return {
                "view": name,
                "description": VIEWS[name].description,
                "cypher": result["cypher"],
                "rows": result["rows"],
                "row_count": result["row_count"],
                "truncated": result["truncated"],
                "note": result["note"],
                **view_ids(name, result["rows"]),
            }

        def _handoff_info(self) -> dict:
            """The Hand off panel data: the last path file plus, when a bundle
            was written, its brief and the copy-only target commands."""
            runtime = reader.runtime
            info = handoff_info(runtime.ledger)
            if info:
                bundle = bundle_info(
                    runtime.ledger.directory,
                    repository=runtime.settings.app_repository(),
                    targets=runtime.settings.handoff_targets,
                )
                if bundle is not None:
                    info["bundle"] = bundle
            return info

        def _json_from(self, read: Callable[[], Any], unavailable: str) -> None:
            try:
                payload = read()
            except Exception:
                self._json(503, {"error": unavailable})
                return
            self._json(200, payload)

        def do_POST(self) -> None:
            path = urlsplit(self.path).path
            if connections is None or path not in WRITE_PATHS:
                self._refuse()
                return
            # Read the bounded body first so an early refusal leaves the
            # keep-alive connection in a clean state.
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if length < 0 or length > MAX_BODY:
                self.close_connection = True
                self._json(413, {"error": "request body too large"})
                return
            raw = self.rfile.read(length) if length else b""
            host = self.headers.get("Host")
            origin = (self.headers.get("Origin") or "").lower()
            if not host_allowed(host, bind_host, self.server.server_address[1]) or (
                origin != f"http://{host}".lower()
            ):
                self._json(403, {"error": "write refused: unexpected Host or Origin"})
                return
            if admin_token is not None:
                supplied = self.headers.get("Authorization") or ""
                expected = f"Bearer {admin_token}"
                if not secrets.compare_digest(
                    supplied.encode("utf-8", "replace"), expected.encode("utf-8")
                ):
                    self._json(
                        401,
                        {"error": "admin token required"},
                        extra={"WWW-Authenticate": "Bearer"},
                    )
                    return
            if not (self.headers.get("Content-Type") or "").startswith(
                "application/json"
            ):
                self._json(415, {"error": "send application/json"})
                return
            try:
                body = json.loads(raw or b"{}")
            except (ValueError, RecursionError, MemoryError):
                # Malformed, undecodable or too deeply nested: a 400, not a
                # dead request thread.
                body = None
            if not isinstance(body, dict):
                self._json(400, {"error": "body must be a JSON object"})
                return
            status, payload = connections.handle(path, body)
            self._json(status, payload)

        def _refuse(self) -> None:
            self._send(
                405,
                "application/json; charset=utf-8",
                b'{"error": "the session viewer is read-only"}',
                allow="GET",
            )

        do_PUT = _refuse
        do_DELETE = _refuse
        do_PATCH = _refuse
        do_HEAD = _refuse
        do_OPTIONS = _refuse

        def _json(
            self, status: int, payload: Any, extra: dict[str, str] | None = None
        ) -> None:
            self._send(
                status,
                "application/json; charset=utf-8",
                json.dumps(payload).encode("utf-8"),
                extra=extra,
            )

        def _send(
            self,
            status: int,
            content_type: str,
            body: bytes,
            allow: str | None = None,
            extra: dict[str, str] | None = None,
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            if allow is not None:
                self.send_header("Allow", allow)
            for name, value in (extra or {}).items():
                self.send_header(name, value)
            if content_type.startswith("text/html"):
                self.send_header(
                    "Content-Security-Policy",
                    "default-src 'none'; script-src 'unsafe-inline'; "
                    "style-src 'unsafe-inline'; connect-src 'self'; "
                    "img-src 'self' data:; base-uri 'none'; form-action 'none'; "
                    "frame-ancestors 'none'",
                )
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            # Quiet: request lines must not clutter the demo output or logs.
            pass

    return ViewerHandler


class _QuietHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request: Any, client_address: Any) -> None:
        # The default prints the full traceback, which could carry request or
        # upstream text, to stderr. Report a fixed line instead.
        sys.stderr.write("karto-viewer: a request failed\n")


class ViewerServer:
    """The viewer HTTP server on a daemon thread; ``stop()`` is idempotent.

    With an editable ``connections`` backend on a non-loopback host, every
    write needs the admin token, generated here and printed once by serve.
    """

    def __init__(
        self,
        runtime: Any,
        host: str = "127.0.0.1",
        port: int = 8765,
        *,
        connections: Any = None,
    ) -> None:
        self.reader = SnapshotReader(runtime)
        self.admin_token: str | None = None
        if connections is not None:
            connections.reader = self.reader
            if connections.editable and not is_loopback(host):
                self.admin_token = secrets.token_urlsafe(32)
        self.httpd = _QuietHTTPServer(
            (host, port),
            _make_handler(self.reader, connections, host, self.admin_token),
        )
        self.httpd.daemon_threads = True
        self._thread = threading.Thread(
            target=self.httpd.serve_forever, name="karto-viewer", daemon=True
        )
        self._stopped = False

    @property
    def address(self) -> tuple[str, int]:
        host, port = self.httpd.server_address[:2]
        return host, port

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        started = self._thread.ident is not None
        if started:
            self.httpd.shutdown()
        self.httpd.server_close()
        if started:
            self._thread.join(timeout=5)


def start_viewer(
    runtime: Any,
    *,
    host: str = "127.0.0.1",
    port: int | None = None,
    connections: Any = None,
    owner_loop: asyncio.AbstractEventLoop | None = None,
) -> ViewerServer | None:
    ports = (
        [*range(DEFAULT_VIEWER_PORT, DEFAULT_VIEWER_PORT + 11), 0]
        if port is None
        else [port]
    )
    for candidate in ports:
        viewer = None
        try:
            viewer = ViewerServer(
                runtime, host=host, port=candidate, connections=connections
            )
            if owner_loop is not None:
                viewer.reader.attach_loop(owner_loop)
            viewer.start()
            return viewer
        except Exception as exc:
            if viewer is not None:
                with suppress(Exception):
                    viewer.stop()
            if (
                viewer is None
                and port is None
                and candidate != 0
                and isinstance(exc, OSError)
                and exc.errno == errno.EADDRINUSE
            ):
                continue
            detail = type(exc).__name__
            if isinstance(exc, OSError) and exc.errno is not None:
                detail += f": {os.strerror(exc.errno)}"
            print(
                f"Warning: session viewer could not start on port {candidate} "
                f"({detail}); continuing without viewer",
                file=sys.stderr,
                flush=True,
            )
            return None
    return None


def viewer_url(host: str, port: int) -> str:
    display = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
    return f"http://{display}:{port}/"