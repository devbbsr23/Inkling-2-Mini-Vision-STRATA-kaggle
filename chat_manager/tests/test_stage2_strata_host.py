"""Stage 2 tests: the STRATA UI served from Windows (/strata/), the strict API allowlist and the SSE relay. Mock STRATA + temp DB only."""
import hashlib
import http.client
import json
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import strata_host  # noqa: E402
from mock_strata import MockStrata  # noqa: E402
from test_phase3_server import Harness, KEY, TEST_PW  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
BACKUP = ROOT / "_backups" / "strata_ui_0.1.69_20261129" / "web"


def sha(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mock = MockStrata()
        cls.h = Harness(gateway_port=cls.mock.port, key=cls.mock.key)

    @classmethod
    def tearDownClass(cls):
        cls.h.close()
        cls.mock.stop()

    def setUp(self):
        self.mock.requests.clear()
        self.mock.gate.set()

    def raw(self, method, path, body=None, headers=None, anon=False, cookie=True, csrf=True):
        c = http.client.HTTPConnection("127.0.0.1", self.h.port, timeout=30)
        hd = {"Host": f"127.0.0.1:{self.h.port}"}
        if not anon and cookie:
            hd["Cookie"] = self.h.cookie
        if not anon and csrf and method != "GET":
            hd["X-CSRF-Token"] = self.h.csrf
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            hd["Content-Type"] = "application/json"
        hd.update(headers or {})
        c.request(method, path, data, hd)
        return c, c.getresponse()

    def get(self, path, **kw):
        c, r = self.raw("GET", path, **kw)
        b = r.read()
        c.close()
        return r.status, dict(r.getheaders()), b

    def post(self, path, body, **kw):
        c, r = self.raw("POST", path, body, **kw)
        b = r.read()
        c.close()
        return r.status, dict(r.getheaders()), b


class TestUiCopy(unittest.TestCase):
    def test_only_chatstore_differs_from_the_verified_backup(self):
        mine = {p.relative_to(ROOT / "strata_ui" / "web").as_posix(): sha(p) for p in (ROOT / "strata_ui" / "web").rglob("*") if p.is_file()}
        orig = {p.relative_to(BACKUP).as_posix(): sha(p) for p in BACKUP.rglob("*") if p.is_file()}
        self.assertEqual(set(mine), set(orig))
        self.assertEqual([k for k in mine if mine[k] != orig[k]], ["chatstore.js"])
        self.assertEqual(len(mine), 55)

    def test_backup_still_matches_its_manifest(self):
        for line in (BACKUP.parent / "MANIFEST.sha256").read_text().splitlines():
            h, name = line.split(None, 1)
            self.assertEqual(sha(BACKUP.parent / name.lstrip("* ")), h)

    def test_strata_ui_manifest_matches_files(self):
        base = ROOT / "strata_ui"
        for line in (base / "MANIFEST.sha256").read_text().splitlines():
            h, name = line.split(None, 1)
            self.assertEqual(sha(base / name.strip()), h, name)

    def test_shim_is_the_adapter(self):
        t = (ROOT / "strata_ui" / "web" / "chatstore.js").read_text(encoding="utf-8")
        self.assertIn("/api/ui/chats", t)
        self.assertNotIn("indexedDB.open", t.replace("idb.open", ""))


class TestStaticAndLogin(Base):
    def test_anonymous_gets_only_the_login_page(self):
        s, h, b = self.get("/strata/", anon=True)
        self.assertEqual(s, 200)
        self.assertIn(b"Log in", b)
        self.assertNotIn(b"Strata</a>", b)
        self.assertEqual(self.get("/strata/web/app.js", anon=True)[0], 401)
        self.assertEqual(self.get("/strata/health", anon=True)[0], 401)
        self.assertEqual(self.post("/strata/v1/chat/completions", {"messages": []}, anon=True)[0], 401)
        self.assertEqual(self.get("/strata/_login.js", anon=True)[0], 200)

    def test_redirect_without_slash(self):
        c, r = self.raw("GET", "/strata", anon=True)
        r.read()
        self.assertEqual((r.status, r.getheader("Location")), (308, "/strata/"))

    def test_logged_in_gets_the_strata_page_byte_identical(self):
        s, h, b = self.get("/strata/")
        self.assertEqual(s, 200)
        self.assertEqual(hashlib.sha256(b).hexdigest(), sha(BACKUP / "index.html"))
        self.assertEqual(h.get("Content-Security-Policy"), strata_host.PAGE_CSP)

    def test_every_asset_is_served_byte_identical_except_chatstore(self):
        n = 0
        for p in sorted(BACKUP.rglob("*")):
            if not p.is_file():
                continue
            rel = p.relative_to(BACKUP).as_posix()
            if rel == "monitor.html" or not (rel.endswith(tuple(strata_host.MIME))):     # monitor needs a server feature; LICENSE has no served type
                continue
            s, _, b = self.get("/strata/web/" + rel)
            self.assertEqual(s, 200, rel)
            if rel != "chatstore.js":
                self.assertEqual(hashlib.sha256(b).hexdigest(), sha(p), rel)
            n += 1
        self.assertGreaterEqual(n, 50)
        s, _, b = self.get("/strata/web/chatstore.js")
        self.assertIn(b"/api/ui/chats", b)

    def test_traversal_and_odd_names_refused(self):
        for bad in ("/strata/web/../server.py", "/strata/web/..%2fserver.py", "/strata/web/%2e%2e/auth.py", "/strata/web/..\\server.py",
                    "/strata/web/app.js%00.css", "/strata/web/nope.js", "/strata/web/fonts", "/strata/web/"):
            self.assertIn(self.get(bad)[0], (400, 404), bad)

    def test_phase3_page_and_api_unchanged(self):
        self.assertEqual(self.get("/")[0], 200)
        self.assertIn(b"STRATA Chat Manager", self.get("/")[2])
        self.assertEqual(self.get("/api/status")[0], 200)
        self.assertEqual(self.get("/api/conversations")[0], 200)

    def test_foreign_host_and_origin_refused(self):
        self.assertEqual(self.get("/strata/", headers={"Host": "evil.example:80"})[0], 403)
        self.assertEqual(self.get("/strata/health", headers={"Origin": "http://evil.example"})[0], 403)


class TestRelay(Base):
    def test_reads_are_relayed_with_the_server_side_key_when_the_browser_has_none(self):
        for route in ("health", "metrics", "metrics?requests=all", "mcp", "config", "settings"):
            s, _, b = self.get("/strata/" + route)
            self.assertEqual(s, 200, route)
        s, _, b = self.get("/strata/health")
        self.assertEqual(json.loads(b)["model"], "mock-strata")
        auths = {r[2] for r in self.mock.requests if r[1].startswith(("/metrics", "/mcp", "/config", "/settings"))}
        self.assertEqual(auths, {f"Bearer {self.mock.key}"})

    def test_browsers_own_key_is_forwarded_untouched_and_the_cookie_is_not(self):
        s, _, _ = self.get("/strata/metrics", headers={"Authorization": "Bearer browser-supplied-wrong"})
        self.assertEqual(s, 401)                                         # the upstream decided; we did not substitute
        s, _, _ = self.get("/strata/metrics", headers={"Authorization": f"Bearer {self.mock.key}"})
        self.assertEqual(s, 200)
        self.assertTrue(all(r[4] is None for r in self.mock.requests), "the session cookie must never reach the gateway")

    def test_key_never_appears_in_any_response_or_header(self):
        for route in ("health", "metrics", "mcp"):
            s, h, b = self.get("/strata/" + route)
            blob = (json.dumps(h) + b.decode("utf-8", "replace"))
            self.assertNotIn(self.mock.key, blob)
        s, h, b = self.get("/strata/", anon=False)
        self.assertNotIn(self.mock.key.encode(), b)

    def test_allowlist_is_strict(self):
        for method, path in (("GET", "/strata/v1/models"), ("GET", "/strata/metrics/prometheus"), ("GET", "/strata/api/other"),
                             ("GET", "/strata/v1/images/files/../../etc"), ("GET", "/strata/shutdown"), ("GET", "/strata/v1/chat/completions"),
                             ("POST", "/strata/health"), ("POST", "/strata/mcp"), ("POST", "/strata/v1/images/generations"),
                             ("POST", "/strata/api/anything"), ("POST", "/strata/restart")):
            s = (self.get(path)[0] if method == "GET" else self.post(path, {})[0])
            self.assertIn(s, (404, 405), f"{method} {path} -> {s}")
        for m in ("PUT", "DELETE", "PATCH"):
            c, r = self.raw(m, "/strata/load", {})
            r.read()
            self.assertIn(r.status, (404, 405))
        self.assertEqual([r for r in self.mock.requests if r[1] not in ("/health",)], [])   # nothing reached the gateway

    def test_odd_queries_are_refused(self):
        self.assertEqual(self.get("/strata/metrics?x=%0d%0aHost:evil")[0], 400)
        self.assertEqual(self.get("/strata/metrics?a=" + "b" * 200)[0], 400)

    def test_admin_writes_blocked_by_default_but_load_unload_work(self):
        s, _, b = self.post("/strata/config", {"set": {"x": 1}})
        self.assertEqual(s, 403)
        self.assertIn(b"switched off", b)
        self.assertEqual(self.post("/strata/settings", {"defaults": None})[0], 403)
        self.assertEqual(self.post("/strata/load", {})[0], 200)
        self.assertEqual(self.post("/strata/unload", {})[0], 200)
        self.assertEqual([r[1] for r in self.mock.requests], ["/load", "/unload"])

    def test_admin_writes_can_be_enabled_explicitly(self):
        h = Harness(gateway_port=self.mock.port, key=self.mock.key)
        try:
            h.srv.RequestHandlerClass.strata.allow_admin_writes = True
            s, _, _, _ = h.req("POST", "/strata/config", {"set": {"a": 1}})
            self.assertEqual(s, 200)
        finally:
            h.close()

    def test_post_needs_csrf_and_json(self):
        self.assertEqual(self.post("/strata/load", {}, csrf=False)[0], 403)
        self.assertEqual(self.post("/strata/load", {}, headers={"X-CSRF-Token": "wrong"})[0], 403)
        c, r = self.raw("POST", "/strata/load", None, headers={"Content-Type": "text/plain", "Content-Length": "2"})
        r.read()
        self.assertEqual(r.status, 415)
        self.assertEqual([r for r in self.mock.requests], [])

    def test_oversized_body_refused_before_reading(self):
        c, r = self.raw("POST", "/strata/v1/chat/completions", None, headers={"Content-Type": "application/json", "Content-Length": str(strata_host.MAX_REQ_BYTES + 1)})
        r.read()
        self.assertEqual(r.status, 413)

    def test_upstream_down_gives_a_clear_502_in_the_pages_error_format(self):
        h = Harness(gateway_port=1, key=self.mock.key)
        try:
            s, j, _, _ = h.req("GET", "/strata/health")
            self.assertEqual(s, 502)
            self.assertIn("not reachable", j["error"]["message"])
            s, j, _, _ = h.req("POST", "/strata/v1/chat/completions", {"stream": True, "messages": []})
            self.assertEqual(s, 502)
        finally:
            h.close()

    def test_upstream_error_status_and_body_pass_through(self):
        s, h, b = self.post("/strata/v1/chat/completions", {"model": "m", "stream": True, "messages": [{"role": "user", "content": "ERR now"}]})
        self.assertEqual(s, 500)
        self.assertEqual(json.loads(b)["error"]["message"], "engine exploded")


class TestSse(Base):
    def read_events(self, resp, until_done=True):
        out = []
        while True:
            line = resp.readline()
            if not line:
                break
            out.append((time.monotonic(), line))
            if until_done and line.strip() == b"data: [DONE]":
                break
        return out

    def test_stream_passthrough_with_reasoning_tools_usage(self):
        c, r = self.raw("POST", "/strata/v1/chat/completions", {"model": "m", "stream": True, "messages": [{"role": "user", "content": "hello TOOL"}]})
        self.assertEqual(r.status, 200)
        self.assertIn("text/event-stream", r.getheader("Content-Type"))
        self.assertEqual(r.getheader("Connection"), "close")
        ev = self.read_events(r)
        c.close()
        data = [json.loads(l[1][5:]) for l in ev if l[1].startswith(b"data:") and b"[DONE]" not in l[1]]
        self.assertTrue(any(d.get("choices") and d["choices"][0]["delta"].get("reasoning_content") for d in data))
        self.assertTrue(any(d.get("strata_mcp", {}).get("tool") == "fetch_webpage" for d in data))
        self.assertTrue(any("ünï" in json.dumps(d, ensure_ascii=False) for d in data))
        self.assertEqual([d for d in data if d.get("usage")][0]["usage"]["completion_tokens"], 11)
        self.assertIn(b": keep-alive\n", [l[1] for l in ev])
        sent = [r for r in self.mock.requests if r[1] == "/v1/chat/completions"][0]
        self.assertEqual(sent[3]["messages"][0]["content"], "hello TOOL")
        self.assertEqual(sent[2], f"Bearer {self.mock.key}")

    def test_gateway_trace_becomes_strata_tool_events_and_original_chunk_is_kept(self):
        c, r = self.raw("POST", "/strata/v1/chat/completions", {"model": "m", "stream": True, "messages": [{"role": "user", "content": "x GWTRACE"}]})
        ev = self.read_events(r)
        c.close()
        data = [json.loads(l[1][5:]) for l in ev if l[1].startswith(b"data:") and b"[DONE]" not in l[1]]
        mcp = [d["strata_mcp"] for d in data if "strata_mcp" in d]
        self.assertEqual([(e["event"], e["id"]) for e in mcp], [("call", "gw-1"), ("result", "gw-1"), ("call", "gw-2"), ("result", "gw-2")])
        self.assertEqual(mcp[0]["tool"], "fetch_webpage")
        self.assertEqual(mcp[0]["arguments"], {"url": "https://example.com"})
        self.assertTrue(mcp[1]["ok"]); self.assertEqual(mcp[1]["ms"], 94); self.assertEqual(mcp[1]["chars"], 662)
        self.assertFalse(mcp[3]["ok"]); self.assertEqual(mcp[3]["text"], "boom")
        gw = [d for d in data if "gateway" in d]
        self.assertEqual(len(gw), 1, "the original gateway chunk is forwarded unchanged")
        self.assertEqual(gw[0]["gateway"]["rounds"], 2)
        idx = [i for i, d in enumerate(data) if "strata_mcp" in d]
        self.assertLess(max(idx), data.index(gw[0]), "events come before the final chunk")

    def test_no_gateway_chunk_means_no_synthetic_events(self):
        c, r = self.raw("POST", "/strata/v1/chat/completions", {"model": "m", "stream": True, "messages": [{"role": "user", "content": "plain"}]})
        ev = self.read_events(r)
        c.close()
        self.assertFalse(any(b"strata_mcp" in l[1] for l in ev))

    def test_events_arrive_while_the_upstream_is_still_generating(self):
        self.mock.gate.clear()                                       # the model stalls after the first half of the answer
        c, r = self.raw("POST", "/strata/v1/chat/completions", {"model": "m", "stream": True, "messages": [{"role": "user", "content": "SLOW please"}]})
        first = []
        t0 = time.monotonic()
        while len(first) < 2:
            line = r.readline()
            self.assertTrue(line, "stream ended early")
            if line.startswith(b"data:"):
                first.append(json.loads(line[5:]))
        got_at = time.monotonic() - t0
        self.assertLess(got_at, 5, "events must not be buffered until the end")
        self.assertFalse(self.mock.gate.is_set())                    # ... and the upstream really is still mid-answer
        text = "".join((d["choices"][0]["delta"].get("content") or "") for d in first if d.get("choices"))
        self.assertIn("echo: SLOW please", text)
        self.assertFalse(self.mock.gate.is_set())
        self.mock.gate.set()
        rest = self.read_events(r)
        c.close()
        self.assertTrue(any(b"(done)" in l[1] for l in rest))

    def test_browser_disconnect_closes_the_upstream_stream(self):
        before = self.mock.closed_streams
        self.mock.gate.clear()
        self.mock.stream_started.clear()
        c, r = self.raw("POST", "/strata/v1/chat/completions", {"model": "m", "stream": True, "messages": [{"role": "user", "content": "SLOW ABORT"}]})
        r.readline()
        r.close()                                                    # the browser's Stop (AbortController): the socket goes away
        c.close()
        time.sleep(0.3)
        self.mock.gate.set()
        for _ in range(60):
            if self.mock.closed_streams > before:
                break
            time.sleep(0.1)
        self.assertGreater(self.mock.closed_streams, before, "the upstream connection must be closed when the browser leaves")

    def test_upstream_stall_ends_with_an_error_event_not_a_silent_cut(self):
        h = Harness(gateway_port=self.mock.port, key=self.mock.key)
        try:
            h.client.read_timeout = 1.0
            self.mock.gate.clear()
            c = http.client.HTTPConnection("127.0.0.1", h.port, timeout=30)
            c.request("POST", "/strata/v1/chat/completions", json.dumps({"model": "m", "stream": True, "messages": [{"role": "user", "content": "SLOW stall"}]}),
                      {"Host": f"127.0.0.1:{h.port}", "Cookie": h.cookie, "X-CSRF-Token": h.csrf, "Content-Type": "application/json"})
            r = c.getresponse()
            lines = []
            while True:
                l = r.readline()
                if not l:
                    break
                lines.append(l)
            c.close()
            self.assertTrue(any(b'"error"' in l and b"incomplete" in l for l in lines), lines[-3:])
        finally:
            self.mock.gate.set()
            h.close()

    def test_non_stream_chat_passes_through(self):
        s, h, b = self.post("/strata/v1/chat/completions", {"model": "m", "stream": False, "messages": [{"role": "user", "content": "plain"}]})
        self.assertEqual(s, 200)
        self.assertEqual(json.loads(b)["choices"][0]["message"]["content"], "echo: plain")

    def test_many_parallel_streams(self):
        import threading
        res = []

        def one(i):
            c, r = self.raw("POST", "/strata/v1/chat/completions", {"model": "m", "stream": True, "messages": [{"role": "user", "content": f"q{i}"}]})
            ev = self.read_events(r)
            c.close()
            res.append(any(f"echo: q{i}".encode() in l[1] for l in ev))
        ts = [threading.Thread(target=one, args=(i,)) for i in range(8)]
        [t.start() for t in ts]
        [t.join(30) for t in ts]
        self.assertEqual(res, [True] * 8)


class TestKeyRefresh(unittest.TestCase):
    def test_injected_key_is_refreshed_once_on_401(self):
        import upstream
        mock = MockStrata(key="fresh-key-0000-1111")

        class Keys(upstream.StaticKeyProvider):
            def __init__(self):
                super().__init__("stale-key-xxxxxxxx")
                self.n = 0

            def invalidate(self):
                self.n += 1
                self._key = "fresh-key-0000-1111"
        keys = Keys()
        h = Harness(gateway_port=mock.port, keys=keys)
        try:
            s, j, _, _ = h.req("GET", "/strata/metrics")
            self.assertEqual((s, keys.n), (200, 1))
            s, j, _, _ = h.req("GET", "/strata/metrics")
            self.assertEqual((s, keys.n), (200, 1))
        finally:
            h.close()
            mock.stop()


if __name__ == "__main__":
    unittest.main()
