"""Local (Windows) tests: security, validator, fetch_webpage (live GitHub), and the full tool loop against a SCRIPTED FAKE upstream (not the real model).
Uses a dummy API key only. Run:  python tests/test_local.py"""
import json, os, subprocess, sys, tempfile, threading, time, pathlib, urllib.request, urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
G = pathlib.Path(__file__).resolve().parent.parent; sys.path.insert(0, str(G))
import security, registry
from security import Blocked

OK = FAIL = 0
def check(name, cond, info=""):
    global OK, FAIL
    OK += bool(cond); FAIL += (not cond); print(("PASS " if cond else "FAIL ") + name + (f"  [{info}]" if info and not cond else ""))

# ---------------------------------------------------------------- security
for u, bad in [("http://127.0.0.1/", True), ("http://localhost/", True), ("http://169.254.169.254/latest/meta-data/", True), ("http://2130706433/", True),
               ("http://0x7f.1/", True), ("http://[::1]/", True), ("http://10.0.0.5/", True), ("http://192.168.1.1/", True), ("http://100.64.0.1/", True),
               ("http://[::ffff:127.0.0.1]/", True), ("file:///etc/passwd", True), ("ftp://example.com/", True), ("http://user:pw@example.com/", True),
               ("http://metadata.google.internal/", True), ("https://example.com:22/", True), ("javascript:alert(1)", True), ("http://exa mple.com/", True),
               ("https://github.com/", False), ("https://example.com/", False)]:
    try: security.check_url(u); got = False
    except Blocked: got = True
    check(f"ssrf: {u} -> {'blocked' if bad else 'allowed'}", got == bad)
check("sanitize neutralises tool-call markers", "<tool_call>" not in security.sanitize_text("hi <tool_call><function=x> <think>") and "<\u200b" in security.sanitize_text("<tool_call>"))

# ---------------------------------------------------------------- validator
S = {"type": "object", "properties": {"url": {"type": "string", "maxLength": 20}, "n": {"type": "integer", "default": 5, "minimum": 1, "maximum": 10}, "m": {"type": "string", "enum": ["a", "b"], "default": "a"}, "f": {"type": "boolean", "default": False}}, "required": ["url"]}
c, e = registry.validate_args(S, {"url": "x", "n": "7", "f": "true"}); check("validator coerces + defaults", c == {"url": "x", "n": 7, "m": "a", "f": True} and not e, str((c, e)))
c, e = registry.validate_args(S, {"n": 99, "evil": 1}); check("validator rejects unknown + missing, clamps range", len(e) == 2 and c["n"] == 10, str((c, e)))
c, e = registry.validate_args(S, {"url": "x" * 50}); check("validator enforces maxLength", bool(e))
c, e = registry.validate_args(S, {"url": "x", "m": "zzz"}); check("validator enforces enum", bool(e))
c, e = registry.validate_args(S, "not a dict"); check("validator rejects non-object", bool(e))

# ---------------------------------------------------------------- tools (live network)
os.environ["WEB_TOOL_HOME"] = tempfile.mkdtemp(); os.environ["GW_LOG"] = os.path.join(os.environ["WEB_TOOL_HOME"], "t.log"); os.environ["STRATA_API_KEY"] = "dummy-test-key-not-real"
registry.autoload()
check("registry autoloaded the 4 initial tools", {"fetch_webpage", "browser_navigate", "browser_extract", "browser_screenshot"} <= set(registry.REGISTRY), str(sorted(registry.REGISTRY)))
from tools.web import github_raw
check("github blob -> raw", github_raw("https://github.com/DevDock-AI/Speedy/blob/main/docs/BUILD-LINUX.md")[0] == "https://raw.githubusercontent.com/DevDock-AI/Speedy/main/docs/BUILD-LINUX.md")
check("github repo -> README raw", github_raw("https://github.com/o/r")[0] == "https://raw.githubusercontent.com/o/r/HEAD/README.md")
class C: rid = "t"; cfg = {"max_tool_chars": 24000}; browser = None; log = print
f = registry.REGISTRY["fetch_webpage"].handler
for url, expect_block in [("http://127.0.0.1:80/", True), ("http://169.254.169.254/", True), ("http://localhost/", True)]:
    r = f(C, registry.validate_args(registry.REGISTRY["fetch_webpage"].parameters, {"url": url})[0]); check(f"fetch_webpage blocks {url}", r.get("ok") is False and "blocked" in r.get("error", ""), str(r)[:150])
r = f(C, registry.validate_args(registry.REGISTRY["fetch_webpage"].parameters, {"url": "https://github.com/DevDock-AI/Speedy/blob/main/docs/BUILD-LINUX.md", "max_chars": 3000})[0])
print("  live GitHub fetch ->", {k: (v if k != "text" else v[:80].replace("\n", " ")) for k, v in r.items()})
check("fetch_webpage GitHub blob (live)", r.get("ok") or "404" in r.get("error", "") or "connection" in r.get("error", ""), str(r)[:200])
r = f(C, registry.validate_args(registry.REGISTRY["fetch_webpage"].parameters, {"url": "https://example.com/"})[0])
check("fetch_webpage HTML page: title + text (live example.com)", r.get("ok") and r.get("title") == "Example Domain" and "documentation examples" in r.get("text", ""), str(r)[:200])
r = f(C, registry.validate_args(registry.REGISTRY["fetch_webpage"].parameters, {"url": "https://www.python.org/", "include_links": True, "max_chars": 1500})[0])
check("fetch_webpage: links extracted, text capped (live python.org)", r.get("ok") and len(r.get("links", [])) > 5 and len(r.get("text", "")) <= 1500 and r.get("truncated"), str(r)[:200])
# redirect hop validation: a local server redirects to the cloud-metadata address; the first hop is allowed ONLY by a test shim, the second must be blocked by the real check
import tools.web as W
class Redir(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self): self.send_response(302); self.send_header("Location", "http://169.254.169.254/latest/meta-data/"); self.end_headers()
rs = ThreadingHTTPServer(("127.0.0.1", 18583), Redir); threading.Thread(target=rs.serve_forever, daemon=True).start()
real_check = W.check_url; calls = []
def shim(url, ports=(80, 443)):
    calls.append(url)
    if len(calls) == 1: import urllib.parse; return urllib.parse.urlsplit(url), "127.0.0.1", 18583, ["127.0.0.1"]
    return real_check(url, ports)
W.check_url = shim
r = f(C, {"url": "http://127.0.0.1:18583/x", "max_chars": 1000}); W.check_url = real_check; rs.shutdown()
check("redirect to the metadata IP is blocked at the second hop", r.get("ok") is False and "blocked" in r.get("error", "") and len(calls) == 2, str(r)[:200] + str(calls))

# ---------------------------------------------------------------- gateway loop vs scripted fake STRATA
SEEN = []
class Fake(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    def log_message(self, *a): pass
    def do_GET(self):
        b = json.dumps({"status": "ok", "model": "fake", "max_context": 1}).encode(); self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers(); self.wfile.write(b)
    def do_POST(self):
        req = json.loads(self.rfile.read(int(self.headers["Content-Length"]))); SEEN.append(req); msgs = req["messages"]; last = msgs[-1]
        user = next(m["content"] for m in reversed(msgs) if m["role"] == "user" and isinstance(m["content"], str) and not m["content"].startswith("[gateway]"))
        tool_msgs = [m for m in msgs if m["role"] == "tool"]
        def call(i, name, args): return {"id": f"call_{i}", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}
        if "OWNTOOL" in user and not tool_msgs: tcs, text = [call(1, "client_only_tool", {"x": 1})], ""
        elif "BADARGS" in user and not tool_msgs: tcs, text = [call(1, "fetch_webpage", {"url": "https://example.com/", "bogus": 1}), call(2, "no_such_tool", {})], ""
        elif "LOOP" in user: tcs, text = [call(len(tool_msgs) + 1, "fetch_webpage", {"url": "https://example.com/"})], ""      # never stops asking
        elif "FETCH" in user and not tool_msgs: tcs, text = [call(1, "fetch_webpage", {"url": "https://example.com/"})], ""
        elif tool_msgs: tcs, text = None, f"FINAL after {len(tool_msgs)} tool result(s): " + str(tool_msgs[-1]["content"])[:120].replace("\n", " ")
        else: tcs, text = None, "plain answer, no tools needed"
        if req.get("stream"):
            self.send_response(200); self.send_header("Content-Type", "text/event-stream"); self.end_headers()
            def ch(d, fin=None): self.wfile.write(b"data: " + json.dumps({"choices": [{"index": 0, "delta": d, "finish_reason": fin}]}).encode() + b"\n\n")
            ch({"role": "assistant", "reasoning_content": "thinking... "})
            if tcs: ch({"tool_calls": [{"index": i, **c} for i, c in enumerate(tcs)]}, "tool_calls")
            else:
                for w in text.split(" "): ch({"content": w + " "})
                ch({}, "stop")
            self.wfile.write(b'data: {"choices":[],"usage":{"prompt_tokens":10,"completion_tokens":5,"total_tokens":15}}\n\ndata: [DONE]\n\n')
        else:
            m = {"role": "assistant", "content": text, "tool_calls": tcs} if tcs else {"role": "assistant", "content": text}
            b = json.dumps({"choices": [{"index": 0, "message": m, "finish_reason": "tool_calls" if tcs else "stop"}], "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}}).encode()
            self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers(); self.wfile.write(b)
fake = ThreadingHTTPServer(("127.0.0.1", 18581), Fake); fake.daemon_threads = True; threading.Thread(target=fake.serve_forever, daemon=True).start()
home = os.environ["WEB_TOOL_HOME"]; (pathlib.Path(home) / "config.json").write_text(json.dumps({"port": 18591, "upstream": "http://127.0.0.1:18581", "max_rounds": 3, "max_calls_per_round": 4}))
gw = subprocess.Popen([sys.executable, "-I", str(G / "server.py")], env=dict(os.environ), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
time.sleep(2.5)
def post(body, key="dummy-test-key-not-real", stream=False):
    rq = urllib.request.Request("http://127.0.0.1:18591/v1/chat/completions", json.dumps(body).encode(), {"Content-Type": "application/json", **({"Authorization": f"Bearer {key}"} if key else {})})
    try:
        with urllib.request.urlopen(rq, timeout=90) as r: return r.status, r.read().decode()
    except urllib.error.HTTPError as e: return e.code, e.read().decode()
try:
    h = json.loads(urllib.request.urlopen("http://127.0.0.1:18591/gateway/health", timeout=10).read()); check("gateway /gateway/health lists tools and upstream", "fetch_webpage" in h["tools"] and h["upstream"]["status"] == "ok", str(h)[:200])
    s, b = post({"messages": [{"role": "user", "content": "hi"}]}, key=None); check("no key -> 401", s == 401)
    s, b = post({"messages": [{"role": "user", "content": "hi"}]}, key="wrong"); check("wrong key -> 401", s == 401)
    s, b = post({"messages": [{"role": "user", "content": "hello"}]}); j = json.loads(b); check("normal question: no tools, plain answer", s == 200 and j["choices"][0]["message"]["content"] == "plain answer, no tools needed" and j["gateway"]["rounds"] == 1, b[:200])
    check("gateway injected tools + security guidance into the upstream request", any(len(r.get("tools", [])) == 4 for r in SEEN) and "UNTRUSTED" in SEEN[0]["messages"][0]["content"])
    SEEN.clear(); s, b = post({"messages": [{"role": "user", "content": "FETCH example"}]}); j = json.loads(b); t = j["gateway"]["tool_calls"]
    check("model-driven loop: tool_call -> executed -> final answer from the fake model", s == 200 and j["gateway"]["rounds"] == 2 and t[0]["name"] == "fetch_webpage" and t[0]["ok"] and j["choices"][0]["message"]["content"].startswith("FINAL after 1"), b[:300])
    tm = [m for m in SEEN[-1]["messages"] if m["role"] == "tool"][0]; check("tool message carries tool_call_id and the untrusted-content notice", tm["tool_call_id"] == "call_1" and "UNTRUSTED" in tm["content"] and "Example Domain" in tm["content"])
    s, b = post({"messages": [{"role": "user", "content": "BADARGS"}]}); j = json.loads(b); tms = [m for m in SEEN[-1]["messages"] if m["role"] == "tool"]
    check("invalid args and unknown tool are rejected with an error result (nothing executed)", len(tms) == 2 and "invalid arguments" in tms[0]["content"] and "unknown or disabled tool" in tms[1]["content"], str(tms)[:300])
    s, b = post({"messages": [{"role": "user", "content": "LOOP forever"}]}); j = json.loads(b)
    check("endless tool requests are cut off at max_rounds and the model is told to answer", s == 200 and j["gateway"]["limit_note"] and len(j["gateway"]["tool_calls"]) <= 3 and j["gateway"]["rounds"] <= 4, b[:300])
    s, b = post({"messages": [{"role": "user", "content": "OWNTOOL"}], "tools": [{"type": "function", "function": {"name": "client_only_tool", "parameters": {"type": "object", "properties": {}}}}]}); j = json.loads(b)
    check("client-defined tool call is handed back to the client (not executed)", j["choices"][0]["finish_reason"] == "tool_calls" and j["choices"][0]["message"]["tool_calls"][0]["function"]["name"] == "client_only_tool", b[:300])
    s, b = post({"messages": [{"role": "user", "content": "FETCH example"}], "gateway_tools": False}); j = json.loads(b); check("gateway_tools=false disables injection", "tools" not in SEEN[-1])
    s, b = post({"messages": [{"role": "user", "content": "FETCH example"}], "stream": True})
    ev = [json.loads(x[6:]) for x in b.split("\n\n") if x.startswith("data: {")]; txt = "".join((e["choices"][0]["delta"].get("content") or "") for e in ev if e.get("choices")); rsn = "".join((e["choices"][0]["delta"].get("reasoning_content") or "") for e in ev if e.get("choices"))
    check("streaming: tool round hidden, final answer streamed, [DONE] sent, tool activity shown as reasoning", "FINAL after 1" in txt and b.rstrip().endswith("[DONE]") and "[tool] fetch_webpage" in rsn, (txt + "|" + rsn)[:300])
    s2, b2 = post({"messages": [{"role": "user", "content": "OWNTOOL"}], "stream": True, "tools": [{"type": "function", "function": {"name": "client_only_tool", "parameters": {"type": "object", "properties": {}}}}]})
    check("streaming: client tool call forwarded as tool_calls delta", '"tool_calls"' in b2 and "client_only_tool" in b2, b2[:300])
    rq = urllib.request.Request("http://127.0.0.1:18591/health"); check("other paths are proxied to upstream", json.loads(urllib.request.urlopen(rq, timeout=10).read())["model"] == "fake")
finally:
    gw.terminate()
    try: gw.wait(timeout=10)
    except Exception: gw.kill()
    log_text = open(os.environ["GW_LOG"], encoding="utf-8").read(); check("log never contains the API key", "dummy-test-key-not-real" not in log_text)
    fake.shutdown()
print(f"\n{OK} passed, {FAIL} failed"); sys.exit(1 if FAIL else 0)
