"""server.py - local chat backend (Phase 3) with password login (Phase 4), stdlib only, bound to 127.0.0.1.

Browser -> this server -> SQLite (db.ChatDB, the Phase 2.1 implementation) -> gateway on 127.0.0.1:18090 (SSH forward) -> STRATA.

* The database is the source of truth. A user message is persisted BEFORE the model is called; the assistant message
  is persisted as 'streaming' first and completed atomically (content + status + turn) when the answer arrives.
* Sending is asynchronous: POST returns 202 at once, a worker thread calls the gateway, the browser polls.
* Phase 4: every /api/ endpoint except /api/auth/status and /api/auth/login needs a valid session cookie (HttpOnly,
  SameSite=Strict); state-changing requests also need the session's X-CSRF-Token. Host/Origin are still checked first and JSON
  is required, so a web page open in the same browser cannot drive the local API. The server will not start without a password.
* The API key never reaches this module's responses, logs or the browser (see upstream.py).
"""
from __future__ import annotations

import argparse
import json
import logging
import mimetypes
import re
import socket
import sys
import hmac
import threading
import time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, urlsplit

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))

import db as dbmod  # noqa: E402
from auth import AUTH_FILE, MAX_PASSWORD_LEN, ABSOLUTE_TIMEOUT_S, AuthConfigError, AuthError, AuthManager, PasswordStore  # noqa: E402
from db import ChatDB  # noqa: E402
from ui_store import UiStore, UiStoreError  # noqa: E402
import strata_host  # noqa: E402
from upstream import DEFAULT_GATEWAY, NOTE_FILE_DEFAULT, GatewayClient, NoteKeyProvider, UpstreamError  # noqa: E402

log = logging.getLogger("chat_manager.server")

HOST = "127.0.0.1"          # fixed: this service is never exposed beyond the local machine
DEFAULT_PORT = 18100
WEB_DIR = Path(__file__).resolve().parent / "web"
STATIC_FILES = {"/": "index.html", "/index.html": "index.html", "/static/app.js": "app.js", "/static/style.css": "style.css"}
DEFAULT_TITLE = "New conversation"
DEFAULT_MAX_TOKENS = 8192        # used when a conversation's settings do not set max_tokens
MAX_BODY_BYTES = 4 * 1024 * 1024
MAX_UI_BODY_BYTES = 32 * 1024 * 1024      # a STRATA-UI chat record can carry image previews
MAX_CONTENT_CHARS = 1_000_000
CHARS_PER_TOKEN = 3.0            # deliberately conservative estimate; the real tokenizer is not available here
TOOLS_DISABLE_CHARS = 330_000    # the gateway silently disables tools above this many context characters
STATUS_TTL = 5.0
COOKIE_NAME = "strata_session"
CSRF_HEADER = "X-CSRF-Token"


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code = status, code


def _validate_settings(settings) -> dict:
    if settings is None:
        return {}
    if not isinstance(settings, dict):
        raise ApiError(400, "bad_request", "settings must be an object")
    out: dict = {}
    for k, v in settings.items():
        if k == "temperature" and isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v <= 2:
            out[k] = v
        elif k == "top_p" and isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v <= 1:
            out[k] = v
        elif k == "max_tokens" and isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= 131064:
            out[k] = v
        elif k == "reasoning_effort" and v in ("none", "low", "medium", "high"):
            out[k] = v
        elif k == "model" and isinstance(v, str) and 0 < len(v) <= 100:
            out[k] = v
        else:
            raise ApiError(400, "bad_request", f"unsupported or invalid setting: {k}")
    return out


class ChatService:
    """All chat logic, independent of HTTP so it can be tested directly."""

    def __init__(self, db: ChatDB, upstream: GatewayClient):
        self.db, self.upstream = db, upstream
        self.ui_store = UiStore(db)
        self._lock = threading.Lock()
        self._inflight: dict = {}      # conversation_id -> turn_id
        self._workers: list = []
        self._status_cache: Optional[tuple] = None

    # ---------- status ----------
    def status(self) -> dict:
        now = time.monotonic()
        with self._lock:
            cached = self._status_cache
        if cached and now - cached[0] < STATUS_TTL:
            up = cached[1]
        else:
            up = self.upstream.health()
            with self._lock:
                self._status_cache = (now, up)
        return {"database": {"ok": True, "schema_version": self.db.schema_version()}, "upstream": up, "port": None}

    def _max_context(self) -> int:
        up = (self._status_cache or (0, {}))[1]
        mc = up.get("max_context") if isinstance(up, dict) else None
        return int(mc) if isinstance(mc, int) and mc > 0 else 131072

    # ---------- context ----------
    def build_context(self, conversation_id: str) -> tuple:
        """The model context, built only from the database: the conversation's system prompt, then every COMPLETE
        message in sequence order. interrupted / failed / streaming assistant messages stay in the database but are
        left out of the context. Nothing is truncated."""
        conv = self.db.get_conversation(conversation_id)
        msgs = []
        if (conv.get("system_prompt") or "").strip():
            msgs.append({"role": "system", "content": conv["system_prompt"]})
        for m in self.db.get_messages(conversation_id, statuses=["complete"]):
            if m["role"] in ("user", "assistant", "system"):
                msgs.append({"role": m["role"], "content": m["content"]})
        return conv, msgs, sum(len(m["content"]) for m in msgs)

    def _check_size(self, chars: int, settings: dict) -> None:
        max_tokens = int(settings.get("max_tokens") or DEFAULT_MAX_TOKENS)
        est = int(chars / CHARS_PER_TOKEN) + max_tokens
        limit = self._max_context()
        if est > limit:
            raise ApiError(413, "context_too_long",
                           f"This conversation is about {int(chars / CHARS_PER_TOKEN):,} tokens (estimated) and the reply budget is "
                           f"{max_tokens:,}, which exceeds the model's {limit:,}-token context. Nothing was sent and nothing was removed. "
                           "Start a new conversation, or lower max_tokens in the conversation settings.")

    # ---------- conversations ----------
    def create_conversation(self, title=None, system_prompt="", settings=None) -> dict:
        title = DEFAULT_TITLE if title is None or not str(title).strip() else str(title).strip()
        if len(title) > 200:
            raise ApiError(400, "bad_request", "title is too long (max 200 characters)")
        if not isinstance(system_prompt, str) or len(system_prompt) > 50_000:
            raise ApiError(400, "bad_request", "system_prompt must be text of at most 50,000 characters")
        return self.db.create_conversation(title=title, system_prompt=system_prompt, settings=_validate_settings(settings))

    def rename(self, conversation_id: str, title) -> dict:
        if not isinstance(title, str) or not title.strip() or len(title.strip()) > 200:
            raise ApiError(400, "bad_request", "title must be 1-200 characters")
        return self.db.rename_conversation(conversation_id, title.strip())

    def messages(self, conversation_id: str) -> dict:
        conv = self.db.get_conversation(conversation_id)
        msgs = self.db.get_messages(conversation_id)
        turns, last_tid = {}, None
        for m in msgs:
            if m["turn_id"]:
                last_tid = m["turn_id"]
        for m in msgs:
            tid = m["turn_id"]
            if tid and tid not in turns and (m["status"] != "complete" or tid == last_tid):
                t = self.db.get_turn(tid)
                turns[tid] = {"state": t["state"], "error": t["error"], "client_request_id": t["client_request_id"],
                              "finish_reason": (t["usage"] or {}).get("finish_reason"),
                              "tool_calls": ((t["usage"] or {}).get("gateway") or {}).get("tool_calls"),
                              "limit_note": ((t["usage"] or {}).get("gateway") or {}).get("limit_note")}
        out = [{k: m[k] for k in ("message_id", "sequence_number", "role", "content", "reasoning", "status", "created_at", "model", "turn_id")}
               for m in msgs]
        with self._lock:
            busy = conversation_id in self._inflight
        return {"conversation": conv, "messages": out, "turns": turns, "busy": busy}

    def turn(self, turn_id: str) -> dict:
        t = self.db.get_turn(turn_id)
        msgs = [m for m in self.db.get_messages(t["conversation_id"]) if m["turn_id"] == turn_id]
        return {"turn": {"turn_id": turn_id, "state": t["state"], "error": t["error"]},
                "messages": [{k: m[k] for k in ("message_id", "sequence_number", "role", "content", "status")} for m in msgs]}

    # ---------- sending ----------
    def submit(self, conversation_id: str, content, client_request_id) -> tuple:
        """Returns (http_status, body). 202 = accepted / still running, 200 = already complete."""
        if not isinstance(content, str) or not content.strip():
            raise ApiError(400, "bad_request", "message content must be non-empty text")
        if len(content) > MAX_CONTENT_CHARS:
            raise ApiError(413, "too_large", f"message is too long (max {MAX_CONTENT_CHARS:,} characters)")
        if not isinstance(client_request_id, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{8,100}", client_request_id):
            raise ApiError(400, "bad_request", "client_request_id must be 8-100 characters (letters, digits, . _ : -)")
        with self._lock:
            running = self._inflight.get(conversation_id)
            existing = self.db.get_turn_by_request(conversation_id, client_request_id)
            if running and (existing is None or existing["turn_id"] != running):
                raise ApiError(409, "busy", "this conversation is still waiting for the model's previous answer")
            conv = self.db.get_conversation(conversation_id)
            settings = conv.get("settings") or {}
            is_first = False
            if existing is None:
                # pre-check BEFORE anything is stored: a too-long conversation must not gain a user message it can never answer
                _, _, chars = self.build_context(conversation_id)
                self._check_size(chars + len(content), settings)
                is_first = not self.db.get_messages(conversation_id, limit=1)
            res = self.db.start_turn(conversation_id, client_request_id, content)   # RequestConflictError / Archived / NotFound propagate
            turn, user_m, asst_m = res["turn"], res["user_message"], res["assistant_message"]
            body = {"turn_id": turn["turn_id"], "user_message_id": user_m["message_id"], "assistant_message_id": asst_m["message_id"]}
            if not res["created"]:
                if turn["state"] == "complete":
                    return 200, {**body, "state": "complete"}
                if running == turn["turn_id"] or turn["state"] == "streaming":
                    return 202, {**body, "state": "streaming"}
                # failed / interrupted: retry the SAME turn (no duplicate user message)
                self.db.update_turn(turn["turn_id"], state="streaming")
                self.db.set_message_status(asst_m["message_id"], "streaming")
            elif is_first and conv.get("title") in ("", DEFAULT_TITLE):
                self.db.rename_conversation(conversation_id, " ".join(content.split())[:60])
            self._inflight[conversation_id] = turn["turn_id"]
            w = threading.Thread(target=self._run, args=(conversation_id, turn["turn_id"], asst_m["message_id"]), name=f"worker-{turn['turn_id'][:8]}", daemon=True)
            self._workers = [t for t in self._workers if t.is_alive()] + [w]
            w.start()
        return 202, {**body, "state": "streaming"}

    def _run(self, conversation_id: str, turn_id: str, asst_mid: str) -> None:
        try:
            try:
                conv, msgs, chars = self.build_context(conversation_id)
                settings = dict(conv.get("settings") or {})
                self._check_size(chars, settings)
                settings.setdefault("max_tokens", DEFAULT_MAX_TOKENS)
                res = self.upstream.chat(msgs, settings)
                usage_turn = {"usage": res["usage"], "finish_reason": res["finish_reason"], "gateway": res["gateway"], "model": res["model"],
                              "context_chars": chars, "tools_may_be_disabled": chars > TOOLS_DISABLE_CHARS}
                with self.db.transaction():     # one atomic commit: answer + status + turn
                    self.db.append_to_message(asst_mid, res["content"], res["reasoning"])
                    self.db.set_message_status(asst_mid, "complete", usage=res["usage"], model=res["model"])
                    self.db.update_turn(turn_id, state="complete", usage=usage_turn)
            except ApiError as exc:
                self._fail(turn_id, asst_mid, str(exc))
            except UpstreamError as exc:
                self._fail(turn_id, asst_mid, str(exc))
            except Exception as exc:    # never lose the turn state, never log content
                log.error("worker failed for turn %s: %s", turn_id[:8], type(exc).__name__)
                self._fail(turn_id, asst_mid, f"internal error ({type(exc).__name__}); the message is saved, you can retry")
        finally:
            with self._lock:
                if self._inflight.get(conversation_id) == turn_id:
                    del self._inflight[conversation_id]
            self.db.release_connection()

    def _fail(self, turn_id: str, asst_mid: str, message: str) -> None:
        try:
            with self.db.transaction():
                self.db.set_message_status(asst_mid, "failed")
                self.db.update_turn(turn_id, state="failed", error=message[:500])
        except Exception as exc:
            log.error("could not record failure for turn %s: %s (startup will mark it interrupted)", turn_id[:8], type(exc).__name__)

    def wait_idle(self, timeout: float = 5.0) -> bool:
        end = time.monotonic() + timeout
        for t in list(self._workers):
            t.join(max(0.0, end - time.monotonic()))
        return not any(t.is_alive() for t in self._workers)


class Handler(BaseHTTPRequestHandler):
    server_version = "ChatManager/3"
    protocol_version = "HTTP/1.1"
    service: ChatService = None      # set by make_server
    auth: AuthManager = None         # set by make_server
    allowed_hosts: frozenset = frozenset()

    def log_message(self, fmt, *args):   # path only, never the query string or bodies
        log.info("%s %s", self.command, urlsplit(self.path).path)

    # ---- helpers ----
    def _send(self, status: int, body: bytes, ctype: str, extra: Optional[dict] = None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, obj, extra: Optional[dict] = None):
        self._send(status, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8", extra)

    def _error(self, status: int, code: str, message: str, extra: Optional[dict] = None):
        self._json(status, {"error": {"code": code, "message": message}}, extra)

    def _token(self) -> Optional[str]:
        raw = self.headers.get("Cookie")
        if not raw or len(raw) > 4096:
            return None
        try:
            c = SimpleCookie()
            c.load(raw)
        except Exception:
            return None
        m = c.get(COOKIE_NAME)
        return m.value if m else None

    @staticmethod
    def _cookie(value: str, max_age: int) -> dict:
        return {"Set-Cookie": f"{COOKIE_NAME}={value}; Path=/; HttpOnly; SameSite=Strict; Max-Age={max_age}"}

    def _guard(self) -> bool:
        host = (self.headers.get("Host") or "").lower()
        if host not in self.allowed_hosts:
            self._error(403, "forbidden_host", "this service only answers on 127.0.0.1 / localhost")
            return False
        origin = self.headers.get("Origin")
        if origin is not None and origin.lower() not in {f"http://{h}" for h in self.allowed_hosts}:
            self._error(403, "forbidden_origin", "cross-site requests are refused")
            return False
        return True

    def _csrf_ok(self, sess) -> bool:
        return hmac.compare_digest((self.headers.get(CSRF_HEADER) or "").encode(), sess.csrf.encode())

    def _body(self, limit: int = None) -> dict:
        if "application/json" not in (self.headers.get("Content-Type") or "").lower():
            raise ApiError(415, "unsupported_media_type", "Content-Type must be application/json")
        try:
            n = int(self.headers.get("Content-Length") or "")
        except ValueError:
            raise ApiError(411, "length_required", "Content-Length is required") from None
        if n < 0 or n > (limit or MAX_BODY_BYTES):
            raise ApiError(413, "too_large", "request body too large")
        try:
            obj = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError):
            raise ApiError(400, "bad_json", "request body is not valid JSON") from None
        if not isinstance(obj, dict):
            raise ApiError(400, "bad_json", "request body must be a JSON object")
        return obj

    # ---- dispatch ----
    def do_GET(self): self._dispatch("GET")
    def do_POST(self): self._dispatch("POST")
    def do_PATCH(self): self._dispatch("PATCH")
    def do_PUT(self): self._dispatch("PUT")
    def do_DELETE(self): self._dispatch("DELETE")
    def do_OPTIONS(self): self._dispatch("OPTIONS")

    def _dispatch(self, method: str):
        db = self.service.db
        try:
            if not self._guard():
                return
            u = urlsplit(self.path)
            path, q = u.path, parse_qs(u.query)
            if method == "GET" and path in STATIC_FILES:
                f = WEB_DIR / STATIC_FILES[path]
                if not f.is_file():
                    return self._error(404, "not_found", "ui file missing")
                return self._send(200, f.read_bytes(), (mimetypes.guess_type(f.name)[0] or "text/plain") + "; charset=utf-8")
            if path == strata_host.PREFIX or path.startswith(strata_host.PREFIX + "/"):
                return self.strata.handle(self, method, path, u.query, self.auth.authenticate(self._token()))
            if not path.startswith("/api/"):
                return self._error(404, "not_found", "not found")
            # ---- authentication (Phase 4): everything below /api/ needs a session, except these two ----
            token = self._token()
            if path == "/api/auth/status" and method == "GET":
                sess = self.auth.authenticate(token)
                return self._json(200, {"configured": self.auth.configured(), "authenticated": sess is not None, "csrf": sess.csrf if sess else None})
            if path == "/api/auth/login" and method == "POST":
                b = self._body()
                pw = b.get("password")
                if not isinstance(pw, str) or not 1 <= len(pw) <= MAX_PASSWORD_LEN:
                    raise ApiError(400, "bad_request", f"password must be text of 1-{MAX_PASSWORD_LEN} characters")
                try:
                    new_token, sess = self.auth.login(pw)
                except AuthError as exc:
                    return self._error(exc.status, exc.code, str(exc), {"Retry-After": str(exc.retry_after)} if exc.retry_after else None)
                return self._json(200, {"authenticated": True, "csrf": sess.csrf}, self._cookie(new_token, int(ABSOLUTE_TIMEOUT_S)))
            sess = self.auth.authenticate(token)
            if sess is None:
                return self._error(401, "auth_required", "Please log in.")
            if method not in ("GET", "HEAD") and not hmac.compare_digest((self.headers.get(CSRF_HEADER) or "").encode(), sess.csrf.encode()):
                return self._error(403, "csrf", "missing or wrong CSRF token; reload the page")
            if path == "/api/auth/logout" and method == "POST":
                self.auth.logout(token)
                return self._json(200, {"authenticated": False}, self._cookie("", 0))
            self._api(method, path, q)
        except ApiError as exc:
            self._error(exc.status, exc.code, str(exc))
        except UiStoreError as exc:
            self._error(exc.status, exc.code, str(exc))
        except dbmod.NotFoundError as exc:
            self._error(404, "not_found", str(exc))
        except (dbmod.ArchivedConversationError, dbmod.RequestConflictError) as exc:
            self._error(409, "conflict", str(exc))
        except ValueError as exc:
            self._error(400, "bad_request", str(exc))
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:
            log.error("unhandled %s on %s: %s", method, urlsplit(self.path).path, type(exc).__name__)
            try:
                self._error(500, "internal", "internal error")
            except Exception:
                pass
        finally:
            db.release_connection()

    def _api(self, method: str, path: str, q: dict):
        s = self.service
        if path == "/api/status" and method == "GET":
            st = s.status()
            st["port"] = self.server.server_address[1]
            return self._json(200, st)
        if path == "/api/conversations":
            if method == "GET":
                convs = s.db.list_conversations(limit=500)
                return self._json(200, {"conversations": [{k: c[k] for k in ("conversation_id", "title", "last_message_at", "created_at", "message_count", "pinned")} for c in convs]})
            if method == "POST":
                b = self._body()
                return self._json(201, {"conversation": s.create_conversation(b.get("title"), b.get("system_prompt", ""), b.get("settings"))})
        if path == "/api/search" and method == "GET":
            term = (q.get("q") or [""])[0].strip()
            if not term or len(term) > 200:
                raise ApiError(400, "bad_request", "q must be 1-200 characters")
            hits = s.db.search_messages(term, limit=30)
            return self._json(200, {"results": [{k: h[k] for k in ("message_id", "conversation_id", "conversation_title", "sequence_number", "role", "snippet")} for h in hits]})
        if path.startswith("/api/ui/"):
            return self._ui_api(method, path, q)
        m = re.fullmatch(r"/api/conversations/([0-9a-fA-F-]{8,64})", path)
        if m:
            if method == "GET":
                return self._json(200, {"conversation": s.db.get_conversation(m.group(1))})
            if method == "PATCH":
                b = self._body()
                return self._json(200, {"conversation": s.rename(m.group(1), b.get("title"))})
        m = re.fullmatch(r"/api/conversations/([0-9a-fA-F-]{8,64})/messages", path)
        if m:
            if method == "GET":
                return self._json(200, s.messages(m.group(1)))
            if method == "POST":
                b = self._body()
                status, body = s.submit(m.group(1), b.get("content"), b.get("client_request_id"))
                return self._json(status, body)
        m = re.fullmatch(r"/api/turns/([0-9a-fA-F-]{8,64})", path)
        if m and method == "GET":
            return self._json(200, s.turn(m.group(1)))
        raise ApiError(405 if path.startswith("/api/") else 404, "not_found", "unknown endpoint or method")


def _ui_api_method(self, method: str, path: str, q: dict):
    """Storage API for the STRATA web UI (Stage 1): chats are stored in / read from the Windows SQLite database. Authenticated
    and CSRF-checked by _dispatch like every other /api route."""
    u = self.service.ui_store
    if path == "/api/ui/chats" and method == "GET":
        return self._json(200, u.list_chats(archived=(q.get("archived") or ["0"])[0] == "1"))
    if path == "/api/ui/search" and method == "GET":
        term = (q.get("q") or [""])[0].strip()
        if not term or len(term) > 200:
            raise ApiError(400, "bad_request", "q must be 1-200 characters")
        return self._json(200, u.search(term))
    m = re.fullmatch(r"/api/ui/chats/([A-Za-z0-9_-]{1,64})", path)
    if m:
        if method == "GET":
            return self._json(200, u.get_chat(m.group(1)))
        if method == "PUT":
            return self._json(200, u.save_chat(m.group(1), self._body(MAX_UI_BODY_BYTES)))
    m = re.fullmatch(r"/api/ui/chats/([A-Za-z0-9_-]{1,64})/archive", path)
    if m and method == "POST":
        b = self._body()
        if not isinstance(b.get("archived", True), bool):
            raise ApiError(400, "bad_request", "archived must be true or false")
        return self._json(200, u.archive(m.group(1), b.get("archived", True)))
    m = re.fullmatch(r"/api/ui/chats/([A-Za-z0-9_-]{1,64})/revisions", path)
    if m and method == "GET":
        return self._json(200, u.revisions(m.group(1)))
    raise ApiError(405, "not_found", "unknown endpoint or method")


Handler._ui_api = _ui_api_method


class _ExclusiveServer(ThreadingHTTPServer):
    """On Windows SO_REUSEADDR lets a second process bind a port that is already listening, so a second Chat Manager (or any
    other program) could silently share 18100. Bind exclusively instead."""
    allow_reuse_address = False

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def make_server(service: ChatService, port: int = DEFAULT_PORT, *, auth: AuthManager, allow_admin_writes: bool = False,
                ui_dir=None, login_dir=None) -> ThreadingHTTPServer:
    """Bind to 127.0.0.1 only (raises OSError if the port is taken). ``auth`` is required: there is no way to serve without a login."""
    if not isinstance(auth, AuthManager):
        raise TypeError("make_server needs an AuthManager")
    srv = _ExclusiveServer((HOST, port), Handler)
    srv.daemon_threads = True
    bound = srv.server_address[1]
    handler = type("BoundHandler", (Handler,), {"service": service, "auth": auth, "strata": strata_host.StrataHost(service.upstream, ui_dir=ui_dir or strata_host.UI_DIR, login_dir=login_dir or strata_host.LOGIN_DIR, allow_admin_writes=allow_admin_writes), "allowed_hosts": frozenset({f"127.0.0.1:{bound}", f"localhost:{bound}"})})
    srv.RequestHandlerClass = handler
    return srv


def describe_inference(health: dict) -> str:
    """One plain line for the console: is inference usable, and if not, why. History is always available."""
    if health.get("inference_available"):
        return f"inference AVAILABLE (model {health.get('model') or '?'}, tools: {', '.join(health.get('tools') or []) or 'none'})"
    return (health.get("inference_message") or "Inference is unavailable.") + " [local history is not affected]"


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="STRATA Chat Manager (local, manual start). Binds to 127.0.0.1 only; password login required.")
    p.add_argument("--data-dir", default=None)
    p.add_argument("--port", type=int, default=DEFAULT_PORT)
    p.add_argument("--upstream", default=DEFAULT_GATEWAY, help="the SSH-forwarded gateway (default %(default)s)")
    p.add_argument("--key-command-file", default=str(NOTE_FILE_DEFAULT),
                   help="the user's approved note holding the 'ssh <alias> cat <path>/api_key' command (default %(default)s)")
    p.add_argument("--busy-timeout-ms", type=int, default=5000)
    p.add_argument("--allow-admin-writes", action="store_true", help="let the STRATA page change the server's run config and shared settings (off by default)")
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stderr)
    data_dir = Path(args.data_dir) if args.data_dir else dbmod.default_data_dir()

    # 1. fail closed: no password, no server
    store = PasswordStore(data_dir / AUTH_FILE)
    try:
        configured = store.is_configured()
    except AuthConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if not configured:
        print("error: no login password is set, so the server will not start.\nSet one yourself in a terminal (the prompt is hidden):\n"
              f"    python app.py --data-dir \"{data_dir}\" set-password", file=sys.stderr)
        return 1

    # 2. the Windows database is the source of truth: open it first, local history never depends on Kaggle
    try:
        db = ChatDB(data_dir / "chat.db", busy_timeout_ms=args.busy_timeout_ms, create=False, migrate=False)
    except Exception as exc:
        print(f"error: cannot open the database in {data_dir}: {exc}\n(run 'python app.py init' first)", file=sys.stderr)
        return 1
    try:
        marked = db.mark_interrupted_streams()
        # 3. a fresh API key through the user's approved command (in memory only), then connect to STRATA
        keys = NoteKeyProvider(args.key_command_file)
        print("Retrieving a fresh API key with the approved command (the key is kept in memory only)...", flush=True)
        keys.ensure()
        client = GatewayClient(args.upstream, keys)
        print("Connecting to STRATA through the gateway: " + describe_inference(client.health()), flush=True)
        service = ChatService(db, client)
        try:
            srv = make_server(service, args.port, auth=AuthManager(store), allow_admin_writes=args.allow_admin_writes)
        except OSError as exc:
            print(f"error: cannot bind {HOST}:{args.port}: {exc}", file=sys.stderr)
            return 1
        if marked["messages"] or marked["turns"]:
            log.warning("marked %s message(s) / %s turn(s) left streaming by a previous run as interrupted", marked["messages"], marked["turns"])
        print(f"Chat Manager running at http://{HOST}:{srv.server_address[1]}/  (Ctrl+C to stop). Database: {data_dir / 'chat.db'}. Log in with your password.", flush=True)
        try:
            srv.serve_forever(poll_interval=0.5)
        except KeyboardInterrupt:
            print("stopping...", flush=True)
        finally:
            srv.server_close()
            if not service.wait_idle(5.0):
                log.warning("answers still in flight at shutdown are marked interrupted (their text stays in the database)")
            db.mark_interrupted_streams()
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
