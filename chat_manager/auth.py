"""auth.py - local password login and in-memory sessions for the Chat Manager (Phase 4, stdlib only).

Design
* ONE local user. The password is chosen by the user in their own terminal (``app.py set-password``, hidden prompt); it is
  never typed into this program by anyone else, never logged, and never stored: only a salted scrypt hash is kept in
  ``<data dir>/auth.json`` (outside the SQLite database, so conversation backups never carry it).
* The server refuses to start while no password exists (fail closed). There is no unauthenticated "setup" endpoint.
* A successful login creates a random 256-bit session token (HttpOnly, SameSite=Strict cookie) plus a CSRF token. Sessions live
  only in memory: restarting the server logs everybody out. Changing the password invalidates every existing session.
* Failed logins are throttled: after 5 consecutive failures the login is locked with a growing delay (30 s, 60 s, ... 15 min).
  All requests come from 127.0.0.1, so the lock is global, not per address.
* Nothing in this module ever logs or returns a password, hash, session token or CSRF token.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import subprocess
import threading
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

log = logging.getLogger("chat_manager.auth")

AUTH_FILE = "auth.json"
MIN_PASSWORD_LEN = 12
MAX_PASSWORD_LEN = 256
DEFAULT_KDF_N = 2 ** 15          # scrypt cost: ~32 MB, roughly 0.1 s per check on a desktop CPU
SCRYPT_R, SCRYPT_P, DKLEN = 8, 1, 32
SCRYPT_MAXMEM = 128 * 1024 * 1024
IDLE_TIMEOUT_S = 8 * 3600
ABSOLUTE_TIMEOUT_S = 24 * 3600
MAX_SESSIONS = 20


class AuthError(Exception):
    """An authentication problem with a message that is safe to show the user."""

    def __init__(self, status: int, code: str, message: str, retry_after: Optional[int] = None):
        super().__init__(message)
        self.status, self.code, self.retry_after = status, code, retry_after


class AuthConfigError(Exception):
    """The password file is missing/invalid or a password change was refused."""


def _normalize(password: str) -> bytes:
    # NFKC so the same typed password gives the same bytes whatever the keyboard/IME produced
    return unicodedata.normalize("NFKC", password).encode("utf-8")


def _b64(b: bytes) -> str:
    return base64.b64encode(b).decode("ascii")


def _unb64(s: str) -> bytes:
    return base64.b64decode(s.encode("ascii"), validate=True)


def restrict_to_current_user(path: Path) -> bool:
    """Best effort: make the file readable only by the current user. Returns True when it was applied."""
    try:
        if os.name != "nt":
            os.chmod(path, 0o600)
            return True
        user = os.environ.get("USERNAME")
        if not user:
            return False
        r = subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:(F)"],
                           capture_output=True, text=True, timeout=20)
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


class PasswordStore:
    """The salted scrypt hash of the single local password, kept in a small JSON file."""

    def __init__(self, path, *, kdf_n: int = DEFAULT_KDF_N):
        self.path = Path(path)
        self._kdf_n = int(kdf_n)
        self._cache: Optional[tuple] = None      # (mtime_ns, dict)
        self._lock = threading.Lock()

    # ---- reading ----
    def _load(self) -> Optional[dict]:
        """None when no file exists; AuthConfigError when it exists but is not a valid password file."""
        try:
            st = self.path.stat()
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise AuthConfigError(f"cannot read the password file ({type(exc).__name__})") from None
        with self._lock:
            if self._cache and self._cache[0] == st.st_mtime_ns:
                return self._cache[1]
            try:
                d = json.loads(self.path.read_text(encoding="utf-8"))
                if d.get("kdf") != "scrypt":
                    raise ValueError("kdf")
                for k in ("n", "r", "p", "generation"):
                    if not isinstance(d[k], int) or d[k] < 1:
                        raise ValueError(k)
                _unb64(d["salt"]), _unb64(d["hash"])
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                raise AuthConfigError("the password file is damaged; run 'set-password' again (it is replaced, not repaired)") from None
            self._cache = (st.st_mtime_ns, d)
            return d

    def is_configured(self) -> bool:
        return self._load() is not None

    def generation(self) -> int:
        d = self._load()
        return int(d["generation"]) if d else 0

    def info(self) -> dict:
        d = self._load()
        if d is None:
            return {"configured": False}
        return {"configured": True, "generation": int(d["generation"]), "updated_at": d.get("updated_at"),
                "kdf": f"scrypt n={d['n']} r={d['r']} p={d['p']}"}

    # ---- checking / changing ----
    @staticmethod
    def _derive(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
        return hashlib.scrypt(_normalize(password), salt=salt, n=n, r=r, p=p, dklen=DKLEN, maxmem=SCRYPT_MAXMEM)

    def verify(self, password) -> bool:
        d = self._load()
        if d is None:
            raise AuthConfigError("no password has been set")
        if not isinstance(password, str) or not 1 <= len(password) <= MAX_PASSWORD_LEN:
            return False
        want = _unb64(d["hash"])
        got = self._derive(password, _unb64(d["salt"]), d["n"], d["r"], d["p"])
        return hmac.compare_digest(want, got)

    def set_password(self, new_password: str, current_password: Optional[str] = None) -> dict:
        """Create or replace the password. Replacing needs the current one. Returns {'generation', 'acl_restricted'}."""
        if not isinstance(new_password, str) or len(new_password) < MIN_PASSWORD_LEN:
            raise AuthConfigError(f"the password must have at least {MIN_PASSWORD_LEN} characters")
        if len(new_password) > MAX_PASSWORD_LEN:
            raise AuthConfigError(f"the password must have at most {MAX_PASSWORD_LEN} characters")
        existing = self._load()
        if existing is not None and not self.verify(current_password if current_password is not None else ""):
            raise AuthConfigError("the current password is wrong; nothing was changed")
        salt = os.urandom(16)
        n = self._kdf_n
        doc = {"version": 1, "kdf": "scrypt", "n": n, "r": SCRYPT_R, "p": SCRYPT_P, "salt": _b64(salt),
               "hash": _b64(self._derive(new_password, salt, n, SCRYPT_R, SCRYPT_P)),
               "generation": (int(existing["generation"]) + 1) if existing else 1,
               "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            json.dump(doc, f)
            f.flush()
            os.fsync(f.fileno())
        acl = restrict_to_current_user(tmp)
        os.replace(tmp, self.path)
        with self._lock:
            self._cache = None
        return {"generation": doc["generation"], "acl_restricted": acl}


@dataclass
class Session:
    csrf: str
    created: float
    last_seen: float
    generation: int


class SessionManager:
    """In-memory sessions. Only a SHA-256 of each token is kept as the dictionary key."""

    def __init__(self, *, idle_s: float = IDLE_TIMEOUT_S, absolute_s: float = ABSOLUTE_TIMEOUT_S, max_sessions: int = MAX_SESSIONS,
                 clock: Callable[[], float] = time.monotonic):
        self.idle_s, self.absolute_s, self.max_sessions, self._clock = idle_s, absolute_s, max_sessions, clock
        self._s: dict = {}
        self._lock = threading.Lock()

    @staticmethod
    def _key(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8", "replace")).hexdigest()

    def create(self, generation: int) -> tuple:
        token, now = secrets.token_urlsafe(32), self._clock()
        sess = Session(csrf=secrets.token_urlsafe(32), created=now, last_seen=now, generation=generation)
        with self._lock:
            self._purge(now)
            while len(self._s) >= self.max_sessions:          # evict the least recently used
                oldest = min(self._s, key=lambda k: self._s[k].last_seen)
                del self._s[oldest]
            self._s[self._key(token)] = sess
        return token, sess

    def _purge(self, now: float) -> None:
        dead = [k for k, s in self._s.items() if now - s.last_seen > self.idle_s or now - s.created > self.absolute_s]
        for k in dead:
            del self._s[k]

    def get(self, token: Optional[str], generation: int) -> Optional[Session]:
        if not token or len(token) > 200:
            return None
        now, k = self._clock(), self._key(token)
        with self._lock:
            s = self._s.get(k)
            if s is None:
                return None
            if now - s.last_seen > self.idle_s or now - s.created > self.absolute_s or s.generation != generation:
                del self._s[k]
                return None
            s.last_seen = now
            return s

    def destroy(self, token: Optional[str]) -> None:
        if token:
            with self._lock:
                self._s.pop(self._key(token), None)

    def count(self) -> int:
        with self._lock:
            self._purge(self._clock())
            return len(self._s)


class LoginThrottle:
    """After ``free`` consecutive failures the login is locked for base * 2**(extra failures) seconds (capped)."""

    def __init__(self, *, free: int = 5, base_s: float = 30.0, cap_s: float = 900.0, clock: Callable[[], float] = time.monotonic):
        self.free, self.base_s, self.cap_s, self._clock = free, base_s, cap_s, clock
        self._fails, self._locked_until = 0, 0.0
        self._lock = threading.Lock()

    def remaining(self) -> int:
        with self._lock:
            left = self._locked_until - self._clock()
            return int(left) + 1 if left > 0 else 0

    def failure(self) -> None:
        with self._lock:
            self._fails += 1
            if self._fails >= self.free:
                self._locked_until = self._clock() + min(self.cap_s, self.base_s * 2 ** (self._fails - self.free))

    def success(self) -> None:
        with self._lock:
            self._fails, self._locked_until = 0, 0.0


class AuthManager:
    def __init__(self, store: PasswordStore, *, sessions: Optional[SessionManager] = None, throttle: Optional[LoginThrottle] = None,
                 fail_delay_s: float = 0.5):
        self.store = store
        self.sessions = sessions or SessionManager()
        self.throttle = throttle or LoginThrottle()
        self.fail_delay_s = fail_delay_s

    def configured(self) -> bool:
        try:
            return self.store.is_configured()
        except AuthConfigError:
            return False

    def login(self, password) -> tuple:
        """Returns (session_token, Session) or raises AuthError. Fails closed when no valid password file exists."""
        try:
            if not self.store.is_configured():
                raise AuthError(503, "not_configured", "No password is set yet. In a terminal run: python app.py set-password")
        except AuthConfigError as exc:
            raise AuthError(503, "auth_unavailable", str(exc)) from None
        wait = self.throttle.remaining()
        if wait:
            log.warning("login refused: locked for another %s s", wait)
            raise AuthError(429, "locked", f"Too many failed attempts. Try again in {wait} seconds.", retry_after=wait)
        try:
            ok = self.store.verify(password)
        except AuthConfigError as exc:
            raise AuthError(503, "auth_unavailable", str(exc)) from None
        if not ok:
            self.throttle.failure()
            log.warning("login failed")
            if self.fail_delay_s:
                time.sleep(self.fail_delay_s)
            raise AuthError(401, "bad_credentials", "Wrong password.")
        self.throttle.success()
        log.info("login succeeded")
        return self.sessions.create(self.store.generation())

    def authenticate(self, token: Optional[str]) -> Optional[Session]:
        try:
            return self.sessions.get(token, self.store.generation())
        except AuthConfigError:
            return None

    def logout(self, token: Optional[str]) -> None:
        self.sessions.destroy(token)
