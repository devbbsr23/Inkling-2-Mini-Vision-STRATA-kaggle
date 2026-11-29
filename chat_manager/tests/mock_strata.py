"""A mock of the STRATA gateway as the STRATA web page uses it (health, metrics, mcp, config, settings, SSE chat). Test helper only."""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HEALTH = {"status": "ok", "max_context": 131072, "model": "mock-strata", "family": "inkling2", "images": True, "api_key": True,
          "image_generation": False, "loaded": True, "service": "strata"}


class MockStrata:
    def __init__(self, key="mock-key-ABCDEFGH-12345678"):
        self.key = key
        self.requests = []                 # (method, path, auth_header, body_json_or_None)
        self.gate = threading.Event()      # when cleared, a "slow" stream waits before its second half
        self.gate.set()
        self.closed_streams = 0
        self.stream_started = threading.Event()
        outer = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _json(self, status, obj):
                b = json.dumps(obj).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def _authed(self):
                return self.headers.get("Authorization") == f"Bearer {outer.key}"

            def do_GET(self):
                outer.requests.append(("GET", self.path, self.headers.get("Authorization"), None, self.headers.get("Cookie")))
                p = self.path.split("?")[0]
                if p == "/health":
                    return self._json(200, HEALTH)
                if p in ("/metrics", "/mcp", "/config", "/settings"):
                    if not self._authed():
                        return self._json(401, {"error": {"message": "unauthorized"}})
                    return self._json(200, {"/metrics": {"live": {}, "engine": {"cvec": "0"}}, "/mcp": {"servers": [], "tools": 0},
                                            "/config": {"keys": [], "file": "run.json"}, "/settings": {"shared": False}}[p])
                if p == "/api/expert-heat":
                    return self._json(404, {"error": {"message": "not found"}})
                return self._json(404, {"error": {"message": "not found"}})

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n) if n else b""
                try:
                    body = json.loads(raw.decode() or "{}")
                except ValueError:
                    body = None
                outer.requests.append(("POST", self.path, self.headers.get("Authorization"), body, self.headers.get("Cookie")))
                if not self._authed():
                    return self._json(401, {"error": {"message": "unauthorized"}})
                p = self.path.split("?")[0]
                if p in ("/load", "/unload"):
                    return self._json(200, {"ok": True})
                if p in ("/config", "/settings"):
                    return self._json(200, {"changed": ["x"], "file": "run.json", "shared": False})
                if p == "/v1/chat/completions":
                    return self._chat(body or {})
                return self._json(404, {"error": {"message": "not found"}})

            def _sse(self, obj):
                self.wfile.write(b"data: " + json.dumps(obj).encode() + b"\n\n")
                self.wfile.flush()

            def _chat(self, body):
                msgs = body.get("messages") or []
                last = msgs[-1]["content"] if msgs else ""
                if isinstance(last, list):
                    last = " ".join(p.get("text", "") for p in last if p.get("type") == "text")
                if last.startswith("ERR"):
                    return self._json(500, {"error": {"message": "engine exploded"}})
                if not body.get("stream"):
                    return self._json(200, {"choices": [{"message": {"role": "assistant", "content": f"echo: {last}"}}]})
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True
                outer.stream_started.set()
                try:
                    self.wfile.write(b": keep-alive\n\n")
                    self.wfile.flush()
                    self._sse({"choices": [{"delta": {"reasoning_content": f"thinking about {last[:20]}. "}}]})
                    if "TOOL" in last:
                        self._sse({"strata_mcp": {"event": "call", "round": 1, "id": "t1", "server": "web", "tool": "fetch_webpage", "arguments": {"url": "https://example.com"}, "state": "running"}})
                        self._sse({"strata_mcp": {"event": "result", "round": 1, "id": "t1", "server": "web", "tool": "fetch_webpage", "ok": True, "result": "Example Domain ünï", "ms": 12, "state": "done"}})
                    self._sse({"choices": [{"delta": {"content": f"echo: {last} "}}]})
                    if "SLOW" in last:
                        outer.gate.wait(30)
                    if "ABORT" in last:                          # a long answer, token by token (like a real model), so a vanished browser is noticed
                        for i in range(200):
                            self._sse({"choices": [{"delta": {"content": f"t{i} "}}]})
                            time.sleep(0.02)
                    self._sse({"choices": [{"delta": {"content": "(done)"}}]})
                    gw = None
                    if "GWTRACE" in last:                         # the real web-tool gateway: its trace rides in ONE final chunk
                        gw = {"rounds": 2, "tool_calls": [{"name": "fetch_webpage", "ok": True, "args": {"url": "https://example.com"}, "ms": 94, "chars": 662},
                                                          {"name": "browser_extract", "ok": False, "args": {"url": "x"}, "ms": 5, "chars": 0, "error": "boom"}], "limit_note": None}
                    self._sse({"choices": [{"delta": {}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 7, "completion_tokens": 11, "total_tokens": 18}, **({"gateway": gw} if gw else {})})
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    outer.closed_streams += 1

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.srv.daemon_threads = True
        self.port = self.srv.server_address[1]
        self.thread = threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    def stop(self):
        self.gate.set()
        self.srv.shutdown()
        self.srv.server_close()
