# =====================================================================================================================
# WEB TOOL RESTORE (Kaggle cell) - run this BEFORE the start-server cell. Runs in the BACKGROUND (subprocess); the cell returns in ~1 s.
# Restores everything the model-driven web tools need, so the Kaggle model can call fetch_webpage / browser_navigate / browser_extract / browser_screenshot:
#   1. the gateway source code (embedded in this cell, SHA-256 checked)  -> /kaggle/working/web_tool/gateway   (an older copy is backed up first)
#   2. Playwright (python package)                                      -> /kaggle/working/web_tool/pylibs    (kept between sessions)
#   3. headless Chromium                                                -> /kaggle/working/web_tool/browsers  (kept between sessions)
#   4. Linux libraries Chromium needs (apt; these do NOT survive a new container, so they are re-installed when a smoke test shows they are missing)
#   5. a smoke test that really starts Chromium and renders a page
# It never touches the STRATA server, models, API key, llama.cpp, sshd or cloudflared. Safe to re-run: nothing valid is re-downloaded.
#   follow progress : !tail -f /kaggle/working/logs/web_tool_restore_latest.log
#   status          : !cat /kaggle/working/logs/web_tool_restore_status.json      (running | success | failed | check_only)
# Next: cell2_start_server.py (start STRATA), then cell4_web_tool.py (start the gateway), then link_with_pc.py on Windows.
# =====================================================================================================================
import os, re, sys, json, time, subprocess, pathlib, datetime

CHECK_ONLY        = False   # True = report only; installs and writes nothing
REINSTALL_BROWSER = False   # True = delete and re-download Chromium / Playwright (normally never needed)
WAIT_FOR_RESULT_S = 0       # 0 = return immediately (recommended); N = wait up to N seconds in this cell and print the result
# ---------------------------------------------------------------------------------------------------------------------
LOGS   = pathlib.Path("/kaggle/working/logs"); LOGS.mkdir(parents=True, exist_ok=True)
WORKER = LOGS / "_worker_web_tool_restore.py"; WRAPPER = LOGS / "_wrapper_web_tool_restore.py"
STATUS = LOGS / "web_tool_restore_status.json"; LATEST = LOGS / "web_tool_restore_latest.log"
TS  = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
OUT = LOGS / f"web_tool_restore_out_{TS}.log"
CFG = dict(CHECK_ONLY=CHECK_ONLY, REINSTALL_BROWSER=REINSTALL_BROWSER)

WORKER_SRC = r'''
import os, sys, re, json, time, shutil, subprocess, pathlib, datetime, hashlib, base64, io, tarfile, glob

CHECK_ONLY        = False
REINSTALL_BROWSER = False
WT       = pathlib.Path("/kaggle/working/web_tool")
PYLIBS, BROWSERS, GATEWAY = WT / "pylibs", WT / "browsers", WT / "gateway"
LOGS     = pathlib.Path("/kaggle/working/logs")
MIN_FREE_GB = 2.5
PAYLOAD_SHA256 = "__PAYLOAD_SHA256__"
PAYLOAD_B64 = "__PAYLOAD_B64__"
TS = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
LOGFILE = LOGS / f"web_tool_restore_{TS}.log"

def log(m):
    line = f"{datetime.datetime.now(datetime.timezone.utc):%H:%M:%S}Z {m}"; print(line, flush=True)
    with open(LOGFILE, "a", encoding="utf-8") as f: f.write(line + "\n")
def fail(m): log("FAILED: " + m); log("RESULT: FAILED (nothing was deleted except an explicitly requested reinstall)"); sys.exit(1)
def gb(n): return f"{n/1e9:,.2f} GB"

def run(cmd, env=None, timeout=1800, tag="cmd"):
    e = dict(os.environ); e.update(env or {}); e["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"; e["PYTHONUNBUFFERED"] = "1"
    p = subprocess.Popen(cmd, env=e, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, text=True, errors="replace")
    t0 = time.time(); last = []
    try:
        for line in p.stdout:
            line = line.rstrip()
            if line: log(f"  [{tag}] {line[:200]}"); last.append(line)
            if time.time() - t0 > timeout: p.kill(); log(f"  [{tag}] timeout after {timeout}s"); break
    finally: p.wait()
    return p.returncode, "\n".join(last[-30:])

PWENV = {"PYTHONPATH": str(PYLIBS), "PLAYWRIGHT_BROWSERS_PATH": str(BROWSERS)}
def playwright_ok():
    r = subprocess.run([sys.executable, "-I", "-c", f"import sys; sys.path.insert(0, {str(PYLIBS)!r}); import playwright, importlib.metadata as m; print(m.version('playwright'))"],
                       capture_output=True, text=True); return (r.stdout.strip() if r.returncode == 0 else None)
def chromium_dirs(): return sorted(p.name for p in BROWSERS.glob("chromium*")) if BROWSERS.exists() else []

SMOKE = """
import sys, os
sys.path.insert(0, %r); os.environ['PLAYWRIGHT_BROWSERS_PATH'] = %r
from playwright.sync_api import sync_playwright
args = ['--no-sandbox', '--disable-dev-shm-usage', '--disable-gpu']
with sync_playwright() as p:
    b = p.chromium.launch(headless=True, args=args, timeout=60000)
    pg = b.new_page(); pg.set_content('<html><title>smoke</title><body><h1>hello</h1><script>document.body.append(String(6*7))</script></body></html>')
    txt = pg.evaluate('document.body.innerText'); ver = b.version; b.close()
print('SMOKE_OK', ver, repr(txt))
""" % (str(PYLIBS), str(BROWSERS))

def smoke():
    r = subprocess.run([sys.executable, "-I", "-c", SMOKE], capture_output=True, text=True, timeout=150)
    out = (r.stdout + r.stderr).strip()
    return ("SMOKE_OK" in r.stdout and "42" in r.stdout), out[-700:]

def payload_files():
    raw = base64.b64decode(PAYLOAD_B64)
    if hashlib.sha256(raw).hexdigest() != PAYLOAD_SHA256: fail("embedded gateway payload is corrupted (SHA-256 mismatch); re-paste this cell")
    out = {}
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as t:
        for m in t.getmembers():
            if m.isfile() and ".." not in m.name and not m.name.startswith("/"): out[m.name] = t.extractfile(m).read()
    return out

def fix_exec_bits():
    """A restored /kaggle/working snapshot can lose the executable bit (seen: 'Permission denied' on playwright/driver/node). Idempotent: touches only
    files that are real ELF programs or #! scripts inside playwright/driver and the browsers dir, are not shared libraries, and are not executable yet."""
    changed = []
    for root in (PYLIBS / "playwright" / "driver", BROWSERS):
        if not root.exists(): continue
        for dp, _dn, fns in os.walk(root):
            for fn in fns:
                p = pathlib.Path(dp) / fn
                if p.is_symlink() or ".so" in fn or not p.is_file(): continue
                try:
                    with open(p, "rb") as fh: head = fh.read(4)
                except OSError: continue
                if (head == b"\x7fELF" or head[:2] == b"#!") and not os.access(p, os.X_OK):
                    try: os.chmod(p, (p.stat().st_mode & 0o7777) | 0o755); changed.append(str(p.relative_to(WT)))
                    except OSError as ex: log(f"could not chmod {p}: {ex}")
    log(f"executable bits: fixed {len(changed)} file(s)" + (": " + ", ".join(changed[:6]) + (" ..." if len(changed) > 6 else "") if changed else " (already fine)"))
    return changed

def main():
    log(f"=== WEB TOOL RESTORE  (log {LOGFILE}) ===  CHECK_ONLY={CHECK_ONLY} REINSTALL_BROWSER={REINSTALL_BROWSER} python={sys.version.split()[0]}")
    if not pathlib.Path("/kaggle/working").exists(): fail("/kaggle/working does not exist - is this a Kaggle session?")
    free = shutil.disk_usage("/kaggle/working").free; log(f"/kaggle/working free {gb(free)}")
    pw, cr = playwright_ok(), chromium_dirs(); files = payload_files()
    have = {}
    for n in files:
        f = GATEWAY / n
        have[n] = f.exists() and hashlib.sha256(f.read_bytes()).hexdigest() == hashlib.sha256(files[n]).hexdigest()
    gw_ok = all(have.values()) and GATEWAY.exists()
    log(f"gateway source: {'up to date' if gw_ok else 'needs (re)write'} ({len(files)} files)   playwright: {pw or 'not installed'}   chromium: {cr or 'not installed'}")
    log(f"STRATA key file present: {pathlib.Path('/kaggle/temp/strata-home/state/api_key').exists()}   STRATA server up: {subprocess.run(['sh','-c','ss -ltn | grep -c 127.0.0.1:8080'], capture_output=True, text=True).stdout.strip() != '0'}")
    if CHECK_ONLY: log("CHECK_ONLY done: nothing changed"); log("RESULT: CHECK_ONLY done"); return
    need = 0 if (pw and cr and not REINSTALL_BROWSER) else 1.8e9
    if free < need + MIN_FREE_GB * 1e9: fail(f"not enough free space: need about {gb(need + MIN_FREE_GB*1e9)}, have {gb(free)}")
    WT.mkdir(parents=True, exist_ok=True)
    # 1. gateway source (back up whatever is there before replacing)
    if not gw_ok:
        if GATEWAY.exists() and any(GATEWAY.iterdir()):
            bk = WT / "gateway_backups"; bk.mkdir(exist_ok=True); dst = bk / f"gateway_{TS}"; shutil.copytree(GATEWAY, dst, ignore=shutil.ignore_patterns("__pycache__")); log(f"previous gateway copy backed up to {dst}")
        for n, data in files.items():
            f = GATEWAY / n; f.parent.mkdir(parents=True, exist_ok=True); f.write_bytes(data)
        log(f"gateway source written: {GATEWAY} ({len(files)} files)")
    cfg = WT / "config.json"
    if not cfg.exists(): cfg.write_text(json.dumps({"port": 8090, "upstream": "http://127.0.0.1:8080"}, indent=1)); log(f"default config written: {cfg} (edit to change limits)")
    # 2. Playwright package
    if REINSTALL_BROWSER:
        for d in (PYLIBS, BROWSERS): shutil.rmtree(d, ignore_errors=True)
        pw, cr = None, []
    if not pw:
        log("installing Playwright (pip --target, persisted in /kaggle/working/web_tool/pylibs) ...")
        rc, tail = run([sys.executable, "-m", "pip", "install", "--no-warn-script-location", "--target", str(PYLIBS), "playwright"], tag="pip")
        pw = playwright_ok()
        if rc != 0 or not pw: fail(f"pip install playwright failed (exit {rc}). Last output: {tail[-300:]}")
    log(f"playwright {pw} ready")
    fix_exec_bits()      # before any `python -m playwright ...` call: the driver/node binary must be executable
    # 3. Chromium
    if not chromium_dirs():
        log("downloading headless Chromium (about 150-300 MB) ...")
        rc, tail = run([sys.executable, "-m", "playwright", "install", "chromium"], env=PWENV, tag="chromium", timeout=1500)
        if rc != 0 or not chromium_dirs(): fail(f"playwright install chromium failed (exit {rc}). Last output: {tail[-300:]}")
    fix_exec_bits()
    log(f"chromium present: {chromium_dirs()}  size {gb(sum(f.stat().st_size for f in BROWSERS.rglob('*') if f.is_file()))}")
    # 4+5. smoke test, installing Linux libraries only if needed
    ok, out = smoke()
    if not ok:
        log("smoke test failed on the first try: " + out.replace("\n", " | ")[:400])
        log("installing the Linux libraries Chromium needs (playwright install-deps chromium; apt, about 1-2 min) ...")
        rc, tail = run([sys.executable, "-m", "playwright", "install-deps", "chromium"], env=PWENV, tag="apt", timeout=1500)
        if rc != 0: log(f"install-deps exited {rc}: {tail[-300:]}")
        fix_exec_bits(); ok, out = smoke()
    if not ok: fail("headless Chromium still does not start: " + out.replace("\n", " | ")[:500])
    log("smoke test: " + out.splitlines()[-1][:200])
    (WT / "restore_manifest.json").write_text(json.dumps({"restored_utc": TS, "playwright": pw, "chromium_dirs": chromium_dirs(), "payload_sha256": PAYLOAD_SHA256, "files": sorted(files)}, indent=1))
    log("RESULT: SUCCESS - web tools restored (Playwright + headless Chromium + gateway source). Next: start STRATA (cell2_start_server.py) then cell4_web_tool.py.")

try: main()
except SystemExit: raise
except Exception as e:
    import traceback; log("UNEXPECTED ERROR: " + traceback.format_exc()[-700:]); log("RESULT: FAILED"); sys.exit(1)
'''

def read_status():
    try: return json.loads(STATUS.read_text())
    except Exception: return {}

def alive(pid):
    try: return open(f"/proc/{pid}/stat").read().rsplit(")", 1)[1].split()[0] != "Z"
    except Exception: return False

def show(st):
    print(f"status: {st.get('state')}  pid={st.get('pid')}  started={st.get('started_utc')}  finished={st.get('finished_utc')}  exit={st.get('exit_code')}")
    print(f"log:    {st.get('log')}")

old = read_status()
if old.get("state") in ("starting", "running") and old.get("pid") and alive(old["pid"]):
    print("A web-tool restore worker is ALREADY running; not starting another."); show(old)
    print("follow it with:  !tail -f /kaggle/working/logs/web_tool_restore_latest.log")
else:
    body = WORKER_SRC
    for name, val in CFG.items():
        body, n = re.subn(rf"^{name}\s*=\s*[^#\n]*", lambda m, n_=name, v_=val: f"{n_} = {v_!r}", body, count=1, flags=re.M)
        assert n == 1, f"could not inject {name}"
    WORKER.write_text(body)
    WRAPPER.write_text(f'''
import json, subprocess, sys, datetime, os
S = {str(STATUS)!r}
def put(**k):
    d = json.load(open(S)) if os.path.exists(S) else {{}}
    d.update(k); json.dump(d, open(S, "w"), indent=1)
put(state="running", pid=os.getpid(), started_utc={TS!r}, finished_utc=None, exit_code=None, log={str(OUT)!r})
rc = subprocess.run([sys.executable, "-I", {str(WORKER)!r}], stdout=open({str(OUT)!r}, "ab"), stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL).returncode
txt = open({str(OUT)!r}, errors="replace").read()
state = ("success" if "RESULT: SUCCESS" in txt else "check_only" if "CHECK_ONLY done" in txt else "failed")
put(state=state, exit_code=rc, finished_utc=datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ"))
''')
    STATUS.write_text(json.dumps(dict(state="starting", pid=None, started_utc=TS, log=str(OUT))))
    p = subprocess.Popen([sys.executable, "-I", str(WRAPPER)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True, close_fds=True)
    try:
        if LATEST.is_symlink() or LATEST.exists(): LATEST.unlink()
        LATEST.symlink_to(OUT)
    except Exception: pass
    print(f"Web-tool restore started in the background (launcher pid {p.pid}). This cell is free; you can run other cells.")
    print(f"  follow:  !tail -f {LATEST}      status: re-run this cell, or  !cat {STATUS}")
    print("  first run downloads Playwright + Chromium (about 1-3 min); later sessions only restore missing Linux libraries (about 1-2 min).")
    t0 = time.time()
    while WAIT_FOR_RESULT_S and time.time() - t0 < WAIT_FOR_RESULT_S and read_status().get("state") in ("starting", "running"): time.sleep(2)
    if WAIT_FOR_RESULT_S:
        show(read_status()); print(OUT.read_text(errors="replace")[-2500:] if OUT.exists() else "")
