# =====================================================================================================================
# STEP 3 (Kaggle cell) - START THE STRATA SERVER, runs in the BACKGROUND (subprocess)   [2x Tesla T4, vision on, localhost only]
# Paste into a Kaggle notebook cell. The cell returns in about 1 second; hashing, GPU checks, starting the server and waiting for the model
# to load all happen in a detached worker, so you can use the notebook meanwhile. Safe to re-run (never starts a second worker or a second server).
#   follow progress :  !tail -f /kaggle/working/logs/start_server_latest.log
#   status          :  !cat /kaggle/working/logs/start_server_status.json
#        state = running | success | already_running | dry_run | failed   (success = server loaded and /v1/models answered; NOT yet a real request)
# The server itself is started by the worker as its own detached process (survives this cell and the worker). Nothing is ever stopped or restarted here.
# Same rules as before: refuses if a server already runs; refuses a context that does not fit; no silent fallback; GPU1 Main / GPU0 Helper;
# bind 127.0.0.1:8080 only; API key from the mode-600 file via env STRATA_API_KEY (never printed or logged).
# Logs (new timestamped files): startup_*, server_*, engine_*, resources_* in /kaggle/working/logs/.  Stop later with cell3_stop_server.py.
# =====================================================================================================================
import os, re, sys, json, time, subprocess, pathlib, datetime

CONTEXT             = "128K"   # "32K" | "128K" | "256K" | "1M"      (default 128K)
PARALLEL            = 1        # keep 1 initially
KV_FORMAT           = "auto"   # "auto" | "fp16" | "fp8" | "k8v8" | "k8v4"
KV_OFFLOAD          = "auto"   # "auto" | "on" | "off"
ALLOW_HOST_KV_SPILL = False    # True = accept a context that does not fit in VRAM (KV spills to RAM: much slower)
VERIFIED_1M         = False    # 1M is refused unless you set this True after a written approval
DRY_RUN             = False    # True = do every check, print the exact command, start nothing
WAIT_READY_S        = 600      # worker: how long to wait for the model to load
WAIT_FOR_RESULT_S   = 0        # THIS CELL: 0 = return immediately (recommended); N = wait up to N seconds here and print the result
# ---------------------------------------------------------------------------------------------------------------------
LOGS   = pathlib.Path("/kaggle/working/logs"); LOGS.mkdir(parents=True, exist_ok=True)
WORKER = LOGS / "_worker_start_server.py"; WRAPPER = LOGS / "_wrapper_start_server.py"
STATUS = LOGS / "start_server_status.json"; LATEST = LOGS / "start_server_latest.log"
TS  = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
OUT = LOGS / f"start_server_out_{TS}.log"
CFG = dict(CONTEXT=CONTEXT, PARALLEL=PARALLEL, KV_FORMAT=KV_FORMAT, KV_OFFLOAD=KV_OFFLOAD, ALLOW_HOST_KV_SPILL=ALLOW_HOST_KV_SPILL,
           VERIFIED_1M=VERIFIED_1M, DRY_RUN=DRY_RUN, WAIT_READY_S=WAIT_READY_S)

WORKER_SRC = r'''# =====================================================================================================================
# KAGGLE CELL 2 - START THE STRATA / Inkling-2-Mini SQ-20 SERVER  (2x Tesla T4, vision on, localhost only)
# Paste this whole cell into a Kaggle notebook cell (or run:  python3 cell2_start_server.py).  Safe to re-run.
#
#  - REFUSES to start when a server is already running (never stops, kills or restarts anything)
#  - checks both model files (size + SHA-256, re-using the record written by cell 1) and both T4 GPUs
#  - estimates whether the chosen context fits; if not it STOPS. It never silently picks another context size
#  - GPU 1 = Main, GPU 0 = Helper, --parallel 1, bind 127.0.0.1:8080 only, API key via env var STRATA_API_KEY
#  - logs (new timestamped files, nothing is overwritten): /kaggle/working/logs/startup_*.log, server_*.log, engine_*.log, resources_*.log
# The API key is read from a mode-600 file and handed to the server through the environment. It is never printed or logged.
# =====================================================================================================================
import os, sys, re, json, time, shutil, socket, hashlib, subprocess, datetime, pathlib, secrets, urllib.request

# ------------------------------------------------------------ CONFIG: choose here ------------------------------------
CONTEXT              = "128K"   # "32K" | "128K" | "256K" | "1M"      (default 128K)
PARALLEL             = 1        # keep 1 initially
KV_FORMAT            = "auto"   # "auto" (engine default) | "fp16" | "fp8" | "k8v8" | "k8v4"   (fp8/k8v4 halve KV memory, small quality cost)
KV_OFFLOAD           = "auto"   # "auto" | "on" | "off"     (host-RAM KV spill; "off" = fail instead of spilling)
ALLOW_HOST_KV_SPILL  = False    # must be True to start a context whose estimate does NOT fit in VRAM (KV spills to RAM: much slower)
VERIFIED_1M          = False    # 1M is NOT verified on 2x T4. The script refuses 1M unless you set this True after a written approval
DRY_RUN              = False    # True = do every check, print the exact command, start nothing
WAIT_READY_S         = 600      # how long to wait for the model to load
# ---------------------------------------------------------------------------------------------------------------------
HOME   = pathlib.Path("/kaggle/temp/strata-home");  MODELS = pathlib.Path("/kaggle/temp/strata-models-v1")   # v1 baseline files (v2 files live in strata-models and are NOT used)
EXPECT_TERMINAL, EXPECT_ENGINE_PREFIX = "0.1.69", "0.1.69-"
LOGS   = pathlib.Path("/kaggle/working/logs");      HOST, PORT = "127.0.0.1", 8080
MD     = MODELS / "models" / "inkling-2-mini"
FILES  = {"SQ-20":  dict(name="Inkling-2-Mini-SQ-20.strata",  size=19_346_685_952, sha256="0bbfd52344f0dd4779a7807b5f73554a812f24c035e6877b63cd0d499f7e1b97"),
          "Vision": dict(name="Inkling-2-Mini-Vision.strata", size=636_526_592,    sha256="6589eff47f9c20bc3a032faa3d449f10bf4f04a84cc6b2ee8a44d51d2b6fc677")}
CTX = {"32K": 32768, "128K": 131072, "256K": 262144, "1M": 1048576}
KEYFILE = HOME / "state" / "api_key"
BASE_PROFILE = HOME / "data/strata/install/strata-inkling-2-mini-sq-20.json"   # written by cell 1 (`strata install`)
# fit model (constants from the STRATA source, terminal/strata_control/inkling_fit.py; measured weights footprint from our 32K run)
KV_B_PER_TOK = {"fp16": 32768, "fp8": 16384, "k8v8": 16384, "k8v4": 12544}  # k8v4 = 23% below 8-bit (docs)
SWA_FIXED_GB = {"fp16": 0.172, "fp8": 0.088, "k8v8": 0.088, "k8v4": 0.088}
WEIGHTS_MIB  = 20612            # measured: 21,594 MiB used on both GPUs at 32K minus 982 MiB runner+KV
RESERVE_MIB_PER_GPU = 1000      # engine safety (0.3 GB) + KV headroom (0.5 GB) + slack
MIN_RAM_FREE_GB = 6.0

TS = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
LOGS.mkdir(parents=True, exist_ok=True)
LOGFILE = LOGS / f"startup_{TS}.log"
_KEY = None
def redact(s):
    return s.replace(_KEY, "<redacted>") if _KEY else s
def log(msg=""):
    line = redact(f"{datetime.datetime.now(datetime.timezone.utc).strftime('%H:%M:%S')}Z {msg}")
    print(line, flush=True)
    with open(LOGFILE, "a", encoding="utf-8") as f: f.write(line + "\n")
def fail(msg):
    log(f"STARTUP FAILED: {msg}")
    log("The script did NOT start/restart/kill anything beyond what is stated above, and it did NOT fall back to another context size, CPU-only mode or another model.")
    raise SystemExit(1)
def sh(cmd, timeout=30):
    try: return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=ENV).stdout
    except Exception as e: return f"ERR {e}"

ENV = dict(os.environ)
ENV.update(STRATA_UPDATE_CHECK="0", STRATA_HOME=str(HOME/"state"), STRATA_DATA_DIR=str(HOME/"data"), STRATA_BIN_DIR=str(HOME/"bin"), XDG_DATA_HOME=str(HOME/"data"),
           XDG_CACHE_HOME=str(HOME/"cache"), XDG_CONFIG_HOME=str(HOME/"config"), TMPDIR=str(HOME/"_tmp"), HF_HOME=str(HOME/"cache/hf"))
ENV["PATH"] = f"/opt/bin:{HOME/'bin'}:" + ENV.get("PATH", "")
ENV["LD_LIBRARY_PATH"] = "/usr/local/nvidia/lib64:" + ENV.get("LD_LIBRARY_PATH", "")

def running_servers():
    """pids of STRATA serve/engine processes (read-only /proc scan) and whether 127.0.0.1:8080 answers"""
    pids = []
    for p in filter(str.isdigit, os.listdir("/proc")):
        try: c = open(f"/proc/{p}/cmdline", "rb").read().replace(b"\0", b" ").decode(errors="replace")
        except Exception: continue
        if ("strata-inkling" in c and "--serve" in c) or "serve/server.py" in c or re.search(r"strata\S*\s+serve\b", c): pids.append((int(p), c[:90]))
    s = socket.socket(); s.settimeout(1.5)
    try: s.connect((HOST, PORT)); port = True
    except Exception: port = False
    finally: s.close()
    return pids, port

def api_get(path, key, timeout=10):
    req = urllib.request.Request(f"http://{HOST}:{PORT}{path}", headers={"Authorization": f"Bearer {key}"})
    with urllib.request.urlopen(req, timeout=timeout) as r: return json.loads(r.read().decode())

def gpus():
    out = sh(["nvidia-smi", "--query-gpu=index,name,memory.total,memory.used,memory.free", "--format=csv,noheader,nounits"])
    rows = []
    for ln in out.strip().splitlines():
        try:
            i, n, t, u, f = [x.strip() for x in ln.split(",")]; rows.append(dict(i=int(i), name=n, total=int(t), used=int(u), free=int(f)))
        except Exception: pass
    return rows

def listener_scope():
    """which addresses listen on :8080 (from /proc/net/tcp) -> proves localhost-only"""
    res = set()
    for fn in ("/proc/net/tcp", "/proc/net/tcp6"):
        try: lines = open(fn).read().splitlines()[1:]
        except Exception: continue
        for ln in lines:
            f = ln.split()
            if f[3] == "0A" and int(f[1].split(":")[1], 16) == PORT: res.add(f[1].split(":")[0])
    return res

def sha256_file(path, label):
    h, done, total, t0, last = hashlib.sha256(), 0, os.path.getsize(path), time.time(), 0
    fd = os.open(path, os.O_RDONLY)
    try:
        while True:
            b = os.read(fd, 16 << 20)
            if not b: break
            h.update(b); done += len(b)
            if done - last >= (2 << 30):
                last = done
                try: os.posix_fadvise(fd, 0, done, os.POSIX_FADV_DONTNEED)
                except Exception: pass
                log(f"  hashing {label}: {done/total*100:5.1f}%")
        try: os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        except Exception: pass
    finally: os.close(fd)
    return h.hexdigest()

def fit_estimate(ctx, kv, g):
    """VRAM estimate for the 2-GPU layer split. Returns dict. ESTIMATE ONLY - the engine's own load decides."""
    kvfmt = "fp16" if kv in ("auto", "fp16") else kv
    kv_gib = (ctx * KV_B_PER_TOK[kvfmt] / 1e9 + SWA_FIXED_GB[kvfmt]) * 1e9 / 2**30
    capacity = sum(x["free"] for x in g) / 1024.0                       # GiB free right now (both GPUs)
    need = WEIGHTS_MIB / 1024 + kv_gib + len(g) * RESERVE_MIB_PER_GPU / 1024
    return dict(kvfmt=kvfmt, kv_gib=kv_gib, capacity_gib=capacity, need_gib=need, spill_gib=max(0.0, need - capacity), fits=need <= capacity)

def main():
    global _KEY
    log(f"=== Cell 2: start STRATA server  (log: {LOGFILE}) ===")
    log(f"requested: context={CONTEXT} parallel={PARALLEL} kv={KV_FORMAT} kv_offload={KV_OFFLOAD} spill_allowed={ALLOW_HOST_KV_SPILL} dry_run={DRY_RUN}")
    if CONTEXT not in CTX: fail(f"CONTEXT must be one of {list(CTX)}, got {CONTEXT!r}")
    if CONTEXT == "1M" and not VERIFIED_1M:
        fail("1M context is NOT verified on 2x Tesla T4 (model trained at 256K; 1M needs experimental rope scaling; the KV cache alone is 17-34 GB). "
             "Set VERIFIED_1M=True only after a written approval; this script also has no verified 1M engine arguments.")
    if PARALLEL != 1: log("NOTE: parallel != 1 is untested here; KV memory scales with parallel and the fit estimate below does not include it")
    ctx = CTX[CONTEXT]

    LIVE = False
    # ---- 1. already running? (first, so a re-run never touches a live server and never spends time hashing) -----------
    pids, port_open = running_servers()
    if pids or port_open:
        log(f"A STRATA server is ALREADY running: processes={pids} port {PORT} answering={port_open}")
        if KEYFILE.exists():
            try:
                k = KEYFILE.read_text().strip(); _KEY = k
                h = api_get("/health", k); log(f"live /health: {json.dumps(h)[:300]}")
            except Exception as e: log(f"(could not query /health: {type(e).__name__})")
        if not DRY_RUN:
            log("RESULT: NOT STARTING - a server is already up. I will not stop, restart or replace it. "
                "To change the context, a human must stop it deliberately (see README section 8), then re-run this cell.")
            return
        log("DRY_RUN with a live server: continuing with read-only checks only; GPU usage is assumed to be the stopped state (total minus 448 MiB driver overhead).")
        LIVE = True
    else:
        log("no server running and port 8080 is free")

    # ---- 2. prerequisites ------------------------------------------------------------------------------------------
    strata = HOME / "bin" / "strata"
    if not strata.exists(): fail("STRATA runtime missing. Run step 1 (one_click_server_restore.py) and cell 1 first.")
    try: _tv = (HOME/"data"/"terminal"/"current"/"VERSION").read_text().strip()
    except Exception: _tv = "?"
    _engs = sorted(p.parent.name for p in (HOME/"data"/"strata"/"components").glob("shapes/inkling2/engine/*/strata-inkling"))
    log(f"runtime check: terminal={_tv} engine(s)={_engs} (baseline {EXPECT_TERMINAL} / {EXPECT_ENGINE_PREFIX}*)")
    if _tv != EXPECT_TERMINAL or not _engs or not all(x.startswith(EXPECT_ENGINE_PREFIX) for x in _engs):
        fail("runtime is not the baseline. Not starting. Restore the verified pack with step 1 (no installer/upgrade is run by this script).")
    if not BASE_PROFILE.exists(): fail(f"base profile missing: {BASE_PROFILE}. Run cell 1 first (strata install writes it).")
    verified = {}
    try: verified = json.loads((MODELS / ".verified.json").read_text())
    except Exception: pass
    for k, f in FILES.items():
        p = MD / f["name"]
        if not p.exists():
            have = sorted(x.name for x in MD.glob("*.strata")) if MD.exists() else []
            fail(f"{k} file missing: {p}. Run cell 1. (model files actually present in {MD}: {have or 'none'}; this script never substitutes another version)")
        st = p.stat()
        if st.st_size != f["size"]: fail(f"{k} size {st.st_size:,} != expected {f['size']:,}")
        rec = verified.get(f["name"], {})
        if rec.get("sha256") == f["sha256"] and rec.get("size") == st.st_size and rec.get("mtime_ns") == st.st_mtime_ns:
            log(f"{k}: size OK, SHA-256 OK (verified earlier for this exact file)")
        else:
            log(f"{k}: size OK; no valid verification record - hashing now ...")
            got = sha256_file(p, k)
            if got != f["sha256"]: fail(f"{k} SHA-256 mismatch ({got[:16]}...). File kept, not deleted. Re-run cell 1.")
            verified[f["name"]] = dict(sha256=got, size=st.st_size, mtime_ns=st.st_mtime_ns, verified_utc=TS)
            (MODELS / ".verified.json").write_text(json.dumps(verified, indent=1)); log(f"{k}: SHA-256 OK")

    # ---- 3. GPUs ---------------------------------------------------------------------------------------------------
    g = gpus()
    if LIVE: g = [dict(x, used=448, free=x["total"] - 448) for x in g]
    for x in g: log(f"GPU {x['i']}: {x['name']}  total {x['total']} MiB  used {x['used']} MiB  free {x['free']} MiB")
    if len(g) < 2: fail(f"need 2 GPUs, found {len(g)}")
    if not all("T4" in x["name"] for x in g): log("WARNING: not both GPUs are Tesla T4; the tested setup assumed 2x T4")
    busy = [x for x in g if x["used"] > 600]
    if busy: fail(f"GPU memory already in use on {[x['i'] for x in busy]} ({[x['used'] for x in busy]} MiB) by a process I do not own. Not starting.")

    # ---- 4. fit estimate (never silently chooses another context) ----------------------------------------------------
    e = fit_estimate(ctx, KV_FORMAT, g)
    log(f"FIT ESTIMATE for {CONTEXT} ({ctx:,} tokens, KV {e['kvfmt']}): weights {WEIGHTS_MIB/1024:.1f} GiB + KV {e['kv_gib']:.1f} GiB + reserve "
        f"{len(g)*RESERVE_MIB_PER_GPU/1024:.1f} GiB = {e['need_gib']:.1f} GiB needed vs {e['capacity_gib']:.1f} GiB free on both GPUs")
    if not e["fits"]:
        log(f"  -> does NOT fit in VRAM alone; about {e['spill_gib']:.1f} GiB would have to spill to host RAM (KV offload) or experts to RAM. Decoding would be much slower.")
        if KV_OFFLOAD == "off": fail("estimate does not fit and KV_OFFLOAD='off'. Choose a smaller CONTEXT or KV_FORMAT='fp8'/'k8v4'.")
        if not ALLOW_HOST_KV_SPILL: fail(f"{CONTEXT} does not fit in VRAM by estimate. Set ALLOW_HOST_KV_SPILL=True to accept host-RAM spill, "
                                         "or pick a smaller CONTEXT / KV_FORMAT='fp8'. Nothing was started.")
        mem_avail = float(re.search(r"MemAvailable:\s+(\d+)", open("/proc/meminfo").read()).group(1)) / 1048576
        if mem_avail - e["spill_gib"] < MIN_RAM_FREE_GB: fail(f"host RAM too small for the spill: MemAvailable {mem_avail:.1f} GiB, spill {e['spill_gib']:.1f} GiB, need {MIN_RAM_FREE_GB} GiB spare")
        log(f"  spill accepted explicitly (ALLOW_HOST_KV_SPILL=True); host RAM available {mem_avail:.1f} GiB")
    else:
        log(f"  -> fits by estimate with about {e['capacity_gib']-e['need_gib']:.1f} GiB spare in total (the per-GPU split is not exactly even)")

    # ---- 5. API key (never printed) --------------------------------------------------------------------------------
    KEYFILE.parent.mkdir(parents=True, exist_ok=True)
    if DRY_RUN and not KEYFILE.exists(): log("DRY_RUN: no key file yet; a real start would create one (mode 600)")
    elif not KEYFILE.exists():
        old = os.umask(0o077); KEYFILE.write_text(secrets.token_urlsafe(32)); os.umask(old); os.chmod(KEYFILE, 0o600)
        log(f"created a new API key file {KEYFILE} (mode 600; value not shown)")
    else:
        os.chmod(KEYFILE, 0o600); log(f"using the existing API key file {KEYFILE} (mode 600; value not shown)")
    _KEY = KEYFILE.read_text().strip() if KEYFILE.exists() else None
    if _KEY: ENV["STRATA_API_KEY"] = _KEY

    # ---- 6. profile (a COPY of the tested profile with only --max-context / KV options changed) ---------------------------
    prof = json.loads(BASE_PROFILE.read_text())
    args = list(prof["args"])
    if "--max-context" not in args: fail("base profile has no --max-context; unexpected format, refusing to guess")
    args[args.index("--max-context") + 1] = str(ctx)
    for flag in ("--kv", "--kv-offload"):
        while flag in args: i = args.index(flag); del args[i:i+2]
    if KV_FORMAT != "auto": args += ["--kv", KV_FORMAT]
    if KV_OFFLOAD != "auto": args += ["--kv-offload", KV_OFFLOAD]
    prof["args"] = args; prof["args_written"] = args; prof["parallel"] = PARALLEL; prof["port"] = PORT
    engine_log = LOGS / f"engine_{TS}_{CONTEXT}.log"; prof["log"] = str(engine_log)
    newprof = HOME / "profiles" / f"inkling-2-mini-sq-20-{CONTEXT.lower()}.json"
    newprof.parent.mkdir(parents=True, exist_ok=True); newprof.write_text(json.dumps(prof, indent=1))
    server_log = LOGS / f"server_{TS}_{CONTEXT}.log"
    cmd = [str(strata), "serve", "--profile", str(newprof), "--host", HOST, "--port", str(PORT), "--parallel", str(PARALLEL), "--offline"]
    log("COMMAND (API key comes from env STRATA_API_KEY, not shown):")
    log("  " + " ".join(cmd))
    log(f"  profile engine args: {' '.join(args)}   (+ --gpus 1,0 --layer-split auto added by STRATA from gpu_roles: Main=GPU1, Helper=GPU0)")
    log(f"  logs: {server_log}  {engine_log}")
    if DRY_RUN: log("RESULT: DRY_RUN - all checks done, nothing started"); return

    # ---- 7. start (detached, survives the cell) --------------------------------------------------------------------
    with open(server_log, "ab") as out:
        proc = subprocess.Popen(cmd, env=ENV, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True, cwd=str(HOME))
    log(f"started pid {proc.pid}; loading the model (about 70-120 s) ...")
    t0, ready, info = time.time(), False, None
    while time.time() - t0 < WAIT_READY_S:
        time.sleep(5)
        if proc.poll() is not None:
            tail = redact(sh(["tail", "-n", "40", str(server_log)]))
            log("server log tail:\n" + tail); fail(f"server exited with code {proc.returncode} during startup")
        try: info = api_get("/v1/models", _KEY, 5); ready = True; break
        except Exception: pass
        if int(time.time() - t0) % 30 < 5: log(f"  still loading ... {int(time.time()-t0)} s")
    if not ready:
        log("server log tail:\n" + redact(sh(["tail", "-n", "30", str(server_log)])))
        fail(f"not ready within {WAIT_READY_S} s. The process (pid {proc.pid}) is still running; I did not kill it. Inspect the logs.")

    # ---- 8. verify ------------------------------------------------------------------------------------------------
    elog = engine_log.read_text(errors="replace") if engine_log.exists() else sh(["cat", str(HOME/'data/strata/install/strata-inkling-2-mini-sq-20.log')])
    m = re.search(r"--max-context (\d+)", elog + redact(server_log.read_text(errors="replace")))
    got_ctx = int(m.group(1)) if m else None
    log(f"engine started with --max-context {got_ctx} (requested {ctx})")
    if got_ctx != ctx: fail(f"the engine's context ({got_ctx}) does not match the request ({ctx}). Server left running for inspection; I did not change it.")
    scope = listener_scope(); log(f"listening addresses on :{PORT} -> {sorted(scope)}  (0100007F = 127.0.0.1)")
    if scope - {"0100007F"}: log("WARNING: something listens on a non-loopback address! Investigate; I did not change it.")
    for ln in elog.splitlines():
        if re.search(r"Loaded .*experts=|memory:|Host KV|Auto Host KV|EP2|error|fail", ln, re.I): log("  engine: " + ln[:260])
    g2 = gpus()
    for x in g2: log(f"GPU {x['i']} after load: used {x['used']} MiB, free {x['free']} MiB")
    res = LOGS / f"resources_{TS}_{CONTEXT}.log"
    res.write_text("\n".join([sh(["nvidia-smi"]), sh(["free", "-h"]), sh(["df", "-h", "/kaggle/temp", "/kaggle/working"]),
                              (pathlib.Path('/sys/fs/cgroup/memory.current').read_text() if pathlib.Path('/sys/fs/cgroup/memory.current').exists() else ""),
                              (pathlib.Path('/sys/fs/cgroup/memory.events').read_text() if pathlib.Path('/sys/fs/cgroup/memory.events').exists() else "")]))
    log(f"resource snapshot: {res}")
    log(f"/v1/models: {json.dumps(info)[:400]}")
    log("=" * 100)
    log(f"RESULT: SUCCESS - STRATA is up. pid {proc.pid}, context {CONTEXT} ({ctx:,} tokens), parallel {PARALLEL}, http://{HOST}:{PORT}/v1 (localhost only).")
    log("Not yet verified by this cell: an actual text/image request. Validate from Windows (README section 6). The API key is in "
        f"{KEYFILE} (mode 600).")

main()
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
    print("A start-server worker is ALREADY running; not starting another."); show(old)
    print("follow it with:  !tail -f /kaggle/working/logs/start_server_latest.log")
else:
    body = WORKER_SRC
    for name, val in CFG.items():                         # inject the options chosen at the top of this cell into the worker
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
state = ("success" if "RESULT: SUCCESS" in txt else "already_running" if "NOT STARTING" in txt else "dry_run" if "RESULT: DRY_RUN" in txt else "failed")
put(state=state, exit_code=rc, finished_utc=datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ"))
''')
    STATUS.write_text(json.dumps(dict(state="starting", pid=None, started_utc=TS, log=str(OUT))))
    p = subprocess.Popen([sys.executable, "-I", str(WRAPPER)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True, close_fds=True)
    try:
        if LATEST.is_symlink() or LATEST.exists(): LATEST.unlink()
        LATEST.symlink_to(OUT)
    except Exception: pass
    print(f"Step 3 started in the background (launcher pid {p.pid}): context={CONTEXT} parallel={PARALLEL} kv={KV_FORMAT} dry_run={DRY_RUN}. This cell is free.")
    print(f"  follow:  !tail -f {LATEST}      status: re-run this cell, or  !cat {STATUS}")
    print("  loading the model takes about 45-120 s after the checks (the first run also hashes the 20 GB file, about 1-2 min).")
    t0 = time.time()
    while WAIT_FOR_RESULT_S and time.time() - t0 < WAIT_FOR_RESULT_S and read_status().get("state") in ("starting", "running"): time.sleep(2)
    if WAIT_FOR_RESULT_S:
        show(read_status()); print(OUT.read_text(errors="replace")[-2500:] if OUT.exists() else "")
