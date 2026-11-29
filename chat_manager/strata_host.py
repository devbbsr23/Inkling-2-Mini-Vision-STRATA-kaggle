"""strata_host.py - serves the backed-up STRATA web UI from Windows (under /strata/) and relays its API calls to the gateway.

* Static: the verbatim copy in strata_ui/web/ (only chatstore.js is replaced by the SQLite-backed adapter).
* API relay: a STRICT allowlist of the routes the UI really uses (method + exact path). Anything else is refused with 404/405,
  nothing is proxied "as is". Server-side admin writes (config / settings POST) are blocked unless --allow-admin-writes is given.
* SSE: the answer of v1/chat/completions is passed through line by line and flushed at once; when the browser goes away the
  upstream connection is closed (as it is when the browser talks to the server directly).
* Credentials: the browser's own Authorization header (testing phase) is forwarded untouched. When the browser sent none, the
  server-side key of the approved Phase 4 mechanism is added. A key is never written to a response, a log line or an error text,
  and the session cookie is never forwarded upstream.
* Login: everything except the small login page needs the Phase 4 session; state-changing calls also need the CSRF token (the
  adapter adds it to the page's own fetch calls).
"""
from __future__ import annotations

import http.client
import json
import logging
import re
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

log = logging.getLogger("chat_manager.strata")

UI_DIR = Path(__file__).resolve().parent / "strata_ui"
LOGIN_DIR = Path(__file__).resolve().parent / "strata_login"
PREFIX = "/strata"
PAGE_CSP = "frame-src 'none'; frame-ancestors 'none'"       # the original page's policy (+ never framed)
MAX_REQ_BYTES = 32 * 1024 * 1024
MAX_RESP_BYTES = 64 * 1024 * 1024
MIME = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8",
        ".svg": "image/svg+xml", ".json": "application/json; charset=utf-8", ".woff2": "font/woff2", ".txt": "text/plain; charset=utf-8"}
_SAFE_QUERY = re.compile(r"^[A-Za-z0-9=&_.\-]{0,100}$")
_FILE_ROUTE = re.compile(r"^v1/images/files/[A-Za-z0-9._-]{1,100}$")

# (method, route) -> kind. kind: "read" | "chat" | "control" | "admin".  ("route" is the path under /strata/, no query)
ALLOW = {
    ("GET", "health"): "read", ("GET", "metrics"): "read", ("GET", "mcp"): "read", ("GET", "config"): "read",
    ("GET", "settings"): "read", ("GET", "api/expert-heat"): "read",
    ("POST", "v1/chat/completions"): "chat",
    ("POST", "load"): "control", ("POST", "unload"): "control",
    ("POST", "config"): "admin", ("POST", "settings"): "admin",
}



def _gateway_trace_events(line: bytes) -> bytes:
    """The web-tool gateway reports the tools it ran in ONE final `gateway` chunk; the STRATA page only draws tool cards from
    `strata_mcp` events. Before that chunk goes by, add the equivalent call/result events (the original chunk is still forwarded
    unchanged) so the page shows - and the SQLite store keeps - the tool trace. The gateway trace carries no result text: say so."""
    try:
        calls = (json.loads(line[5:].strip()).get("gateway") or {}).get("tool_calls") or []
    except (ValueError, AttributeError):
        return b""
    out = []
    for n, t in enumerate(calls if isinstance(calls, list) else []):
        if not isinstance(t, dict):
            continue
        tid = f"gw-{n + 1}"
        name = str(t.get("name") or "tool")
        ok = t.get("ok") is True
        for ev in ({"event": "call", "id": tid, "name": name, "server": "gateway", "tool": name, "arguments": t.get("args") or {}, "round": n + 1},
                   {"event": "result", "id": tid, "ok": ok, "ms": t.get("ms"), "chars": t.get("chars"), "truncated": False, "images": [],
                    "text": "(the gateway reports this call but not its output)" if ok else str(t.get("error") or "the tool call failed")[:300]}):
            out.append(b"data: " + json.dumps({"object": "chat.completion.chunk", "strata_mcp": ev}).encode() + b"\n\n")
    return b"".join(out)

class StrataHost:
    def __init__(self, upstream, *, ui_dir: Path = UI_DIR, login_dir: Path = LOGIN_DIR, allow_admin_writes: bool = False):
        self.up = upstream                      # upstream.GatewayClient (host, port, keys, timeouts)
        self.ui_dir = Path(ui_dir)
        self.login_dir = Path(login_dir)
        self.allow_admin_writes = allow_admin_writes

    # ------------------------------------------------------------------ entry point
    def handle(self, h, method: str, path: str, query: str, session) -> None:
        """h is the request handler (server.Handler). session is None when not logged in."""
        rest = path[len(PREFIX):]
        if rest in ("", "/"):
            if rest == "":
                return self._redirect(h, PREFIX + "/")
            if method != "GET":
                return self._json_err(h, 405, "method not allowed")
            return self._page(h, session)
        if rest in ("/_login.js", "/_login.css") and method == "GET":
            return self._file(h, self.login_dir / rest[2:], cache=True)
        if session is None:
            return self._json_err(h, 401, "Please log in.")
        route = rest.lstrip("/")
        if route.startswith("web/"):
            if method != "GET":
                return self._json_err(h, 405, "method not allowed")
            return self._static(h, route[4:])
        return self._relay(h, method, route, query, session)

    # ------------------------------------------------------------------ pages / static
    def _page(self, h, session) -> None:
        if session is None:
            return self._file(h, self.login_dir / "login.html")
        self._file(h, self.ui_dir / "web" / "index.html", csp=PAGE_CSP)

    def _static(self, h, name: str) -> None:
        if not name or "\\" in name or ".." in name.split("/") or name.startswith("/") or "\x00" in name:
            return self._json_err(h, 404, "not found")
        base = (self.ui_dir / "web").resolve()
        f = (base / name).resolve()
        if base not in f.parents or not f.is_file() or f.suffix not in MIME:
            return self._json_err(h, 404, "not found")
        self._file(h, f)

    def _file(self, h, f: Path, csp: Optional[str] = None, cache: bool = False) -> None:
        if not f.is_file():
            return self._json_err(h, 404, "ui file missing")
        body = f.read_bytes()
        h.send_response(200)
        h.send_header("Content-Type", MIME.get(f.suffix, "application/octet-stream"))
        h.send_header("Content-Length", str(len(body)))
        h.send_header("Cache-Control", "no-cache")
        h.send_header("X-Content-Type-Options", "nosniff")
        h.send_header("Referrer-Policy", "no-referrer")
        h.send_header("X-Frame-Options", "DENY")
        if csp:
            h.send_header("Content-Security-Policy", csp)
        elif f.suffix == ".html":
            h.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'")
        h.end_headers()
        h.wfile.write(body)

    def _redirect(self, h, where: str) -> None:
        h.send_response(308)
        h.send_header("Location", where)
        h.send_header("Content-Length", "0")
        h.end_headers()

    def _json_err(self, h, status: int, message: str) -> None:
        h._json(status, {"error": {"message": message, "type": "strata_host"}})

    # ------------------------------------------------------------------ API relay
    def _relay(self, h, method: str, route: str, query: str, session) -> None:
        kind = ALLOW.get((method, route))
        if kind is None and method == "GET" and _FILE_ROUTE.match(route):
            kind = "read"
        if kind is None:
            known = any(r == route for (_m, r) in ALLOW)
            return self._json_err(h, 405 if known else 404, "this route is not available through the Chat Manager")
        if query and not _SAFE_QUERY.match(query):
            return self._json_err(h, 400, "bad query")
        if kind == "admin" and not self.allow_admin_writes:
            return self._json_err(h, 403, "Changing the server's run config / shared settings is switched off in the Chat Manager "
                                          "(start it with --allow-admin-writes to allow it).")
        body = None
        if method == "POST":
            if h._csrf_ok(session) is False:
                return self._json_err(h, 403, "missing or wrong CSRF token; reload the page")
            ct = (h.headers.get("Content-Type") or "").lower()
            if "application/json" not in ct:
                return self._json_err(h, 415, "Content-Type must be application/json")
            try:
                n = int(h.headers.get("Content-Length") or "")
            except ValueError:
                return self._json_err(h, 411, "Content-Length is required")
            if n < 0 or n > MAX_REQ_BYTES:
                return self._json_err(h, 413, "request body too large")
            body = h.rfile.read(n)
        target = "/" + route + (("?" + query) if query else "")
        self._forward(h, method, target, body, stream=(kind == "chat"))

    def _auth_header(self, h) -> tuple:
        """(header value or None, injected?) - the browser's own header wins; otherwise the server-side key (never shown)."""
        given = h.headers.get("Authorization")
        if given:
            return given, False
        keys = self.up.keys
        try:
            if keys is not None and keys.ensure():
                return "Bearer " + keys.get(), True
        except Exception:      # noqa: BLE001 - never leak details; the upstream will answer 401 and the UI says "key needed"
            pass
        return None, False

    def _open(self, method: str, target: str, body: Optional[bytes], auth: Optional[str], timeout: float):
        conn = http.client.HTTPConnection(self.up.host, self.up.port, timeout=self.up.connect_timeout)
        hdrs = {"Accept": "*/*"}
        if body is not None:
            hdrs["Content-Type"] = "application/json"
        if auth:
            hdrs["Authorization"] = auth
        conn.request(method, target, body, hdrs)
        if conn.sock is not None:
            conn.sock.settimeout(timeout)
        return conn, conn.getresponse()

    def _forward(self, h, method: str, target: str, body: Optional[bytes], *, stream: bool) -> None:
        auth, injected = self._auth_header(h)
        timeout = self.up.read_timeout if stream else 120.0
        conn = None
        try:
            try:
                conn, resp = self._open(method, target, body, auth, timeout)
                if resp.status == 401 and injected:                 # a new Kaggle session: fetch a fresh key and try once more
                    conn.close()
                    self.up.keys.invalidate()
                    auth, injected = self._auth_header(h)
                    conn, resp = self._open(method, target, body, auth, timeout)
            except (OSError, http.client.HTTPException):
                if conn is not None:
                    conn.close()
                return self._json_err(h, 502, "STRATA server not reachable through the gateway (is the SSH forward up?)")
            ctype = resp.getheader("Content-Type") or "application/octet-stream"
            if resp.status == 200 and "text/event-stream" in ctype:
                return self._sse(h, resp)
            data = resp.read(MAX_RESP_BYTES + 1)
            if len(data) > MAX_RESP_BYTES:
                return self._json_err(h, 502, "upstream response too large")
            h.send_response(resp.status)
            h.send_header("Content-Type", ctype)
            h.send_header("Content-Length", str(len(data)))
            h.send_header("Cache-Control", "no-store")
            h.send_header("X-Content-Type-Options", "nosniff")
            h.end_headers()
            h.wfile.write(data)
        finally:
            if conn is not None:
                conn.close()

    def _sse(self, h, resp) -> None:
        h.send_response(200)
        h.send_header("Content-Type", "text/event-stream; charset=utf-8")
        h.send_header("Cache-Control", "no-cache, no-transform")
        h.send_header("X-Accel-Buffering", "no")
        h.send_header("X-Content-Type-Options", "nosniff")
        h.send_header("Connection", "close")
        h.close_connection = True
        h.end_headers()
        h.wfile.flush()
        err = None
        while True:
            try:
                line = resp.readline(1 << 20)
            except (OSError, http.client.HTTPException) as exc:          # the upstream stalled (timeout) or dropped mid-answer
                err = "the STRATA server stopped answering mid-stream" if not isinstance(exc, TimeoutError) and "timed out" not in str(exc) \
                    else "the STRATA server did not answer in time (the answer above is incomplete)"
                break
            if not line:
                break
            try:
                if b'"gateway"' in line and line.startswith(b"data:"):
                    h.wfile.write(_gateway_trace_events(line))
                h.wfile.write(line)
                h.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                log.info("browser left the stream; closing the upstream connection")
                return                                                     # _forward closes the upstream connection
        if err:
            try:        # the page reads {"error": {...}} events and shows them; without this the answer would just look finished
                h.wfile.write(b'data: {"error": {"message": "' + err.encode() + b'"}}\n\n')
                h.wfile.flush()
            except OSError:
                pass
