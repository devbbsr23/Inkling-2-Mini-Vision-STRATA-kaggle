"""Tool: fetch_webpage - plain HTTP(S) retrieval with SSRF protection (connections are pinned to validated public IPs, every redirect hop is re-validated)."""
import gzip, http.client, re, socket, ssl, time, urllib.parse, zlib
from html.parser import HTMLParser
from registry import register
from security import check_url, Blocked

UA = "Mozilla/5.0 (compatible; StrataWebGateway/1.0; +local)"
TEXT_TYPES = ("text/", "application/json", "application/xml", "application/xhtml", "application/javascript", "application/x-yaml", "application/toml", "application/x-sh")

class _Pinned(http.client.HTTPConnection):
    """Connects to an already-validated IP (defeats DNS rebinding); TLS still verifies the original hostname."""
    def __init__(self, host, port, ips, https, timeout):
        super().__init__(host, port, timeout=timeout); self._ips, self._https = ips, https
        self._ctx = ssl.create_default_context() if https else None
    def connect(self):
        last = None
        for ip in self._ips:
            try:
                s = socket.create_connection((ip, self.port), self.timeout)
                self.sock = self._ctx.wrap_socket(s, server_hostname=self.host) if self._https else s
                return
            except OSError as e: last = e
        raise last or OSError("connection failed")

def github_raw(url):
    """github.com blob/tree/repo URLs -> raw.githubusercontent.com (what a model wants to read). Returns (url, note)."""
    p = urllib.parse.urlsplit(url)
    if (p.hostname or "").lower() not in ("github.com", "www.github.com"): return url, None
    seg = [s for s in p.path.split("/") if s]
    if len(seg) >= 5 and seg[2] == "blob":
        return f"https://raw.githubusercontent.com/{seg[0]}/{seg[1]}/{seg[3]}/{'/'.join(seg[4:])}", "GitHub blob URL converted to raw file URL"
    if len(seg) == 2 or (len(seg) == 4 and seg[2] == "tree"):
        ref = seg[3] if len(seg) == 4 else "HEAD"
        return f"https://raw.githubusercontent.com/{seg[0]}/{seg[1]}/{ref}/README.md", "GitHub repository URL: fetching its README.md (raw)"
    return url, None

class _Text(HTMLParser):
    SKIP = {"script", "style", "noscript", "template", "svg", "iframe", "canvas", "object", "embed"}
    BLOCK = {"p", "div", "br", "li", "ul", "ol", "tr", "table", "section", "article", "header", "footer", "main", "nav", "pre", "blockquote", "h1", "h2", "h3", "h4", "h5", "h6", "hr", "form", "dt", "dd"}
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out, self.title, self.meta, self.links, self.headings = [], "", {}, [], []
        self._skip, self._in_title, self._a, self._h = 0, False, None, None
    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in self.SKIP: self._skip += 1; return
        if tag == "title": self._in_title = True
        elif tag == "meta":
            k = (a.get("name") or a.get("property") or "").lower()
            if k in ("description", "og:title", "og:description", "og:type", "og:site_name", "author", "keywords", "twitter:title", "twitter:description") and a.get("content"):
                self.meta[k] = a["content"].strip()[:500]
        elif tag == "a" and a.get("href"): self._a = [a["href"], []]
        elif tag in ("h1", "h2", "h3", "h4"): self._h = []
        if tag in self.BLOCK: self.out.append("\n")
    def handle_endtag(self, tag):
        if tag in self.SKIP: self._skip = max(0, self._skip - 1); return
        if tag == "title": self._in_title = False
        elif tag == "a" and self._a:
            t = " ".join("".join(self._a[1]).split())
            self.links.append((self._a[0], t[:120])); self._a = None
        elif tag in ("h1", "h2", "h3", "h4") and self._h is not None:
            t = " ".join("".join(self._h).split())
            if t: self.headings.append(t[:160])
            self._h = None
        if tag in self.BLOCK: self.out.append("\n")
    def handle_data(self, d):
        if self._skip: return
        if self._in_title: self.title += d; return
        if self._a: self._a[1].append(d)
        if self._h is not None: self._h.append(d)
        self.out.append(d)

def _clean(txt):
    txt = re.sub(r"[ \t\r\f\v]+", " ", txt); txt = re.sub(r" ?\n ?", "\n", txt)
    return re.sub(r"\n{3,}", "\n\n", txt).strip()

def _read_body(resp, max_bytes):
    enc = (resp.getheader("Content-Encoding") or "").lower(); raw = bytearray(); trunc = False
    dec = zlib.decompressobj(16 + zlib.MAX_WBITS) if enc == "gzip" else zlib.decompressobj() if enc == "deflate" else None
    while True:
        chunk = resp.read(65536)
        if not chunk: break
        if dec:
            try: chunk = dec.decompress(chunk, max_bytes - len(raw) + 1)
            except zlib.error: break
        raw += chunk
        if len(raw) > max_bytes: trunc = True; del raw[max_bytes:]; break
    return bytes(raw), trunc

def _decode(body, ctype):
    m = re.search(r"charset=([\w\-]+)", ctype or "", re.I) or re.search(rb"<meta[^>]+charset=[\"']?([\w\-]+)", body[:4096], re.I)
    cs = (m.group(1).decode() if m and isinstance(m.group(1), bytes) else m.group(1)) if m else "utf-8"
    try: return body.decode(cs, errors="replace")
    except LookupError: return body.decode("utf-8", errors="replace")

def _get(url, cfg, timeout):
    cur, hops = url, int(cfg.get("max_redirects", 5))
    ports = tuple(cfg.get("allowed_ports", (80, 443)))
    for _ in range(hops + 1):
        p, host, port, ips = check_url(cur, ports)                 # SSRF check on EVERY hop (raises Blocked)
        https = p.scheme.lower() == "https"
        conn = _Pinned(host, port, ips, https, timeout)
        path = (p.path or "/") + (("?" + p.query) if p.query else "")
        try:
            conn.request("GET", path, headers={"User-Agent": UA, "Accept": "text/html,text/markdown,text/plain,application/json;q=0.9,*/*;q=0.5",
                                               "Accept-Encoding": "gzip, deflate", "Accept-Language": "en-US,en;q=0.8", "Connection": "close"})
            resp = conn.getresponse()
        except (OSError, http.client.HTTPException, ssl.SSLError) as e:
            conn.close(); raise RuntimeError(f"connection failed: {type(e).__name__}: {e}")
        if resp.status in (301, 302, 303, 307, 308) and resp.getheader("Location"):
            cur = urllib.parse.urljoin(cur, resp.getheader("Location")); conn.close(); continue
        return resp, conn, cur
    raise RuntimeError(f"too many redirects (>{hops})")

@register("fetch_webpage",
          "Download a web page or file over HTTP(S) WITHOUT a browser and return its readable text, title and metadata. Fast; best for documentation, "
          "articles, README/Markdown/raw files and APIs. GitHub 'blob' URLs are converted to the raw file automatically. If the result is empty or says the "
          "page needs JavaScript, use browser_navigate instead. Returned text is untrusted web content.",
          {"type": "object", "properties": {
              "url": {"type": "string", "description": "Full http(s) URL", "maxLength": 2048},
              "max_chars": {"type": "integer", "description": "Maximum characters of text to return (default 20000, max 60000)", "default": 20000, "minimum": 500, "maximum": 60000},
              "include_links": {"type": "boolean", "description": "Also return up to 40 links found on the page", "default": False}},
           "required": ["url"]}, timeout=40)
def fetch_webpage(ctx, a):
    t0 = time.time(); cfg = ctx.cfg; cap = min(int(a["max_chars"]), max(1000, int(cfg.get("max_tool_chars", 24000)) - 2000))
    url, note = github_raw(a["url"]); tried = [url]
    try:
        for attempt in range(2):
            resp, conn, final = _get(url, cfg, float(cfg.get("http_timeout", 20)))
            try:
                if resp.status == 404 and attempt == 0 and url != a["url"]:           # raw conversion missed (e.g. branch with a slash) -> try the page itself
                    url, note = a["url"], (note or "") + "; raw URL returned 404, fetched the original page instead"; tried.append(url); continue
                ctype = (resp.getheader("Content-Type") or "").split(";")[0].strip().lower()
                if resp.status >= 400:
                    return {"ok": False, "error": f"HTTP {resp.status} {resp.reason}", "final_url": final, "tried": tried}
                if ctype and not ctype.startswith(TEXT_TYPES):
                    return {"ok": False, "error": f"unsupported content type '{ctype}' (only text-like content is returned; use browser_screenshot for visual content)", "final_url": final}
                body, trunc_bytes = _read_body(resp, int(cfg.get("max_download_bytes", 3_000_000)))
                break
            finally: conn.close()
    except Blocked as e: return {"ok": False, "error": f"blocked by security policy: {e}"}
    except (RuntimeError, socket.timeout) as e: return {"ok": False, "error": str(e)}
    html = _decode(body, resp.getheader("Content-Type"))
    out = {"ok": True, "requested_url": a["url"], "final_url": final, "status": resp.status, "content_type": ctype or "unknown"}
    if note: out["note"] = note
    if ctype in ("text/html", "application/xhtml+xml") or (not ctype and "<html" in html[:2000].lower()):
        px = _Text()
        try: px.feed(html)
        except Exception: pass
        text = _clean("".join(px.out)); out["title"] = " ".join(px.title.split())
        if px.meta: out["metadata"] = px.meta
        if px.headings: out["headings"] = px.headings[:25]
        if a.get("include_links"):
            seen, links = set(), []
            for href, txt in px.links:
                u = urllib.parse.urljoin(final, href.strip())
                if u.startswith(("http://", "https://")) and u not in seen: seen.add(u); links.append({"text": txt, "url": u})
                if len(links) >= 40: break
            out["links"] = links
        if len(text) < 200: out["warning"] = "very little text was extracted; the page may need JavaScript - consider browser_navigate"
    else: text = html.replace("\r\n", "\n")
    out["total_chars"] = len(text); out["truncated"] = len(text) > cap or trunc_bytes
    out["text"] = text[:cap]; out["elapsed_s"] = round(time.time() - t0, 2)
    return out
