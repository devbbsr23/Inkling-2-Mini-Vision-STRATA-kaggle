"""Headless Chromium (Playwright sync API) on ONE dedicated thread. One browser is reused; every chat request gets its own isolated context
(no cookies/storage shared between requests) that is closed when the request ends. Every sub-request the page makes is SSRF-checked."""
import queue, threading, time, traceback, concurrent.futures as cf
from security import check_url, Blocked

LAUNCH_ARGS = ["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu", "--disable-extensions", "--disable-background-networking", "--mute-audio",
               "--no-first-run", "--disable-features=Translate,MediaRouter", "--js-flags=--max-old-space-size=768"]
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36 StrataWebGateway/1.0"

class BrowserUnavailable(Exception): pass

class BrowserManager:
    def __init__(self, cfg, log):
        self.cfg, self.log = cfg, log
        self.q = queue.Queue(); self.thread = None; self.lock = threading.Lock()
        self.pw = self.browser = None; self.sessions = {}; self.launches = 0; self.last_error = None
    # ---------------------------------------------------------------- public (any thread)
    def run(self, fn, timeout):
        """Run fn(manager) on the browser thread and wait up to `timeout` seconds."""
        self._ensure_thread(); fut = cf.Future(); self.q.put((fn, fut))
        try: return fut.result(timeout=timeout)
        except cf.TimeoutError: raise TimeoutError(f"browser operation exceeded {timeout}s")
    def close_session(self, rid):
        if rid in self.sessions and self.thread:
            try: self.run(lambda b: b._close(rid), 15)
            except Exception as e: self.log(f"close_session error: {e}")
    def stop(self):
        if self.thread:
            try: self.run(lambda b: b._shutdown(), 15)
            except Exception: pass
    def status(self):
        return {"started": bool(self.thread), "launches": self.launches, "open_sessions": len(self.sessions), "last_error": self.last_error}
    # ---------------------------------------------------------------- browser thread
    def _ensure_thread(self):
        with self.lock:
            if not self.thread or not self.thread.is_alive():
                self.thread = threading.Thread(target=self._loop, name="browser", daemon=True); self.thread.start()
    def _loop(self):
        while True:
            fn, fut = self.q.get()
            if not fut.set_running_or_notify_cancel(): continue
            try: fut.set_result(fn(self))
            except BaseException as e:
                msg = str(e)
                if "Target closed" in msg or "has been closed" in msg or "disconnected" in msg.lower(): self._reset()
                fut.set_exception(e)
    def _reset(self):
        self.sessions.clear()
        try:
            if self.browser: self.browser.close()
        except Exception: pass
        self.browser = None
    def _browser(self):
        if self.browser is not None and self.browser.is_connected(): return self.browser
        try:
            from playwright.sync_api import sync_playwright
        except Exception as e:
            self.last_error = f"playwright not importable: {e}"; raise BrowserUnavailable(self.last_error + " (run web_tool_restore.py first)")
        try:
            if self.pw is None: self.pw = sync_playwright().start()
            self.browser = self.pw.chromium.launch(headless=True, args=LAUNCH_ARGS, timeout=60000); self.launches += 1
            self.log(f"chromium launched (launch #{self.launches}) version {self.browser.version}")
        except Exception as e:
            self.last_error = f"chromium failed to start: {str(e).splitlines()[0][:300]}"; raise BrowserUnavailable(self.last_error + " (run web_tool_restore.py to restore browser libraries)")
        return self.browser
    def _shutdown(self):
        for rid in list(self.sessions): self._close(rid)
        try:
            if self.browser: self.browser.close()
        finally:
            self.browser = None
            try:
                if self.pw: self.pw.stop()
            finally: self.pw = None
    def _close(self, rid):
        s = self.sessions.pop(rid, None)
        if s:
            try: s["context"].close()
            except Exception: pass
    def page(self, rid):
        """(browser thread) the current page of this request's isolated session."""
        s = self.sessions.get(rid)
        if s: return s["page"]
        if len(self.sessions) >= 4:                                         # never let sessions pile up
            self._close(next(iter(self.sessions)))
        b = self._browser()
        ctx = b.new_context(viewport={"width": 1280, "height": 800}, user_agent=UA, locale="en-US", java_script_enabled=True, accept_downloads=False,
                            service_workers="block", ignore_https_errors=False, permissions=[])
        blocked, ports = [], tuple(self.cfg.get("allowed_ports", (80, 443)))
        deny_types = set(self.cfg.get("blocked_resource_types", ["media", "font"]))
        def guard(route, request):
            url = request.url; scheme = url.split(":", 1)[0].lower()
            if scheme in ("data", "blob", "about"): return route.continue_()
            if scheme not in ("http", "https"): blocked.append(f"scheme {scheme}"); return route.abort("blockedbyclient")
            if request.resource_type in deny_types: return route.abort("blockedbyclient")
            try: check_url(url, ports)
            except Blocked as e:
                blocked.append(f"{url[:120]} -> {e}"); self.log(f"BLOCKED browser request: {url[:120]} ({e})"); return route.abort("blockedbyclient")
            return route.continue_()
        ctx.route("**/*", guard)
        try: ctx.route_web_socket("**/*", lambda ws: ws.close())            # no WebSockets from untrusted pages
        except Exception: pass
        pg = ctx.new_page(); pg.set_default_timeout(int(self.cfg.get("browser_action_timeout_s", 20)) * 1000)
        ctx.on("page", lambda p: p.close())                                   # popups / new tabs are closed immediately
        pg.on("dialog", lambda d: d.dismiss())
        self.sessions[rid] = {"context": ctx, "page": pg, "blocked": blocked, "t": time.time(), "shots": 0}
        return pg
    def blocked(self, rid): return list((self.sessions.get(rid) or {}).get("blocked", []))
    def session(self, rid): return self.sessions.get(rid)
