# =====================================================================================================================
# STEP 4 (Kaggle cell) - WEB-TOOL GATEWAY: start / stop / restart / status. Runs in the BACKGROUND (subprocess); the cell returns in ~1 s.
# The gateway is an OpenAI-compatible endpoint on 127.0.0.1:8090 that sits in front of STRATA (127.0.0.1:8080). The MODEL decides when to call
# fetch_webpage / browser_navigate / browser_extract / browser_screenshot; the gateway only validates + runs them (Playwright/Chromium on Kaggle) and
# gives the results back to the model. It is independent from STRATA: starting/stopping it never touches the STRATA server, models or key.
# Order after a new session:  web_tool_restore.py -> cell2_start_server.py (STRATA) -> THIS cell (ACTION="start") -> link_with_pc.py on Windows.
#   follow progress : !tail -f /kaggle/working/logs/web_gateway_latest.log      status: !cat /kaggle/working/logs/web_gateway_status.json
# Security: binds 127.0.0.1 only (refuses anything else); needs the STRATA API key on every chat request (read from the mode-600 file, never printed/logged);
# SSRF-blocked fetching, bounded tool rounds/timeouts/sizes. Logs: /kaggle/working/logs/gateway_*.log (new file per start, never deleted).
# =====================================================================================================================
import os, re, sys, json, time, subprocess, pathlib, datetime

ACTION            = "start"  # "start" | "stop" | "restart" | "status"
FORCE_KILL        = False    # stop: True = SIGKILL the gateway if it does not exit within 20 s of SIGTERM (default: report instead)
WAIT_FOR_RESULT_S = 0        # 0 = return immediately (recommended); N = wait up to N seconds in this cell and print the result
# ---------------------------------------------------------------------------------------------------------------------
LOGS   = pathlib.Path("/kaggle/working/logs"); LOGS.mkdir(parents=True, exist_ok=True)
WORKER = LOGS / "_worker_web_gateway.py"; WRAPPER = LOGS / "_wrapper_web_gateway.py"
STATUS = LOGS / "web_gateway_status.json"; LATEST = LOGS / "web_gateway_latest.log"
TS  = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
OUT = LOGS / f"web_gateway_out_{TS}.log"
CFG = dict(ACTION=ACTION, FORCE_KILL=FORCE_KILL)

WORKER_SRC = r'''
import os, sys, re, json, time, signal, subprocess, pathlib, datetime, urllib.request

ACTION     = "start"
FORCE_KILL = False
WT       = pathlib.Path("/kaggle/working/web_tool"); GW = WT / "gateway" / "server.py"; PIDF = WT / "gateway.pid"
LOGS     = pathlib.Path("/kaggle/working/logs"); PORT = 8090
KEYFILE  = pathlib.Path("/kaggle/temp/strata-home/state/api_key")
TS = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
GWLOG = LOGS / f"gateway_{TS}.log"; LOGFILE = LOGS / f"web_gateway_{TS}.log"

def log(m):
    line = f"{datetime.datetime.now(datetime.timezone.utc):%H:%M:%S}Z {m}"; print(line, flush=True)
    with open(LOGFILE, "a", encoding="utf-8") as f: f.write(line + "\n")

def cmdline(pid):
    try: return open(f"/proc/{pid}/cmdline", "rb").read().replace(b"\0", b" ").decode(errors="replace")
    except Exception: return ""
def alive(pid):
    try: return open(f"/proc/{pid}/stat").read().rsplit(")", 1)[1].split()[0] != "Z"
    except Exception: return False
def gateway_pids():
    out = []
    for d in os.listdir("/proc"):
        if d.isdigit() and "web_tool/gateway/server.py" in cmdline(d) and alive(d): out.append(int(d))
    return out
def chromium_pids():
    return [int(d) for d in os.listdir("/proc") if d.isdigit() and "/kaggle/working/web_tool/browsers" in cmdline(d) and alive(d)]
def health(timeout=4):
    try: return json.loads(urllib.request.urlopen(f"http://127.0.0.1:{PORT}/gateway/health", timeout=timeout).read())
    except Exception: return None
def port_busy():
    return subprocess.run(["sh", "-c", f"ss -ltn | grep -c '127.0.0.1:{PORT} \\|0.0.0.0:{PORT} \\|\\*:{PORT} '"], capture_output=True, text=True).stdout.strip() not in ("", "0")
def strata_up():
    try: return json.loads(urllib.request.urlopen("http://127.0.0.1:8080/health", timeout=4).read())
    except Exception: return None

def do_status():
    h, pids = health(), gateway_pids(); s = strata_up()
    log(f"STRATA server: {'up, model ' + str(s.get('model')) + ', context ' + str(s.get('max_context')) if s else 'NOT reachable on 127.0.0.1:8080'}")
    if h:
        log(f"gateway: UP pid(s) {pids}  uptime {h['uptime_s']}s  tools {h['tools']}  browser {h['browser']}  limits {h['limits']}")
        log(f"gateway upstream check: {h['upstream']}")
    else: log(f"gateway: not running (pids matching: {pids}; port {PORT} busy: {port_busy()})")
    return h

def do_stop():
    pids = gateway_pids()
    if not pids:
        left = chromium_pids()
        if left: log(f"no gateway process, but {len(left)} leftover Chromium process(es) of the web tools: ending them"); [os.kill(p, signal.SIGTERM) for p in left]
        log("gateway is not running"); log("RESULT: NOT_RUNNING"); return
    for p in pids: log(f"stopping gateway pid {p} with SIGTERM (it closes its browser itself) ...")
    for p in pids: os.kill(p, signal.SIGTERM)
    t0 = time.time()
    while time.time() - t0 < 20 and any(alive(p) for p in pids): time.sleep(0.5)
    left = [p for p in pids if alive(p)]
    if left and FORCE_KILL:
        for p in left: log(f"pid {p} did not exit; FORCE_KILL=True -> SIGKILL"); os.kill(p, signal.SIGKILL)
        time.sleep(1); left = [p for p in pids if alive(p)]
    if left: log(f"RESULT: FAILED - gateway pid(s) {left} still running after 20 s (set FORCE_KILL=True to SIGKILL)"); sys.exit(1)
    ch = chromium_pids()
    if ch:
        log(f"ending {len(ch)} leftover Chromium process(es) started by the gateway"); [os.kill(p, signal.SIGTERM) for p in ch]; time.sleep(2)
    log(f"gateway stopped; port {PORT} busy: {port_busy()}; STRATA untouched: {bool(strata_up())}"); log("RESULT: STOPPED")

def do_start():
    if gateway_pids() or health():
        log("a gateway is ALREADY running; not starting another (use ACTION='restart' to restart it)"); do_status(); log("RESULT: ALREADY_RUNNING (NOT STARTING)"); return
    if port_busy(): log(f"FAILED: port {PORT} is in use by something that is not our gateway; not touching it"); log("RESULT: FAILED"); sys.exit(1)
    missing = [n for n, p in (("gateway source", GW), ("Playwright", WT / "pylibs" / "playwright"), ("Chromium", WT / "browsers")) if not p.exists()]
    if missing: log(f"FAILED: missing {missing}. Run web_tool_restore.py first."); log("RESULT: FAILED"); sys.exit(1)
    if not KEYFILE.exists(): log("FAILED: STRATA API key file not found - start the STRATA server first (cell2_start_server.py)"); log("RESULT: FAILED"); sys.exit(1)
    s = strata_up()
    if not s: log("WARNING: the STRATA server is not reachable on 127.0.0.1:8080 yet; the gateway will start, but chat requests fail until STRATA is up")
    else: log(f"STRATA server reachable: model {s.get('model')}, context {s.get('max_context')}, api_key enforced: {s.get('api_key')}")
    env = {k: v for k, v in os.environ.items() if k != "STRATA_API_KEY"}; env["GW_LOG"] = str(GWLOG); env["WEB_TOOL_HOME"] = str(WT); env["PLAYWRIGHT_BROWSERS_PATH"] = str(WT / "browsers")
    outf = open(LOGS / f"gateway_stdout_{TS}.log", "ab")
    p = subprocess.Popen([sys.executable, "-I", str(GW)], cwd=str(WT), env=env, stdin=subprocess.DEVNULL, stdout=outf, stderr=subprocess.STDOUT, start_new_session=True, close_fds=True)
    log(f"started gateway pid {p.pid}; waiting for it to answer ...")
    for i in range(60):
        time.sleep(0.5); h = health(2)
        if h: break
        if p.poll() is not None: log(f"FAILED: gateway exited with code {p.returncode}. Last output: " + (LOGS / f'gateway_stdout_{TS}.log').read_text(errors='replace')[-500:].replace(chr(10), ' | ')); log("RESULT: FAILED"); sys.exit(1)
    else: log("FAILED: the gateway did not answer within 30 s"); log("RESULT: FAILED"); sys.exit(1)
    listen = subprocess.run(["sh", "-c", f"ss -ltnH | grep ':{PORT} ' | awk '{{print $4}}'"], capture_output=True, text=True).stdout.strip()
    log(f"gateway UP: pid {p.pid}, listening on {listen} (must be 127.0.0.1 only), tools {h['tools']}")
    log(f"gateway log: {GWLOG}")
    log("next on Windows: python link_with_pc.py   -> http://127.0.0.1:18090/v1  (same API key as STRATA; the chat panel is also served at http://127.0.0.1:18090/)")
    log("RESULT: SUCCESS - web-tool gateway started (the model decides which tools to call). Not yet verified here: an actual tool-calling request.")

try:
    log(f"=== WEB GATEWAY  action={ACTION}  (log {LOGFILE}) ===")
    if ACTION == "status": h = do_status(); log("RESULT: STATUS_UP" if h else "RESULT: STATUS_DOWN")
    elif ACTION == "stop": do_stop()
    elif ACTION == "restart": do_stop(); do_start()
    elif ACTION == "start": do_start()
    else: log(f"unknown ACTION {ACTION!r}"); log("RESULT: FAILED"); sys.exit(1)
except SystemExit: raise
except Exception:
    import traceback; log("UNEXPECTED ERROR: " + traceback.format_exc()[-700:]); log("RESULT: FAILED"); sys.exit(1)
'''

def read_status():
    try: return json.loads(STATUS.read_text())
    except Exception: return {}

def alive(pid):
    try: return open(f"/proc/{pid}/stat").read().rsplit(")", 1)[1].split()[0] != "Z"
    except Exception: return False

def show(st):
    print(f"status: {st.get('state')}  action={st.get('action')}  pid={st.get('pid')}  started={st.get('started_utc')}  finished={st.get('finished_utc')}  exit={st.get('exit_code')}")
    print(f"log:    {st.get('log')}")

old = read_status()
if old.get("state") in ("starting", "running") and old.get("pid") and alive(old["pid"]):
    print("A gateway manager is ALREADY running; not starting another."); show(old)
    print("follow it with:  !tail -f /kaggle/working/logs/web_gateway_latest.log")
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
put(state="running", action={ACTION!r}, pid=os.getpid(), started_utc={TS!r}, finished_utc=None, exit_code=None, log={str(OUT)!r})
rc = subprocess.run([sys.executable, "-I", {str(WORKER)!r}], stdout=open({str(OUT)!r}, "ab"), stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL).returncode
txt = open({str(OUT)!r}, errors="replace").read()
state = ("success" if "RESULT: SUCCESS" in txt else "already_running" if "ALREADY_RUNNING" in txt else "stopped" if "RESULT: STOPPED" in txt else "not_running" if "RESULT: NOT_RUNNING" in txt
         else "up" if "RESULT: STATUS_UP" in txt else "down" if "RESULT: STATUS_DOWN" in txt else "failed")
put(state=state, exit_code=rc, finished_utc=datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ"))
''')
    STATUS.write_text(json.dumps(dict(state="starting", action=ACTION, pid=None, started_utc=TS, log=str(OUT))))
    p = subprocess.Popen([sys.executable, "-I", str(WRAPPER)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True, close_fds=True)
    try:
        if LATEST.is_symlink() or LATEST.exists(): LATEST.unlink()
        LATEST.symlink_to(OUT)
    except Exception: pass
    print(f"Gateway action '{ACTION}' started in the background (launcher pid {p.pid}). This cell is free.")
    print(f"  follow:  !tail -f {LATEST}      status: re-run this cell, or  !cat {STATUS}")
    t0 = time.time()
    while WAIT_FOR_RESULT_S and time.time() - t0 < WAIT_FOR_RESULT_S and read_status().get("state") in ("starting", "running"): time.sleep(1)
    if WAIT_FOR_RESULT_S:
        show(read_status()); print(OUT.read_text(errors="replace")[-2500:] if OUT.exists() else "")
