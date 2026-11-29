# =====================================================================================================================
# STEP 1 (Kaggle cell) - ONE-CLICK SERVER RESTORE, runs in the BACKGROUND (subprocess)
# Paste into a Kaggle notebook cell. The cell returns in about 1 second; the work runs in a detached process, so you can use the
# notebook/other cells while it works. Safe to re-run: it refuses to start a second worker while one is running.
#   follow progress :  !tail -f /kaggle/working/logs/restore_runtime_latest.log      (or re-run this cell: it prints the status)
#   status file     :  /kaggle/working/logs/restore_runtime_status.json   (state = running | success | partial | failed, exit code, pid)
# What the worker does: restore the compiled STRATA runtime from /kaggle/working/strata_compiled/ (SHA-256 checked) -> /kaggle/temp/strata-home,
# (no official-installer / releases/latest fallback: with no pack it fails); saves the pack only when missing. No models, no API key, never starts/stops a server,
# never touches llama.cpp, sshd, cloudflared or other processes. Next: step 2 cell1_restore_model.py, step 3 cell2_start_server.py.
# =====================================================================================================================
import os, sys, json, time, subprocess, pathlib, datetime

CHECK_ONLY        = False    # True = report only
REFRESH_PACK      = False    # True = rebuild the saved pack (old one kept as .bak)
WAIT_FOR_RESULT_S = 0        # 0 = return immediately (recommended). N = wait up to N seconds in this cell for the worker to finish
# ---------------------------------------------------------------------------------------------------------------------
LOGS   = pathlib.Path("/kaggle/working/logs"); LOGS.mkdir(parents=True, exist_ok=True)
WORKER = LOGS / "_worker_restore_runtime.py"
STATUS = LOGS / "restore_runtime_status.json"
LATEST = LOGS / "restore_runtime_latest.log"          # always points at the newest worker output
TS     = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
OUT    = LOGS / f"restore_runtime_out_{TS}.log"

WORKER_SRC = r'''# =====================================================================================================================
# STEP 1 (Kaggle cell) - ONE-CLICK SERVER RESTORE: bring back the compiled STRATA runtime (Terminal + native CUDA engine)
# Paste into a Kaggle notebook cell (or:  python3 one_click_server_restore.py).  Safe to re-run.
#
#   saved copy ("compiled" runtime pack):  /kaggle/working/strata_compiled/   (persistent across sessions)
#   restored to:                           /kaggle/temp/strata-home/            (ephemeral, per session)
#
#  - runtime already present  -> nothing is touched; the pack is created/refreshed only if missing
#  - pack present, runtime missing -> pack is checked (SHA-256) and extracted; nothing existing is overwritten
#  - neither -> installs the official STRATA Terminal from GitHub; the engine itself arrives with step 2 (the model download),
#               after which re-run this cell once to save the pack
#  The pack NEVER contains: model files, the API key (state/), logs, caches, profiles. No secrets are used or printed.
#  Never starts or stops a server and never touches llama.cpp, sshd, cloudflared or any existing process.
#  Log: /kaggle/working/logs/restore_runtime_<UTC timestamp>.log
# Then run, in order:  step 2 = cell1_restore_model.py (download + verify models) ; step 3 = cell2_start_server.py ; step 4 (Windows) = link_with_pc.py
# =====================================================================================================================
import os, sys, json, time, shutil, hashlib, tarfile, subprocess, datetime, pathlib

HOME      = pathlib.Path("/kaggle/temp/strata-home")
PACK_DIR  = pathlib.Path("/kaggle/working/strata_compiled")
PACK      = PACK_DIR / "strata_runtime.tar.gz"
MANIFEST  = PACK_DIR / "manifest.json"
LOGS      = pathlib.Path("/kaggle/working/logs")
EXPECT_TERMINAL = "0.1.69"   # baseline version; the pack is the ONLY source (no official installer, no releases/latest)
INCLUDE   = ["bin", "data", "config", "env.sh"]          # relative to HOME (data = Terminal + engine + install profile)
CREATE_PACK_IF_MISSING = True      # save the compiled runtime into /kaggle/working/strata_compiled when it is missing
REFRESH_PACK           = False     # True = rebuild the pack even if one exists (old one is kept as .bak)
MIN_FREE_WORKING_GB    = 4.0       # free space required on /kaggle/working before writing the pack
CHECK_ONLY             = False     # True = report only

TS = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
LOGS.mkdir(parents=True, exist_ok=True); LOGFILE = LOGS / f"restore_runtime_{TS}.log"

def log(m=""):
    line = f"{datetime.datetime.now(datetime.timezone.utc).strftime('%H:%M:%S')}Z {m}"
    print(line, flush=True)
    with open(LOGFILE, "a", encoding="utf-8") as f: f.write(line + "\n")

def fail(m):
    log(f"FAILED: {m}"); log("RESULT: FAILED (nothing was deleted)"); raise SystemExit(1)

ENV_SH = f"""# STRATA session env (no secrets)
export STRATA_HOME={HOME}/state
export STRATA_DATA_DIR={HOME}/data
export STRATA_BIN_DIR={HOME}/bin
export XDG_DATA_HOME={HOME}/data
export XDG_CACHE_HOME={HOME}/cache
export XDG_CONFIG_HOME={HOME}/config
export TMPDIR={HOME}/_tmp
export HF_HOME={HOME}/cache/hf
export PATH=/opt/bin:{HOME}/bin:$PATH
export LD_LIBRARY_PATH=/usr/local/nvidia/lib64:$LD_LIBRARY_PATH
"""
ENV = dict(os.environ, STRATA_HOME=str(HOME/"state"), STRATA_DATA_DIR=str(HOME/"data"), STRATA_BIN_DIR=str(HOME/"bin"), XDG_DATA_HOME=str(HOME/"data"),
           XDG_CACHE_HOME=str(HOME/"cache"), XDG_CONFIG_HOME=str(HOME/"config"), TMPDIR=str(HOME/"_tmp"), HF_HOME=str(HOME/"cache/hf"))
ENV["PATH"] = f"/opt/bin:{HOME/'bin'}:" + ENV.get("PATH", "")
ENV["LD_LIBRARY_PATH"] = "/usr/local/nvidia/lib64:" + ENV.get("LD_LIBRARY_PATH", "")

def engines(): return sorted((HOME/"data"/"strata"/"components").glob("shapes/inkling2/engine/*/strata-inkling"))
def terminal_ok(): return (HOME/"bin"/"strata").exists() and any((HOME/"data"/"terminal").glob("*/strata.py"))
def runtime_complete(): return terminal_ok() and bool(engines())
def terminal_version():
    try: return (HOME/"data"/"terminal"/"current"/"VERSION").read_text().strip()
    except Exception: return "?"
def runtime_is_baseline():
    return terminal_version() == EXPECT_TERMINAL and bool(engines()) and all(e.parent.name.startswith(EXPECT_TERMINAL + "-") for e in engines())

def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(16 << 20), b""): h.update(b)
    return h.hexdigest()

def gb(n): return f"{n/1e9:,.2f} GB"

def verify_runtime():
    """cheap functional checks of what is on disk (no server, no GPU needed)"""
    ok = True
    eng = engines()
    if not eng: log("engine: MISSING"); return False
    e = eng[-1]
    if not os.access(e, os.X_OK): log(f"engine not executable: {e}"); ok = False
    try:
        r = subprocess.run([str(e), "--help"], capture_output=True, text=True, timeout=60, env=ENV, cwd=str(e.parent))
        log(f"engine --help: exit {r.returncode}, {len((r.stdout or '') + (r.stderr or ''))} bytes of output  [{e.parent.name}]")
        ok &= r.returncode in (0, 1, 2) and "--serve" in (r.stdout + r.stderr)
    except Exception as ex: log(f"engine --help failed: {type(ex).__name__}"); ok = False
    try:
        r = subprocess.run([str(HOME/"bin"/"strata"), "--help"], capture_output=True, text=True, timeout=60, env=ENV)
        log(f"strata --help: exit {r.returncode}"); ok &= r.returncode == 0
    except Exception as ex: log(f"strata --help failed: {type(ex).__name__}"); ok = False
    return ok

def make_pack():
    free = shutil.disk_usage("/kaggle/working").free
    if free < MIN_FREE_WORKING_GB * 1e9: fail(f"only {gb(free)} free on /kaggle/working (need {MIN_FREE_WORKING_GB} GB)")
    PACK_DIR.mkdir(parents=True, exist_ok=True)
    if PACK.exists():
        bak = PACK.with_suffix(f".bak_{TS}.gz"); PACK.rename(bak); log(f"kept the old pack as {bak.name}")
    tmp = PACK_DIR / f".building_{TS}.tar.gz"
    log(f"creating the compiled-runtime pack {PACK} (source {HOME}: {', '.join(INCLUDE)}; excluded: state/ (API key), cache, logs, profiles, models) ...")
    t0 = time.time()
    with tarfile.open(tmp, "w:gz", compresslevel=3) as tf:
        for item in INCLUDE:
            p = HOME / item
            if p.exists(): tf.add(p, arcname=item)
    tmp.rename(PACK)
    digest = sha256(PACK)
    eng = engines()[-1].parent.name if engines() else "?"
    term = sorted(p.name for p in (HOME/"data"/"terminal").glob("*") if p.is_dir())
    MANIFEST.write_text(json.dumps(dict(created_utc=TS, sha256=digest, bytes=PACK.stat().st_size, terminal_versions=term, engine=eng,
                                        python=sys.version.split()[0], note="no model files, no API key; extract into /kaggle/temp/strata-home"), indent=1))
    log(f"pack saved: {gb(PACK.stat().st_size)} in {time.time()-t0:.0f}s, sha256 {digest[:16]}...  manifest {MANIFEST.name}")

def restore_from_pack():
    man = json.loads(MANIFEST.read_text()) if MANIFEST.exists() else {}
    log(f"found pack {PACK} ({gb(PACK.stat().st_size)}); manifest: terminal {man.get('terminal_versions')} engine {man.get('engine')} created {man.get('created_utc')}")
    if EXPECT_TERMINAL not in (man.get("terminal_versions") or []): fail(f"pack manifest does not list Terminal {EXPECT_TERMINAL}: {man.get('terminal_versions')}. Not extracting.")
    log("checking pack integrity (SHA-256) ...")
    got = sha256(PACK)
    if man.get("sha256") and got != man["sha256"]: fail("pack SHA-256 does not match its manifest: pack is damaged. I will NOT extract it. Delete it yourself or re-create it (REFRESH_PACK)")
    log(f"pack SHA-256 OK ({got[:16]}...)")
    need = int(PACK.stat().st_size * 2.0)
    if shutil.disk_usage("/kaggle/temp").free < need + 3e9: fail("not enough free space on /kaggle/temp to extract the pack")
    HOME.mkdir(parents=True, exist_ok=True)
    with tarfile.open(PACK, "r:gz") as tf:
        members, skipped = [], 0
        for m in tf.getmembers():
            if m.name.startswith("/") or ".." in pathlib.PurePosixPath(m.name).parts: fail(f"unsafe path in pack: {m.name}")
            if (HOME / m.name).exists() and not m.isdir(): skipped += 1; continue     # never overwrite what is already there
            members.append(m)
        tf.extractall(HOME, members=members)
    for d in ("state", "cache", "_tmp", "_dl", "profiles"): (HOME/d).mkdir(parents=True, exist_ok=True)
    log(f"extracted {len(members)} entries into {HOME} ({skipped} already existed and were left alone)")

def main():
    log(f"=== STEP 1: one-click server restore  (log {LOGFILE}) ===")
    log(f"host={os.uname().nodename} python={sys.version.split()[0]} CHECK_ONLY={CHECK_ONLY}")
    pathlib.Path("/kaggle/temp").mkdir(parents=True, exist_ok=True)      # absent on a fresh container; designated ephemeral storage
    log(f"/kaggle/temp free {gb(shutil.disk_usage('/kaggle/temp').free)}; /kaggle/working free {gb(shutil.disk_usage('/kaggle/working').free)}")
    log(f"saved pack present: {PACK.exists()}   runtime in {HOME}: terminal={terminal_ok()} engine={bool(engines())}")
    try:
        busy = [p for p in filter(str.isdigit, os.listdir("/proc")) if b"setup.py" in open(f"/proc/{p}/cmdline", "rb").read()]
    except Exception: busy = []
    if busy: fail(f"a STRATA installer is running (pid {','.join(busy)}); not touching anything")
    if CHECK_ONLY: log("RESULT: CHECK_ONLY done"); return

    if runtime_complete():
        if not runtime_is_baseline():
            fail(f"a DIFFERENT runtime is present in {HOME} (terminal {terminal_version()}, engines {[e.parent.name for e in engines()]}); baseline is {EXPECT_TERMINAL}. "
                 f"Not overwriting. Move {HOME} aside (rename, do not delete), then re-run this step to restore the verified pack.")
        log(f"runtime already present and is the baseline (Terminal {EXPECT_TERMINAL}): nothing to restore")
    elif PACK.exists():
        restore_from_pack()
    else:
        fail("no saved pack and no runtime. This script no longer runs the official installer / releases/latest. Upload strata_runtime.tar.gz + manifest.json from the PC restore_package to /kaggle/working/strata_compiled/ and re-run.")
    (HOME/"env.sh").write_text(ENV_SH) if not (HOME/"env.sh").exists() else None
    for d in ("state", "cache", "_tmp", "_dl", "profiles"): (HOME/d).mkdir(parents=True, exist_ok=True)

    if terminal_ok() and not engines():
        log("Terminal is installed; the native engine is not there yet. It is fetched together with the models in step 2 (cell1_restore_model.py). "
            "After step 2, run this cell once more to save the compiled pack.")
        log("RESULT: PARTIAL - Terminal ready; go to step 2"); return
    if not runtime_complete(): fail("runtime still incomplete after restore")
    if not runtime_is_baseline(): fail(f"after restore the runtime is not the baseline: terminal {terminal_version()} (expected {EXPECT_TERMINAL}). Stopping.")
    log(f"baseline confirmed: Terminal {terminal_version()}, engine(s) {[e.parent.name for e in engines()]}")
    if not verify_runtime(): fail("runtime files are present but failed the functional check (see lines above)")
    if (not PACK.exists() and CREATE_PACK_IF_MISSING) or REFRESH_PACK: make_pack()
    elif PACK.exists(): log(f"pack already saved: {PACK}")
    log("RESULT: SUCCESS - STRATA runtime restored and verified. Next: step 2 = cell1_restore_model.py (download + verify models).")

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
if old.get("state") == "running" and alive(old.get("pid", -1)):
    print("A restore worker is ALREADY running; not starting another."); show(old)
    print("follow it with:  !tail -f /kaggle/working/logs/restore_runtime_latest.log")
else:
    body = (WORKER_SRC.replace("CHECK_ONLY             = False", f"CHECK_ONLY             = {CHECK_ONLY}")
                      .replace("REFRESH_PACK           = False", f"REFRESH_PACK           = {REFRESH_PACK}"))
    WORKER.write_text(body)
    wrapper = f"""
import json, subprocess, sys, datetime, os
S = {str(STATUS)!r}
def put(**k):
    d = json.load(open(S)) if os.path.exists(S) else {{}}
    d.update(k); json.dump(d, open(S, "w"), indent=1)
put(state="running", pid=os.getpid(), started_utc={TS!r}, finished_utc=None, exit_code=None, log={str(OUT)!r})
rc = subprocess.run([sys.executable, "-I", {str(WORKER)!r}], stdout=open({str(OUT)!r}, "ab"), stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL).returncode
txt = open({str(OUT)!r}, errors="replace").read()
state = "success" if "RESULT: SUCCESS" in txt else "partial" if "RESULT: PARTIAL" in txt or "CHECK_ONLY done" in txt else "failed"
put(state=state, exit_code=rc, finished_utc=datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ"))
"""
    wf = LOGS / "_wrapper_restore_runtime.py"; wf.write_text(wrapper)
    STATUS.write_text(json.dumps(dict(state="starting", pid=None, started_utc=TS, log=str(OUT))))
    p = subprocess.Popen([sys.executable, "-I", str(wf)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True, close_fds=True)
    try:
        if LATEST.is_symlink() or LATEST.exists(): LATEST.unlink()
        LATEST.symlink_to(OUT)
    except Exception: pass
    print(f"Step 1 started in the background (launcher pid {p.pid}). This cell is free; you can run other cells.")
    print(f"  follow:  !tail -f {LATEST}      status: re-run this cell, or  !cat {STATUS}")
    t0 = time.time()
    while WAIT_FOR_RESULT_S and time.time() - t0 < WAIT_FOR_RESULT_S and read_status().get("state") in ("starting", "running"): time.sleep(2)
    if WAIT_FOR_RESULT_S:
        show(read_status()); print(OUT.read_text(errors="replace")[-1500:] if OUT.exists() else "")
