"""upstream.py - client for the existing Kaggle web-tool gateway (reached through the SSH forward, http://127.0.0.1:18090).

* Standard library only.
* The STRATA API key is held in memory only: it is never written to disk, logged, or returned to a browser.
  ``NoteKeyProvider`` (Phase 4) runs the command the user keeps in ``api_key_view_command_for_me.txt`` - a plain
  ``ssh <alias> cat <remote>/api_key`` - after checking that the line has exactly that shape (it never goes through a shell),
  captures its output straight into memory, and fetches a fresh key whenever the Kaggle session changes.
* Phase 3 uses the gateway's non-streaming mode. The gateway's tool trace is returned to the caller untouched.
"""
from __future__ import annotations

import http.client
import json
import re
import shlex
import subprocess
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Optional

DEFAULT_GATEWAY = "http://127.0.0.1:18090"
DEFAULT_SSH_ALIAS = "kaggle3"
REMOTE_KEY_PATH = "/kaggle/temp/strata-home/state/api_key"
NOTE_FILE_DEFAULT = Path(__file__).resolve().parent.parent / "api_key_view_command_for_me.txt"
_ALIAS_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}")
_REMOTE_PATH_RE = re.compile(r"/[A-Za-z0-9_./-]{1,200}")
_KEY_RE = re.compile(r"[\x21-\x7e]{8,512}")      # printable, no whitespace: anything else is an error message, not a key
# chat-completion parameters a conversation's settings may carry through to the model; everything else is ignored
ALLOWED_SETTINGS = ("temperature", "top_p", "max_tokens", "reasoning_effort", "model")


class UpstreamError(Exception):
    """Upstream problem with a message that is safe to show to the user (never contains the key)."""

    def __init__(self, message: str, *, kind: str = "upstream", status: Optional[int] = None):
        super().__init__(message)
        self.kind = kind          # unavailable | auth | upstream | invalid_response | timeout | key
        self.status = status


class SshKeyProvider:
    """Reads the STRATA API key over ssh into memory on first use, and again after an authentication failure."""

    def __init__(self, alias: str = DEFAULT_SSH_ALIAS, remote_path: str = REMOTE_KEY_PATH, timeout: float = 40.0):
        self._alias, self._path, self._timeout = alias, remote_path, timeout
        self._key: Optional[str] = None
        self._lock = threading.Lock()

    def get(self, refresh: bool = False) -> str:
        with self._lock:
            if self._key is None or refresh:
                try:
                    r = subprocess.run(
                        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=25", self._alias, f"cat {self._path}"],
                        capture_output=True, text=True, timeout=self._timeout,
                    )
                except (OSError, subprocess.SubprocessError) as exc:
                    raise UpstreamError(f"could not read the API key over ssh ({type(exc).__name__})", kind="key") from None
                key = (r.stdout or "").strip()
                if r.returncode != 0 or len(key) < 8:
                    raise UpstreamError("could not read the API key over ssh (is the Kaggle session up?)", kind="key")
                self._key = key
            return self._key

    def peek(self) -> Optional[str]:
        return self._key

    def ensure(self) -> bool:
        try:
            self.get()
            return True
        except UpstreamError:
            return False

    def invalidate(self) -> None:
        self._key = None

    def state(self) -> dict:
        return {"available": self._key is not None, "error": None}

    def __repr__(self) -> str:  # never show the key
        return f"SshKeyProvider(alias={self._alias!r}, key={'loaded' if self._key else 'not loaded'})"


def parse_key_command(text: str) -> tuple:
    """Find the ``ssh <alias> cat <remote path>/api_key`` line of the user's note and return (alias, remote_path).

    Lines starting with ``!`` (notebook form) or ``#`` are skipped. Anything that is not exactly that command - extra
    arguments, shell metacharacters, another program, a path that is not an ``api_key`` file - raises ValueError, and
    nothing is executed."""
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith(("!", "#")):
            continue
        try:
            parts = shlex.split(line, posix=True)
        except ValueError:
            raise ValueError("unparsable line") from None
        if not parts or parts[0] != "ssh":
            continue
        if (len(parts) == 4 and parts[2] == "cat" and _ALIAS_RE.fullmatch(parts[1]) and _REMOTE_PATH_RE.fullmatch(parts[3])
                and ".." not in parts[3] and parts[3].endswith("/api_key")):
            return parts[1], parts[3]
        raise ValueError("unexpected command shape")
    raise ValueError("no ssh command found")


class NoteKeyProvider:
    """Reads the API key by running the user's approved command (see parse_key_command), without a shell.

    The output goes straight into memory: it is never written to disk, logged, shown in an error message or sent to a
    browser. The key is dropped (and fetched again) after an authentication failure and whenever the gateway reports that
    it restarted - a new Kaggle session has a new key. Failures are remembered, and not retried more often than every
    RETRY_AFTER_S seconds by ``ensure()``, so a down link cannot make every status poll spawn ssh."""

    RETRY_AFTER_S = 30.0

    def __init__(self, note_path=NOTE_FILE_DEFAULT, *, timeout: float = 40.0, clock=time.monotonic, runner=subprocess.run):
        self._note, self._timeout, self._clock, self._runner = Path(note_path), timeout, clock, runner
        self._key: Optional[str] = None
        self._error: Optional[str] = None
        self._last_attempt: Optional[float] = None
        self._lock = threading.Lock()

    def _fail(self, why: str):
        self._error = f"Inference is unavailable: the API key could not be retrieved - {why}."
        raise UpstreamError(self._error, kind="key") from None

    def _fetch(self) -> str:
        self._last_attempt = self._clock()
        try:
            text = self._note.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            self._fail("the approved key-command file could not be read")
        try:
            alias, path = parse_key_command(text)
        except ValueError:
            self._fail("the approved key-command file does not hold a plain 'ssh <alias> cat <path>/api_key' command, so nothing was executed")
        argv = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=25", alias, "cat", path]
        try:
            r = self._runner(argv, capture_output=True, text=True, timeout=self._timeout, stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            self._fail("the ssh command timed out")
        except (OSError, subprocess.SubprocessError) as exc:
            self._fail(f"ssh could not be run ({type(exc).__name__})")
        key = (getattr(r, "stdout", "") or "").strip()
        if getattr(r, "returncode", 1) != 0 or not _KEY_RE.fullmatch(key):
            self._fail("the key command failed or returned no key; is the Kaggle session up and the SSH link alive?")
        self._key, self._error = key, None
        return key

    def get(self, refresh: bool = False) -> str:
        with self._lock:
            if refresh:
                self._key = None
            if self._key is None:
                return self._fetch()
            return self._key

    def ensure(self) -> bool:
        """Make sure a key is loaded without raising; a recent failure is not retried until RETRY_AFTER_S has passed."""
        with self._lock:
            if self._key is not None:
                return True
            if self._error and self._last_attempt is not None and self._clock() - self._last_attempt < self.RETRY_AFTER_S:
                return False
            try:
                self._fetch()
                return True
            except UpstreamError:
                return False

    def peek(self) -> Optional[str]:
        return self._key

    def invalidate(self) -> None:
        """Forget the key (new Kaggle session / gateway restart): the next use fetches a fresh one at once."""
        with self._lock:
            self._key = None
            self._error = None
            self._last_attempt = None

    def state(self) -> dict:
        return {"available": self._key is not None, "error": self._error}

    def __repr__(self) -> str:
        return f"NoteKeyProvider(note={self._note.name!r}, key={'loaded' if self._key else 'not loaded'})"


class StaticKeyProvider:
    """For tests only."""

    def __init__(self, key: str):
        self._key = key

    def get(self, refresh: bool = False) -> str:
        return self._key

    def peek(self) -> Optional[str]:
        return self._key

    def ensure(self) -> bool:
        return True

    def invalidate(self) -> None:
        pass

    def state(self) -> dict:
        return {"available": True, "error": None}

    def __repr__(self) -> str:
        return "StaticKeyProvider(key=<hidden>)"


class GatewayClient:
    def __init__(self, base_url: str = DEFAULT_GATEWAY, key_provider=None, *, connect_timeout: float = 10.0, read_timeout: float = 1700.0):
        u = urllib.parse.urlsplit(base_url)
        if u.scheme != "http" or u.hostname not in ("127.0.0.1", "localhost", "::1"):
            raise ValueError("the upstream must be a local http address (the SSH-forwarded gateway)")
        self.host, self.port = u.hostname, u.port or 80
        self.base_url = f"http://{self.host}:{self.port}"
        self.keys = key_provider
        self.connect_timeout, self.read_timeout = connect_timeout, read_timeout
        self._uptime: Optional[float] = None

    # ---- plumbing ----
    def _request(self, method: str, path: str, body: Optional[bytes], headers: dict, timeout: float):
        conn = http.client.HTTPConnection(self.host, self.port, timeout=self.connect_timeout)
        try:
            conn.connect()
            conn.sock.settimeout(timeout)
            conn.request(method, path, body, headers)
            r = conn.getresponse()
            return r.status, r.read(8 * 1024 * 1024 + 1)
        finally:
            conn.close()

    def _redact(self, text: str) -> str:
        peek = getattr(self.keys, "peek", None)
        k = peek() if callable(peek) else None      # never triggers a fetch
        return text.replace(k, "<redacted>") if k else text

    def _drop_key(self) -> None:
        f = getattr(self.keys, "invalidate", None)
        if callable(f):
            f()

    def _ensure_key(self) -> bool:
        f = getattr(self.keys, "ensure", None)
        return bool(f()) if callable(f) else self.keys is not None

    def _key_error(self) -> Optional[str]:
        f = getattr(self.keys, "state", None)
        return (f() or {}).get("error") if callable(f) else None

    # ---- health ----
    def health(self) -> dict:
        """Never raises. {'reachable', 'model_ready', 'key_available', 'inference_available', 'inference_message', ...} for the status bar.

        A new Kaggle session means a new API key. It is detected when the gateway cannot be reached (the old key is dropped
        and the next successful contact fetches a fresh one) and when the gateway's uptime goes backwards (it restarted)."""
        def down(msg: str) -> dict:
            self._uptime = None
            self._drop_key()
            return {"reachable": False, "model_ready": False, "key_available": False, "inference_available": False,
                    "inference_message": f"Inference is unavailable: {msg}. Your saved conversations are still available.", "error": msg}
        try:
            status, data = self._request("GET", "/gateway/health", None, {"Accept": "application/json"}, self.connect_timeout + 5)
        except (OSError, http.client.HTTPException) as exc:
            return down(f"gateway not reachable on {self.base_url} ({type(exc).__name__}). Is the SSH link up?")
        if status != 200:
            return down(f"gateway answered HTTP {status}")
        try:
            j = json.loads(data.decode("utf-8", "replace"))
        except ValueError:
            return down("gateway health returned invalid JSON")
        uptime = j.get("uptime_s")
        if isinstance(uptime, (int, float)) and not isinstance(uptime, bool):
            if self._uptime is not None and uptime + 5 < self._uptime:
                self._drop_key()          # the gateway restarted: a new Kaggle session, so a new key
            self._uptime = uptime
        up = j.get("upstream") or {}
        ok = up.get("status") == "ok"
        out = {"reachable": True, "model_ready": ok, "model": up.get("model"), "max_context": up.get("max_context"),
               "tools": j.get("tools"), "gateway_version": j.get("version")}
        if not ok:
            out["error"] = f"gateway is up but STRATA reports: {str(up.get('error') or up.get('status'))[:200]}"
        key_ok = self._ensure_key()
        out["key_available"] = key_ok
        out["inference_available"] = bool(ok and key_ok)
        if not ok:
            out["inference_message"] = f"Inference is unavailable: {out['error']}. Your saved conversations are still available."
        elif not key_ok:
            out["inference_message"] = (self._key_error() or "Inference is unavailable: no API key.") + " Your saved conversations are still available."
        return out

    # ---- chat ----
    def chat(self, messages: list, settings: Optional[dict] = None) -> dict:
        """One non-streaming completion. Returns {content, reasoning, model, finish_reason, usage, gateway}."""
        payload = {"messages": messages, "stream": False}
        for k, v in (settings or {}).items():
            if k in ALLOWED_SETTINGS and v is not None:
                payload[k] = v
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        for attempt in (0, 1):
            key = self.keys.get(refresh=(attempt == 1))
            headers = {"Content-Type": "application/json", "Accept": "application/json", "Authorization": f"Bearer {key}"}
            try:
                status, data = self._request("POST", "/v1/chat/completions", body, headers, self.read_timeout)
            except TimeoutError:
                raise UpstreamError("the model did not answer in time", kind="timeout") from None
            except (OSError, http.client.HTTPException) as exc:
                raise UpstreamError(f"gateway not reachable on {self.base_url} ({type(exc).__name__}). Is the SSH link up?", kind="unavailable") from None
            if status == 401 and attempt == 0:
                continue  # the container (and its key) may have changed: re-read the key once
            break
        text = data.decode("utf-8", "replace")
        if status == 401:
            raise UpstreamError("the gateway rejected the API key", kind="auth", status=401)
        if status != 200:
            msg = text
            try:
                msg = json.loads(text).get("error", {}).get("message") or text
            except Exception:
                pass
            raise UpstreamError(f"gateway returned HTTP {status}: {self._redact(str(msg))[:300]}", kind="upstream", status=status)
        try:
            j = json.loads(text)
            choice = j["choices"][0]
            m = choice["message"]
            content = m.get("content")
            if content is None:
                content = ""
            if not isinstance(content, str):
                raise ValueError("content is not text")
            reasoning = m.get("reasoning_content") or m.get("reasoning") or ""
            if not isinstance(reasoning, str):
                reasoning = ""
        except (ValueError, KeyError, IndexError, TypeError, AttributeError):
            raise UpstreamError("the gateway returned an invalid response (no assistant message)", kind="invalid_response") from None
        if not content.strip():
            raise UpstreamError("the model returned an empty answer", kind="invalid_response")
        return {"content": content, "reasoning": reasoning, "model": j.get("model"),
                "finish_reason": choice.get("finish_reason"), "usage": j.get("usage") or {}, "gateway": j.get("gateway") or {}}
