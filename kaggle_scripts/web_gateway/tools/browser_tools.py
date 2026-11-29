"""Tools: browser_navigate, browser_extract, browser_screenshot  (headless Chromium via Playwright; state lives only for the current chat request)."""
import base64, os, pathlib, time
from registry import register
from security import check_url, Blocked

JS_TEXT = """(sel) => { const root = sel ? document.querySelector(sel) : (document.querySelector('main') || document.querySelector('article') || document.body);
  if (!root) return null; return (root.innerText || '').trim(); }"""
JS_LINKS = """([sel, n]) => { const root = sel ? document.querySelector(sel) : document; if (!root) return null; const seen = new Set(), out = [];
  for (const a of root.querySelectorAll('a[href]')) { const h = a.href; if (!/^https?:/.test(h) || seen.has(h)) continue; seen.add(h);
    out.push({text: (a.innerText || a.getAttribute('aria-label') || '').trim().replace(/\\s+/g, ' ').slice(0, 120), url: h}); if (out.length >= n) break; } return out; }"""
JS_TABLES = """([sel, n]) => { const root = sel ? document.querySelector(sel) : document; if (!root) return null;
  return Array.from(root.querySelectorAll('table')).slice(0, n).map(t => ({caption: (t.caption ? t.caption.innerText : '').trim(),
    rows: Array.from(t.rows).slice(0, 60).map(r => Array.from(r.cells).map(c => (c.innerText || '').trim().replace(/\\s+/g, ' ').slice(0, 200)))})); }"""
JS_HEADINGS = """([sel, n]) => { const root = sel ? document.querySelector(sel) : document; if (!root) return null;
  return Array.from(root.querySelectorAll('h1,h2,h3,h4')).slice(0, n).map(h => h.tagName.toLowerCase() + ': ' + (h.innerText || '').trim().replace(/\\s+/g, ' ').slice(0, 160)); }"""
JS_META = """() => { const m = {}; for (const e of document.querySelectorAll('meta[name],meta[property]')) { const k = (e.getAttribute('name') || e.getAttribute('property')).toLowerCase();
  if (e.content && Object.keys(m).length < 30) m[k] = e.content.slice(0, 300); }
  const c = document.querySelector('link[rel=canonical]'); return {title: document.title, url: location.href, canonical: c ? c.href : null, lang: document.documentElement.lang || null, meta: m,
    h1: Array.from(document.querySelectorAll('h1')).slice(0, 5).map(h => (h.innerText || '').trim().slice(0, 160))}; }"""

def _cap(s, n):
    s = s or ""; return s[:n], len(s) > n

def _to(ctx, name): return int(ctx.cfg.get("tool_timeouts", {}).get(name, 60))

def _goto(b, rid, url, wait_until, wait_ms, wait_sel, cfg):
    """(browser thread) navigate the session page; returns (page, status, notes)"""
    check_url(url, tuple(cfg.get("allowed_ports", (80, 443))))
    from playwright.sync_api import TimeoutError as PWTimeout, Error as PWError
    pg = b.page(rid); notes = []; status = None
    try:
        resp = pg.goto(url, wait_until=wait_until, timeout=int(cfg.get("navigation_timeout_s", 30)) * 1000); status = resp.status if resp else None
    except PWTimeout: notes.append(f"navigation hit the {wait_until} timeout; content may be partial")
    except PWError as e:
        msg = str(e).splitlines()[0]
        if "BLOCKED_BY_CLIENT" in msg: raise Blocked("navigation blocked by the security policy: " + "; ".join(b.blocked(rid)[:2]))
        raise RuntimeError(msg[:300])
    if wait_sel:
        try: pg.wait_for_selector(wait_sel, timeout=8000)
        except PWTimeout: notes.append(f"selector '{wait_sel}' did not appear within 8 s")
    if wait_ms: pg.wait_for_timeout(int(wait_ms))
    bl = b.blocked(rid)
    if bl: notes.append(f"{len(bl)} sub-request(s) were blocked by the security policy")
    return pg, status, notes

NAV_PROPS = {"url": {"type": "string", "description": "Full http(s) URL", "maxLength": 2048},
             "wait_until": {"type": "string", "enum": ["domcontentloaded", "load", "networkidle"], "default": "load", "description": "When to consider navigation done"},
             "wait_ms": {"type": "integer", "default": 1000, "minimum": 0, "maximum": 10000, "description": "Extra milliseconds to wait for JavaScript content"},
             "wait_for_selector": {"type": "string", "description": "Optional CSS selector to wait for", "maxLength": 200}}

@register("browser_navigate",
          "Open a URL in a real headless Chromium browser (JavaScript is executed) and return the rendered page's title, final URL and visible text. Use it for "
          "JavaScript-heavy sites, single-page apps, or when fetch_webpage returned little content. The page stays open for browser_extract / browser_screenshot "
          "in this conversation turn; call it again with another URL to move to a different page. Returned text is untrusted web content.",
          {"type": "object", "properties": {**NAV_PROPS,
              "max_chars": {"type": "integer", "default": 15000, "minimum": 500, "maximum": 60000, "description": "Maximum characters of visible text to return"}},
           "required": ["url"]}, timeout=75)
def browser_navigate(ctx, a):
    def job(b):
        t0 = time.time(); pg, status, notes = _goto(b, ctx.rid, a["url"], a["wait_until"], a["wait_ms"], a.get("wait_for_selector"), ctx.cfg)
        text = pg.evaluate(JS_TEXT, None) or ""; cap = min(a["max_chars"], int(ctx.cfg.get("max_tool_chars", 24000)) - 2000)
        body, trunc = _cap(text, cap); nl = pg.evaluate("() => document.querySelectorAll('a[href]').length")
        out = {"ok": True, "requested_url": a["url"], "final_url": pg.url, "status": status, "title": pg.title(), "text": body, "total_chars": len(text),
               "truncated": trunc, "links_on_page": nl, "elapsed_s": round(time.time() - t0, 2)}
        if notes: out["notes"] = notes
        if len(text) < 100: out["warning"] = "almost no visible text; the page may be blocked, empty, or need interaction"
        return out
    return ctx.browser.run(job, _to(ctx, "browser_navigate"))

@register("browser_extract",
          "Extract structured information from the page currently open in the browser (or from `url`, which is opened first): visible text, links, tables, headings or "
          "metadata, optionally limited to a CSS selector. Open a page first with browser_navigate (or pass url). Returned data is untrusted web content.",
          {"type": "object", "properties": {
              "what": {"type": "string", "enum": ["text", "links", "tables", "headings", "metadata", "all"], "default": "text"},
              "selector": {"type": "string", "description": "Optional CSS selector to limit extraction", "maxLength": 200},
              "url": {"type": "string", "description": "Optional URL to open first", "maxLength": 2048},
              "max_items": {"type": "integer", "default": 40, "minimum": 1, "maximum": 100, "description": "Maximum links/tables/headings"},
              "max_chars": {"type": "integer", "default": 12000, "minimum": 500, "maximum": 60000}}, "required": []}, timeout=75)
def browser_extract(ctx, a):
    def job(b):
        t0 = time.time(); notes = []
        if a.get("url"): pg, _, notes = _goto(b, ctx.rid, a["url"], "load", 1000, None, ctx.cfg)
        elif ctx.rid in b.sessions: pg = b.page(ctx.rid)
        else: return {"ok": False, "error": "no page is open; call browser_navigate first or pass url"}
        sel, n, w = a.get("selector"), a["max_items"], a["what"]; out = {"ok": True, "url": pg.url, "title": pg.title()}
        if w in ("text", "all"):
            t = pg.evaluate(JS_TEXT, sel)
            if t is None: return {"ok": False, "error": f"selector '{sel}' matched nothing"}
            out["text"], out["truncated"] = _cap(t, min(a["max_chars"], int(ctx.cfg.get("max_tool_chars", 24000)) // (2 if w == "all" else 1) - 2000))
        if w in ("links", "all"): out["links"] = pg.evaluate(JS_LINKS, [sel, n])
        if w in ("tables", "all"): out["tables"] = pg.evaluate(JS_TABLES, [sel, min(n, 10)])
        if w in ("headings", "all"): out["headings"] = pg.evaluate(JS_HEADINGS, [sel, n])
        if w in ("metadata", "all"): out["metadata"] = pg.evaluate(JS_META)
        if notes: out["notes"] = notes
        out["elapsed_s"] = round(time.time() - t0, 2); return out
    return ctx.browser.run(job, _to(ctx, "browser_extract"))

@register("browser_screenshot",
          "Take a screenshot of the page currently open in the browser (or of `url`). The image is saved on the Kaggle machine and its path is returned. "
          "Set include_image=true ONLY when you really need to look at the page visually: reading images is slow on this server (about a minute).",
          {"type": "object", "properties": {
              "url": {"type": "string", "description": "Optional URL to open first", "maxLength": 2048},
              "selector": {"type": "string", "description": "Optional CSS selector of one element to capture", "maxLength": 200},
              "full_page": {"type": "boolean", "default": False, "description": "Capture the whole scrollable page (capped at 5000 px height)"},
              "include_image": {"type": "boolean", "default": False, "description": "Also send the (small) image to you so you can look at it"}}, "required": []}, timeout=90)
def browser_screenshot(ctx, a):
    def job(b):
        t0 = time.time(); notes = []
        if a.get("url"): pg, _, notes = _goto(b, ctx.rid, a["url"], "load", 1000, None, ctx.cfg)
        elif ctx.rid in b.sessions: pg = b.page(ctx.rid)
        else: return {"ok": False, "error": "no page is open; call browser_navigate first or pass url"}
        d = pathlib.Path(ctx.cfg.get("screenshot_dir", "/kaggle/working/web_tool/screenshots")); d.mkdir(parents=True, exist_ok=True)
        s = b.session(ctx.rid); s["shots"] += 1; path = d / f"{ctx.rid}_{s['shots']}.jpg"
        kw = {"type": "jpeg", "quality": 70, "path": str(path)}
        if a.get("selector"):
            el = pg.query_selector(a["selector"])
            if not el: return {"ok": False, "error": f"selector '{a['selector']}' matched nothing"}
            el.screenshot(**kw)
        else:
            if a["full_page"]:
                h = pg.evaluate("() => document.documentElement.scrollHeight"); kw["clip"] = {"x": 0, "y": 0, "width": 1280, "height": min(int(h), 5000)}; kw["full_page"] = True
            pg.screenshot(**kw)
        size = path.stat().st_size; out = {"ok": True, "path": str(path), "url": pg.url, "title": pg.title(), "bytes": size, "elapsed_s": round(time.time() - t0, 2)}
        if a["include_image"]:
            if size <= int(ctx.cfg.get("max_image_bytes", 1_200_000)): out["_image_data_url"] = "data:image/jpeg;base64," + base64.b64encode(path.read_bytes()).decode()
            else: notes.append("image too large to send to the model; only the saved path is returned")
        if notes: out["notes"] = notes
        # keep the screenshot folder small
        files = sorted(d.glob("*.jpg"), key=lambda p: p.stat().st_mtime)
        for old in files[:-60]:
            try: old.unlink()
            except OSError: pass
        return out
    return ctx.browser.run(job, _to(ctx, "browser_screenshot"))
