# =====================================================================================================================
# KAGGLE CELL 3 - STOP THE STRATA SERVER (manual, deliberate)
# Paste into a Kaggle notebook cell (or:  python3 cell3_stop_server.py).  Safe to re-run; does nothing if no server runs.
#
#  - stops ONLY the STRATA serve process (serve/server.py) and its engine (strata-inkling --serve)
#  - NEVER touches sshd, cloudflared, Jupyter, the notebook kernel, log streamers or anything else
#  - sends SIGTERM and waits; SIGKILL is used ONLY if FORCE_KILL = True and the process is still alive after the wait
#  - never deletes model files, logs, the API key or the profile; the model files stay for a quick restart with cell 2
#  - confirms both GPUs are released and port 8080 is free; log: /kaggle/working/logs/stop_<UTC timestamp>.log
# Stopping unloads the model from VRAM. Starting again (cell 2) takes about 45-120 s; no download is needed in the same session.
# =====================================================================================================================
import os, re, time, signal, socket, subprocess, datetime, pathlib, json, hashlib

DRY_RUN     = False    # True = only list what would be stopped
WAIT_S      = 60       # time allowed for a clean exit after SIGTERM
SAVE_MANIFEST = True   # save a verified runtime-state manifest BEFORE stopping (if it cannot be saved and verified, nothing is stopped)
FORCE_KILL  = False    # True = SIGKILL the STRATA processes that survive the wait (still only STRATA processes)
# ---------------------------------------------------------------------------------------------------------------------
LOGS = pathlib.Path("/kaggle/working/logs"); LOGS.mkdir(parents=True, exist_ok=True)
TS = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ"); LOGFILE = LOGS / f"stop_{TS}.log"
ENV = dict(os.environ, LD_LIBRARY_PATH="/usr/local/nvidia/lib64:" + os.environ.get("LD_LIBRARY_PATH", ""), PATH="/opt/bin:" + os.environ.get("PATH", ""))

def log(m=""):
    line = f"{datetime.datetime.now(datetime.timezone.utc).strftime('%H:%M:%S')}Z {m}"
    print(line, flush=True)
    with open(LOGFILE, "a", encoding="utf-8") as f: f.write(line + "\n")

def cmdline(pid):
    try: return open(f"/proc/{pid}/cmdline", "rb").read().replace(b"\0", b" ").decode(errors="replace")
    except Exception: return ""

def is_server(c):
    """STRATA's Python server: `.../terminal/<ver>/strata.py serve --profile ...` (as started by cell 2) or `.../serve/server.py` (as started by `strata launch`)"""
    return bool(re.search(r"/serve/server\.py\b", c) or re.search(r"/terminal/[^ ]+/strata\.py\s+serve\b", c))

def strata_pids():
    """exact match on STRATA's own server + engine only; the match never includes sshd/cloudflared/jupyter/this script"""
    out = []
    for p in filter(str.isdigit, os.listdir("/proc")):
        pid = int(p)
        if pid == os.getpid(): continue
        c = cmdline(pid)
        if is_server(c) or re.search(r"strata-inkling\S*\s+--serve\b", c): out.append(pid)
    return sorted(out)

def alive(pid):
    try: return open(f"/proc/{pid}/stat").read().rsplit(")", 1)[1].split()[0] != "Z"
    except Exception: return False

def gpus():
    try:
        o = subprocess.run(["nvidia-smi", "--query-gpu=index,memory.used", "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=30, env=ENV).stdout
        return [tuple(int(x) for x in l.split(",")) for l in o.strip().splitlines()]
    except Exception: return []

def port_open():
    s = socket.socket(); s.settimeout(1.5)
    try: s.connect(("127.0.0.1", 8080)); return True
    except Exception: return False
    finally: s.close()

HOME = pathlib.Path("/kaggle/temp/strata-home"); WT = pathlib.Path("/kaggle/working/web_tool"); PACK_DIR = pathlib.Path("/kaggle/working/strata_compiled")
MANIFEST_LATEST = PACK_DIR / "last_known_good_manifest.json"          # persistent (survives a fresh container)
SECRET_RE = re.compile(r"(key|token|secret|passw|auth|bearer|credential)", re.I)

def scrub(o, k=""):
    """remove anything secret-looking: values of secret-named keys, and any token-like long string"""
    if isinstance(o, dict): return {a: scrub(b, a) for a, b in o.items()}
    if isinstance(o, list): return [scrub(x, k) for x in o]
    if isinstance(o, str):
        if SECRET_RE.search(k) and k not in ("tokenizer",): return "<REDACTED>"
        return re.sub(r"\b(sk-|hf_|ghp_|eyJ)[A-Za-z0-9_\-\.]{12,}", "<REDACTED>", o)
    return o

def sha256_small(p):
    try: return hashlib.sha256(pathlib.Path(p).read_bytes()).hexdigest()
    except Exception: return None

def arg_after(args, flag):
    try: return args[args.index(flag) + 1]
    except Exception: return None

def build_manifest(pids):
    """facts read from the RUNNING processes and files; nothing secret (command lines are scrubbed, key files never read)"""
    m = dict(schema=1, saved_utc=TS, purpose="restore the last known working STRATA configuration on a fresh Kaggle container; contains NO secrets / API keys")
    try: host = os.uname().nodename
    except Exception: host = "?"
    m["container"] = host
    tdir = HOME / "data" / "terminal"
    cur = ""
    try: cur = (tdir / "current" / "VERSION").read_text().strip()
    except Exception: pass
    def rd(p):
        try: return pathlib.Path(p).read_text().strip()
        except Exception: return None
    engs = sorted((HOME / "data" / "strata" / "components").glob("shapes/inkling2/engine/*/strata-inkling"))
    comp_engs = sorted(p.name for p in (HOME / "data" / "strata" / "components" / "engine").glob("*")) if (HOME / "data" / "strata" / "components" / "engine").exists() else []
    m["runtime"] = dict(terminal_version=cur, terminal_commit=rd(tdir / "current" / "COMMIT"), terminal_dirs=sorted(p.name for p in tdir.glob("*") if p.is_dir()),
                        inkling_engine_dirs=[e.parent.name for e in engs], inkling_engine_binary_sha256=[sha256_small(e) for e in engs], cuda_engine_dirs=comp_engs,
                        python=rd("/proc/self/comm") and __import__("sys").version.split()[0])
    pm = {}
    try: pm = json.loads((PACK_DIR / "manifest.json").read_text())
    except Exception: pass
    m["restore_archive"] = dict(path=str(PACK_DIR / "strata_runtime.tar.gz"), pc_copy=r"D:\Ai_projects\kaggle3\restore_package\strata_runtime.tar.gz", manifest=pm,
                                actual_sha256=sha256_small(PACK_DIR / "strata_runtime.tar.gz") if (PACK_DIR / "strata_runtime.tar.gz").exists() and (PACK_DIR / "strata_runtime.tar.gz").stat().st_size < 4 * 2**30 else None,
                                restore_with="one_click_server_restore.py (verifies SHA-256 then extracts; never the official installer / releases/latest)")
    # processes
    procs = []
    for p in pids:
        c = cmdline(p).split()
        procs.append(dict(pid=p, argv=scrub(c)))
    m["processes"] = procs
    eng = next((x for x in procs if any("strata-inkling" in a for a in x["argv"])), None)
    srv = next((x for x in procs if is_server(" ".join(x["argv"]))), None)
    ea = eng["argv"] if eng else []
    m["server"] = dict(serve_argv=srv["argv"] if srv else None, engine_argv=ea or None,
                       host=arg_after(srv["argv"], "--host") if srv else None, port=arg_after(srv["argv"], "--port") if srv else None,
                       offline=("--offline" in srv["argv"]) if srv else None, parallel=arg_after(srv["argv"], "--parallel") if srv else None,
                       max_context=arg_after(ea, "--max-context"), kv_flags={f: arg_after(ea, f) for f in ("--kv", "--kv-offload", "--kv-format") if f in ea} or "none (KV auto)",
                       gpus=arg_after(ea, "--gpus"), layer_split=arg_after(ea, "--layer-split"))
    # profile actually used
    prof_path = arg_after(srv["argv"], "--profile") if srv else None
    prof = None
    if prof_path:
        try: prof = scrub(json.loads(pathlib.Path(prof_path).read_text()))
        except Exception: prof = None
    m["profile"] = dict(path=prof_path, content=prof, sha256=sha256_small(prof_path) if prof_path else None)
    # models: identity + pinned/verified hashes (hash records written by cell 1/2 after a full SHA-256)
    models = {}
    for dbp in sorted(pathlib.Path("/kaggle/temp").glob("strata-models*/.verified.json")):
        try:
            for fn, rec in json.loads(dbp.read_text()).items():
                models[fn] = dict(dir=str(dbp.parent), sha256=rec.get("sha256"), size=rec.get("size"), verified_utc=rec.get("verified_utc"))
        except Exception: pass
    used = [arg_after(ea, "--native"), arg_after(ea, "--vision")]
    m["models"] = dict(in_use=[u for u in used if u], verified_hash_records=models,
                       source="https://huggingface.co/strata-engine/Inkling-2-Mini-Strata (files named in in_use; hashes in verified_hash_records)")
    # gateway
    gw = {}
    try: gw["config"] = scrub(json.loads((WT / "config.json").read_text()))
    except Exception: gw["config"] = None
    gw["restore_manifest"] = None
    try: gw["restore_manifest"] = json.loads((WT / "restore_manifest.json").read_text())
    except Exception: pass
    gw["pid_file"] = rd(WT / "gateway.pid"); gw["port_8090_open"] = False
    try:
        s = socket.socket(); s.settimeout(1.5); s.connect(("127.0.0.1", 8090)); gw["port_8090_open"] = True; s.close()
    except Exception: pass
    gw["source_dir_sha256"] = {f.relative_to(WT / "gateway").as_posix(): sha256_small(f) for f in sorted((WT / "gateway").rglob("*.py"))} if (WT / "gateway").exists() else None
    gw["start_with"] = "cell4_web_tool.py (ACTION=start) after cell2; web_tool_restore.py before cell2"
    m["gateway"] = gw
    m["gpu_used_mib_at_save"] = gpus()
    m["restore_order"] = ["one_click_server_restore.py", "cell1_restore_model.py (v1 into strata-models-v1)", "web_tool_restore.py", "cell2_start_server.py (CONTEXT/PARALLEL/KV as in this manifest)", "cell4_web_tool.py", "link_with_pc.py (Windows)"]
    return m

def save_manifest(pids):
    """write + read back + compare; returns the path or None"""
    try:
        m = build_manifest(pids)
        txt = json.dumps(m, indent=1, sort_keys=True)
        if SECRET_RE.search(re.sub(r'"(sha256|[a-z_]*sha256|restore_with|source|api_key_file)":', "", txt)) and re.search(r"STRATA_API_KEY=\S|Bearer \S", txt):
            log("MANIFEST REFUSED: secret-looking content found"); return None
        PACK_DIR.mkdir(parents=True, exist_ok=True)
        stamped = LOGS / f"runtime_manifest_{TS}.json"
        for dst in (stamped, MANIFEST_LATEST):
            tmp = dst.with_suffix(".tmp"); tmp.write_text(txt); os.replace(tmp, dst)
            back = dst.read_text()
            if hashlib.sha256(back.encode()).hexdigest() != hashlib.sha256(txt.encode()).hexdigest() or json.loads(back).get("schema") != 1: log(f"manifest verification failed for {dst}"); return None
        log(f"MANIFEST saved + verified: {MANIFEST_LATEST}  (copy {stamped.name}; sha256 {hashlib.sha256(txt.encode()).hexdigest()[:16]}...; context={m['server']['max_context']} parallel={m['server']['parallel']} kv={m['server']['kv_flags']} terminal={m['runtime']['terminal_version']})")
        return str(MANIFEST_LATEST)
    except Exception as ex:
        log(f"manifest could not be built: {type(ex).__name__}: {str(ex)[:200]}"); return None

def main():
    log(f"=== Cell 3: stop STRATA server (log {LOGFILE}) dry_run={DRY_RUN} force_kill={FORCE_KILL} ===")
    pids = strata_pids()
    if not pids:
        log(f"no STRATA server/engine process found. port 8080 open={port_open()}  GPU used MiB={gpus()}")
        log("RESULT: nothing to stop"); return
    for p in pids: log(f"will stop pid {p}: {cmdline(p)[:110]}")
    if DRY_RUN: log("RESULT: DRY_RUN - nothing stopped (no manifest written in a dry run)"); return
    if SAVE_MANIFEST and not save_manifest(pids):
        log("RESULT: NOT STOPPED - the runtime-state manifest could not be saved and verified first. Fix that (see lines above) or set SAVE_MANIFEST = False deliberately."); return
    # stop the Python server first (it owns the engine), then any engine left over
    for p in pids:
        if is_server(cmdline(p)):
            try: os.kill(p, signal.SIGTERM); log(f"SIGTERM -> {p}")
            except ProcessLookupError: pass
    t0 = time.time()
    while time.time() - t0 < WAIT_S and any(alive(p) for p in pids): time.sleep(1)
    left = [p for p in strata_pids()]
    for p in left:
        if "strata-inkling" in cmdline(p):
            try: os.kill(p, signal.SIGTERM); log(f"SIGTERM -> engine {p}")
            except ProcessLookupError: pass
    while time.time() - t0 < WAIT_S and strata_pids(): time.sleep(1)
    left = strata_pids()
    if left:
        if FORCE_KILL:
            for p in left:
                try: os.kill(p, signal.SIGKILL); log(f"SIGKILL -> {p} (FORCE_KILL)")
                except ProcessLookupError: pass
            time.sleep(3); left = strata_pids()
        else:
            log(f"STRATA processes still alive after {WAIT_S}s: {left}. I did not force-kill them. Set FORCE_KILL = True to allow SIGKILL of these STRATA processes only.")
    time.sleep(2)
    g = gpus(); po = port_open()
    log(f"after stop: STRATA processes={strata_pids()}  port 8080 open={po}  GPU used MiB={g}")
    free_gpu = bool(g) and all(m < 600 for _, m in g)
    if not left and not po and free_gpu: log("RESULT: SUCCESS - server stopped, GPUs released (model files untouched; run cell 2 to start again)")
    else: log("RESULT: INCOMPLETE - see lines above (GPU memory may take a few more seconds to be released: re-run to re-check)")

main()
