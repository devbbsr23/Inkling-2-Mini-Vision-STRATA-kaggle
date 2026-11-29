"""Check an OpenAI-compatible endpoint (default: the STRATA server through the SSH forward) - read-only, no side effects.

  python tools/check_openai_endpoint.py                          # http://127.0.0.1:18080/v1
  python tools/check_openai_endpoint.py --base-url http://127.0.0.1:18090/v1   # with the web-tool gateway

The key comes from the environment variable OPENAI_API_KEY if set, otherwise from the approved note command
(api_key_view_command_for_me.txt next to this repo). It is kept in memory and never printed.
"""
import argparse, json, os, sys
import http.client
from pathlib import Path
from urllib.parse import urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "chat_manager"))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default=os.environ.get("OPENAI_BASE_URL", "http://127.0.0.1:18080/v1"))
    ap.add_argument("--model", default=None)
    ap.add_argument("--no-chat", action="store_true", help="only list models")
    a = ap.parse_args()
    u = urlparse(a.base_url)
    if u.scheme != "http" or u.hostname not in ("127.0.0.1", "localhost", "::1"):
        sys.exit("refusing: only loopback http base URLs are supported (the API key must not leave this PC)")
    key = os.environ.get("OPENAI_API_KEY")
    if not key:
        import upstream
        kp = upstream.NoteKeyProvider(upstream.NOTE_FILE_DEFAULT)
        if not kp.ensure():
            sys.exit("no API key: set OPENAI_API_KEY or create api_key_view_command_for_me.txt (see .example)")
        key = kp.get() if hasattr(kp, "get") else kp.key()
    base = u.path.rstrip("/")

    def call(method, path, body=None):
        c = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=120)
        c.request(method, base + path, json.dumps(body) if body is not None else None,
                  {"Authorization": "Bearer " + key, "Content-Type": "application/json"})
        r = c.getresponse(); return r.status, r.read()

    st, d = call("GET", "/models")
    print("GET  %s/models -> %s" % (a.base_url, st))
    if st != 200:
        sys.exit("FAIL: " + d[:200].decode("utf-8", "replace").replace(key, "***"))
    ids = [m.get("id") for m in json.loads(d).get("data", [])]
    print("models:", ids)
    if a.no_chat:
        return
    model = a.model or (ids[0] if ids else "default")
    st, d = call("POST", "/chat/completions", {"model": model, "max_tokens": 40,
                                                "messages": [{"role": "user", "content": "Reply with exactly: ok"}]})
    print("POST %s/chat/completions -> %s" % (a.base_url, st))
    if st != 200:
        sys.exit("FAIL: " + d[:200].decode("utf-8", "replace").replace(key, "***"))
    print("reply:", (json.loads(d)["choices"][0]["message"].get("content") or "").strip()[:80])
    print("RESULT: OK")


if __name__ == "__main__":
    main()
