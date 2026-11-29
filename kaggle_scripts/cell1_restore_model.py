# =====================================================================================================================
# STEP 2 (Kaggle cell) - DOWNLOAD / VERIFY Inkling-2-Mini SQ-20 + Vision, runs in the BACKGROUND (subprocess)
# Paste into a Kaggle notebook cell. The cell returns in about 1 second; downloading and hashing run in a detached process (NO thread inside
# your notebook kernel, so no repeating progress output can ever appear in a cell). Safe to re-run; never starts a second worker.
#   follow progress :  !tail -f /kaggle/working/logs/download_models_latest.log
#   status          :  !cat /kaggle/working/logs/download_models_status.json     (running | success | failed | check_only)
# The worker uses STRATA's resumable downloader (strata install --no-start: it NEVER starts a server), skips complete valid files, verifies
# size + SHA-256 against the pinned values, never touches /kaggle/working/models, llama.cpp or any other process. No secrets involved.
# =====================================================================================================================
import os, re, sys, json, time, subprocess, pathlib, datetime, threading

CHECK_ONLY        = False   # True = only inspect and report; downloads/installs nothing
VERIFY_HASH       = True    # full SHA-256 of both files after download (about 1-3 min for 20 GB). Keep True.
WAIT_FOR_RESULT_S = 0       # 0 = return immediately (recommended); N = wait up to N seconds in this cell and print the result
# ---------------------------------------------------------------------------------------------------------------------
# One-off clean-up: stop a progress reporter thread left in THIS kernel by an older, interrupted version of this cell (no restart needed).
for _t in threading.enumerate():
    try:
        if getattr(_t, "_target", None) is not None and _t._target.__name__ == "progress_thread" and _t._args:
            _t._args[0].set(); print(f"stopped a leftover progress thread from an earlier run ({_t.name})")
    except Exception: pass

LOGS   = pathlib.Path("/kaggle/working/logs"); LOGS.mkdir(parents=True, exist_ok=True)
WORKER = LOGS / "_worker_download_models.py"; WRAPPER = LOGS / "_wrapper_download_models.py"
STATUS = LOGS / "download_models_status.json"; LATEST = LOGS / "download_models_latest.log"
TS  = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
OUT = LOGS / f"download_models_out_{TS}.log"
CFG = dict(CHECK_ONLY=CHECK_ONLY, VERIFY_HASH=VERIFY_HASH)

WORKER_SRC = r'''# =====================================================================================================================
# KAGGLE CELL 1 - RESTORE STRATA RUNTIME + DOWNLOAD / VERIFY Inkling-2-Mini SQ-20 and Vision
# Paste this whole cell into a Kaggle notebook cell (or run:  python3 cell1_restore_model.py).  Safe to re-run.
#
#  - requires the baseline runtime (Terminal 0.1.69 + engine 0.1.69) already restored by step 1; NEVER runs the official installer / releases/latest
#  - downloads SQ-20 and Vision with STRATA's own resumable downloader (.part / .part.chunks / .part.src are kept)
#  - checks free disk space BEFORE downloading; never overwrites a file that is already complete and valid
#  - verifies size + SHA-256 of both files against the pinned values below
#  - never starts a server, never stops/kills any process, never touches /kaggle/working/models or llama.cpp
#  - logs: /kaggle/working/logs/restore_<UTC timestamp>.log   (new file per run, old logs are never deleted)
# No secrets are used or printed by this cell.
# =====================================================================================================================
import os, sys, re, json, time, shutil, hashlib, subprocess, threading, datetime, pathlib

# ----------------------------------------------------- CONFIG (edit only if you know why) -------------------------
HOME      = pathlib.Path("/kaggle/temp/strata-home")      # STRATA runtime (ephemeral, re-created every session)
MODELS    = pathlib.Path("/kaggle/temp/strata-models-v1") # v1 model storage (ephemeral). Kept SEPARATE from strata-models (v2 files) so 0.1.69 never adopts v2 files
EXPECT_TERMINAL = "0.1.69"                                 # baseline runtime: restored from the verified pack ONLY (one_click_server_restore.py)
EXPECT_ENGINE_PREFIX = "0.1.69-"
LOGS      = pathlib.Path("/kaggle/working/logs")          # persistent logs
FAMILY, MODEL = "inkling-2-mini", "SQ-20"
FILES = {                                                  # pinned values (match the Hugging Face SHA256SUMS)
    "SQ-20":  dict(name="Inkling-2-Mini-SQ-20.strata",     size=19_346_685_952,
                   sha256="0bbfd52344f0dd4779a7807b5f73554a812f24c035e6877b63cd0d499f7e1b97"),
    "Vision": dict(name="Inkling-2-Mini-Vision.strata",    size=636_526_592,
                   sha256="6589eff47f9c20bc3a032faa3d449f10bf4f04a84cc6b2ee8a44d51d2b6fc677"),
}
INSTALL_SH_URL = "https://github.com/Niko1221/Strata/releases/latest/download/install.sh"
VERIFY_HASH         = True    # full SHA-256 of both files after download (about 1-3 min for 20 GB). Keep True.
RECLAIM_PAGE_CACHE  = True    # after hashing, drop the page cache of the two model files ONLY (posix_fadvise DONTNEED)
SAFETY_MARGIN_GB    = 3.0     # free space that must remain after the download
RUNTIME_NEED_GB     = 3.0     # runtime + engine + tokenizer pack (about 1.3 GB measured; 3 GB leaves room)
PROGRESS_EVERY_S    = 15
CHECK_ONLY          = False   # True = only inspect and report; installs/downloads nothing
# --------------------------------------------------------------------------------------------------------------------

MD = MODELS / "models" / FAMILY
VERIFIED_DB = MODELS / ".verified.json"                    # size+mtime+sha256 record, used by cell 2 to avoid re-hashing
TS = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
LOGS.mkdir(parents=True, exist_ok=True)
LOGFILE = LOGS / f"restore_{TS}.log"
_lock = threading.Lock()

def log(msg=""):
    line = f"{datetime.datetime.now(datetime.timezone.utc).strftime('%H:%M:%S')}Z {msg}"
    with _lock:
        print(line, flush=True)
        with open(LOGFILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")

def gb(n):  return f"{n/1e9:,.2f} GB"
def fail(msg):
    log(f"FAILED: {msg}")
    log("RESULT: FAILED (nothing was deleted; re-run this cell to resume)")
    raise SystemExit(1)

def env_for_strata():
    e = dict(os.environ)
    e.update(STRATA_HOME=str(HOME/"state"), STRATA_DATA_DIR=str(HOME/"data"), STRATA_BIN_DIR=str(HOME/"bin"),
             XDG_DATA_HOME=str(HOME/"data"), XDG_CACHE_HOME=str(HOME/"cache"), XDG_CONFIG_HOME=str(HOME/"config"),
             TMPDIR=str(HOME/"_tmp"), HF_HOME=str(HOME/"cache"/"hf"))
    e["PATH"] = f"/opt/bin:{HOME/'bin'}:" + e.get("PATH", "")
    e["LD_LIBRARY_PATH"] = "/usr/local/nvidia/lib64:" + e.get("LD_LIBRARY_PATH", "")
    nofeed = HOME/"_nofeed"; nofeed.mkdir(parents=True, exist_ok=True)      # empty local folder: the "update feed" resolves to nothing, so no engine/terminal upgrade is possible
    e["STRATA_UPDATE_FEED"] = str(nofeed); e["STRATA_UPDATE_CHECK"] = "0"
    return e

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

def sha256_file(path, label):
    """Streaming SHA-256 with progress; drops the file's page cache as it goes so memory.current does not balloon."""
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
                log(f"  hashing {label}: {done/total*100:5.1f}%  ({done/1e9:.1f}/{total/1e9:.1f} GB, {done/(time.time()-t0)/1e6:,.0f} MB/s)")
        try: os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        except Exception: pass
    finally:
        os.close(fd)
    return h.hexdigest()

def load_db():
    try: return json.loads(VERIFIED_DB.read_text())
    except Exception: return {}

def file_state(key):
    """returns ('valid'|'partial'|'wrong_size'|'missing', detail)"""
    f = FILES[key]; p = MD / f["name"]; part = MD / (f["name"] + ".part")
    if p.exists():
        sz = p.stat().st_size
        return ("valid" if sz == f["size"] else "wrong_size", f"{sz:,} bytes")
    if part.exists():
        return ("partial", f"{part.stat().st_size:,} bytes allocated (resumable)")
    return ("missing", "")

def bytes_on_disk(key):
    """actual bytes written (sparse .part files report their full length, so use st_blocks)"""
    f = FILES[key]; p = MD / f["name"]; part = MD / (f["name"] + ".part")
    for q in (p, part):
        if q.exists(): return q.stat().st_blocks * 512 if q == part else q.stat().st_size
    return 0

def run_logged(cmd, env, what):
    """run a command, stream its output into the log (no secrets are passed), return its exit code"""
    log(f"$ {' '.join(cmd)}")
    p = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace", bufsize=1)
    for line in p.stdout:
        line = line.rstrip()
        if line: log(f"  [{what}] {line[:300]}")
    return p.wait()

def discover_models():
    """bytes really on disk for every model-like file in the model dir, whatever its name (sparse .part files count by st_blocks)"""
    out = {}
    try:
        for q in sorted(MD.iterdir()):
            if q.name.endswith((".strata", ".strata.part", ".safetensors", ".safetensors.part")):
                st = q.stat(); out[q.name] = st.st_blocks * 512 if q.name.endswith(".part") else st.st_size
    except FileNotFoundError: pass
    return out

STALL_WARN_S = 120    # progress lines are suppressed while nothing changes; one clear warning per this many seconds instead

def progress_thread(stop):
    """Reports REAL bytes on disk. Never prints a misleading 0% for pinned names that do not exist while other model files are present
    (upstream renamed its files once: SQ-20 -> SQv2-20, Vision -> Vision-v2), and says so when nothing changes (stalled / finished / waiting)."""
    t0 = time.time(); seen0 = discover_models(); last_total = sum(seen0.values()); last_change = t0; last_warn = 0.0; named_warned = False
    pinned = {f["name"] for f in FILES.values()} | {f["name"] + ".part" for f in FILES.values()}
    while not stop.wait(PROGRESS_EVERY_S):
        now = time.time(); cur = discover_models(); total = sum(cur.values())
        unpinned = sorted(n for n in cur if n not in pinned)
        missing = [k for k, f in FILES.items() if f["name"] not in cur and f["name"] + ".part" not in cur]
        if unpinned and missing and not named_warned:
            named_warned = True
            log(f"  WARNING | pinned file name(s) for {missing} are NOT on disk, but other model files are: "
                + ", ".join(f"{n} ({cur[n]/1e9:.2f} GB)" for n in unpinned)
                + ". The upstream file names/pins in this script look outdated; showing real bytes, not 0%.")
        if total != last_total:
            rate = (total - last_total) / max(1e-6, now - last_change) / 1e6
            need = sum(f["size"] for f in FILES.values()); left = max(0, need - total)
            eta = f", ETA ~{left/1e6/rate/60:.0f} min" if rate > 1 and left else ""
            log("  progress | " + " | ".join(f"{n}: {b/1e9:.2f} GB" for n, b in cur.items()) + f" | {rate:,.0f} MB/s (last interval){eta}"
                + f" | /kaggle/temp free {shutil.disk_usage('/kaggle/temp').free/1e9:.1f} GB")
            last_total, last_change, last_warn = total, now, now
        elif now - last_change >= STALL_WARN_S and now - last_warn >= STALL_WARN_S:
            last_warn = now
            log(f"  NO PROGRESS for {now-last_change:.0f} s | files on disk unchanged ({total/1e9:.2f} GB in {len(cur)} model file(s)); "
                "the installer may have finished, be waiting on the network, or be stuck. Check: ps -ef | grep strata ; tail the strata lines above.")

def main():
    log(f"=== Cell 1: restore STRATA runtime + model  (log: {LOGFILE}) ===")
    log(f"host={os.uname().nodename} python={sys.version.split()[0]} CHECK_ONLY={CHECK_ONLY}")
    if not pathlib.Path("/kaggle").exists(): fail("/kaggle does not exist - is this a Kaggle session?")
    pathlib.Path("/kaggle/temp").mkdir(parents=True, exist_ok=True)      # absent on a fresh container; designated ephemeral storage
    for d in ("bin", "data", "cache", "config", "state", "_tmp", "_dl", "profiles"):
        if not CHECK_ONLY: (HOME/d).mkdir(parents=True, exist_ok=True)
    if not CHECK_ONLY:
        MD.mkdir(parents=True, exist_ok=True)
        envsh = HOME/"env.sh"
        if not envsh.exists(): envsh.write_text(ENV_SH); log(f"wrote {envsh}")
    # a server being up is fine for this cell, but a running installer is not: do not start a second one
    try:
        inst = [p for p in os.listdir("/proc") if p.isdigit() and b"setup.py" in open(f"/proc/{p}/cmdline", "rb").read()]
    except Exception: inst = []
    if inst: fail(f"a STRATA installer/downloader is already running (pid {','.join(inst)}); I will not start a second one or touch it")

    # ---- 1. disk space ------------------------------------------------------------------------------------------
    states = {k: file_state(k) for k in FILES}
    for k, (s, d) in states.items(): log(f"{k:7s} {FILES[k]['name']}: {s} {d}")
    strata_bin = HOME/"bin"/"strata"
    have_runtime = strata_bin.exists() and any((HOME/"data"/"strata"/"components").glob("shapes/inkling2/engine/*/strata-inkling"))
    need = sum(FILES[k]["size"] - (bytes_on_disk(k) if s != "valid" else FILES[k]["size"]) for k, (s, _) in states.items())
    need += 0 if have_runtime else int(RUNTIME_NEED_GB * 1e9)
    free = shutil.disk_usage("/kaggle/temp").free
    log(f"disk: /kaggle/temp free {gb(free)}; still to download+install about {gb(need)}; margin {SAFETY_MARGIN_GB} GB")
    if need > 0 and free - need < SAFETY_MARGIN_GB * 1e9:
        fail(f"not enough free space ({gb(free)} free, need {gb(need)} + {SAFETY_MARGIN_GB} GB margin)")
    bad = [k for k, (s, _) in states.items() if s == "wrong_size"]
    if bad: fail(f"{bad} exist with the wrong size. I will NOT delete or overwrite them. Inspect them, then move them aside manually.")
    if CHECK_ONLY:
        log("CHECK_ONLY: stopping before any install/download"); log("RESULT: CHECK_ONLY done"); return

    # ---- 2. runtime ---------------------------------------------------------------------------------------------
    env = env_for_strata()
    # NO official-installer / releases/latest fallback: the runtime must come from the verified pack (step 1) at the baseline version.
    if not strata_bin.exists():
        fail("STRATA runtime missing. Run step 1 (one_click_server_restore.py: restores the verified 0.1.69 pack). This cell never runs the official installer or fetches releases/latest.")
    try: tv = (HOME/"data"/"terminal"/"current"/"VERSION").read_text().strip()
    except Exception: tv = "?"
    engs = sorted(p.parent.name for p in (HOME/"data"/"strata"/"components").glob("shapes/inkling2/engine/*/strata-inkling"))
    log(f"runtime check: terminal={tv} (expected {EXPECT_TERMINAL}); inkling engine(s)={engs} (expected prefix {EXPECT_ENGINE_PREFIX})")
    if tv != EXPECT_TERMINAL or not engs or not all(x.startswith(EXPECT_ENGINE_PREFIX) for x in engs):
        fail(f"runtime is not the baseline ({EXPECT_TERMINAL} / engine {EXPECT_ENGINE_PREFIX}*). Not installing or upgrading anything. Move the other strata-home aside and restore the pack with step 1.")
    log(f"STRATA Terminal {tv} present: {strata_bin}")

    # ---- 3. download (official, resumable) - skipped when both files are already complete -------------------------
    states = {k: file_state(k) for k in FILES}
    profile = HOME/"data"/"strata"/"install"/"strata-inkling-2-mini-sq-20.json"
    need_install = (not have_runtime) or (not profile.exists()) or any(s != "valid" for s, _ in states.values())
    if need_install:
        log("running `strata install` (--no-start: resumes .part files, skips complete files, does NOT start a server) ...")
        stop = threading.Event(); th = threading.Thread(target=progress_thread, args=(stop,), daemon=True); th.start()
        cmd = [str(strata_bin), "install", "--", "--family", FAMILY, "--model", MODEL, "--data-dir", str(MODELS),
               "--gpu-roles", "1=main,0=helper", "--vision", "yes", "--context", "32768", "--parallel", "1", "--yes", "--no-start"]    # setup.py: --vision yes|no|none|gpu|cpu, --context int; --no-start = install only, never launch a server
        try:
            rc = run_logged(cmd, env, "strata")
        finally:
            stop.set()                                   # always end the progress thread, even if the cell is interrupted
        if rc != 0: fail(f"`strata install` exited {rc}. Network or space problem? Re-run this cell: the download resumes from the .part files")
    else:
        log("both model files already complete and the runtime is present: nothing to download")

    # ---- 4. verify ----------------------------------------------------------------------------------------------
    db, ok_all = load_db(), True
    for k, f in FILES.items():
        p = MD / f["name"]
        if not p.exists():
            alt = sorted(n for n in discover_models() if n not in {x["name"] for x in FILES.values()} and not n.endswith(".part"))
            log(f"VERIFY {k}: MISSING (pinned name {f['name']})" + (f" - but these other model files exist: {alt}. Upstream likely renamed the files; the pins in this script (name/size/sha256) are outdated and need your approval to change." if alt else ""))
            ok_all = False; continue
        st = p.stat()
        if st.st_size != f["size"]: log(f"VERIFY {k}: SIZE MISMATCH {st.st_size:,} != {f['size']:,}"); ok_all = False; continue
        rec = db.get(f["name"], {})
        if rec.get("sha256") == f["sha256"] and rec.get("size") == st.st_size and rec.get("mtime_ns") == st.st_mtime_ns:
            log(f"VERIFY {k}: size OK, SHA-256 OK (recorded earlier for this exact file)"); continue
        if not VERIFY_HASH: log(f"VERIFY {k}: size OK, SHA-256 SKIPPED (VERIFY_HASH=False)"); continue
        log(f"VERIFY {k}: size OK ({st.st_size:,} bytes); computing SHA-256 ...")
        got = sha256_file(p, k)
        if got != f["sha256"]:
            log(f"VERIFY {k}: SHA-256 MISMATCH  got {got}  expected {f['sha256']}  -> file kept, NOT deleted"); ok_all = False; continue
        log(f"VERIFY {k}: SHA-256 OK {got[:16]}...{got[-6:]}")
        db[f["name"]] = dict(sha256=got, size=st.st_size, mtime_ns=st.st_mtime_ns, verified_utc=TS)
        VERIFIED_DB.write_text(json.dumps(db, indent=1))
    if RECLAIM_PAGE_CACHE:
        for f in FILES.values():
            try:
                fd = os.open(MD / f["name"], os.O_RDONLY); os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED); os.close(fd)
            except Exception: pass
        log("dropped page cache of the model files only (reclaimable memory; no data changed)")
    # ---- 5. summary ---------------------------------------------------------------------------------------------
    log("--- summary ---")
    for k, f in FILES.items():
        p = MD / f["name"]
        log(f"{k:7s} {'present' if p.exists() else 'MISSING'}  {p.stat().st_size if p.exists() else 0:>15,} bytes  (expected {f['size']:,})  {p}")
    log(f"/kaggle/temp free: {gb(shutil.disk_usage('/kaggle/temp').free)}")
    if not ok_all: fail("verification did not pass (see lines above)")
    if not pathlib.Path("/kaggle/working/strata_compiled/strata_runtime.tar.gz").exists():
        log("TIP: the compiled runtime pack is not saved yet. Run one_click_server_restore.py once now to save it into /kaggle/working/strata_compiled (the next session then restores in seconds).")
    log("RESULT: SUCCESS - both model files present and verified. Next: run cell 2 (cell2_start_server.py) to start the server (nothing was started here).")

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
    print("A download/verify worker is ALREADY running; not starting another."); show(old)
    print("follow it with:  !tail -f /kaggle/working/logs/download_models_latest.log")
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
    print(f"Step 2 started in the background (launcher pid {p.pid}). This cell is free; you can run other cells.")
    print(f"  follow:  !tail -f {LATEST}      status: re-run this cell, or  !cat {STATUS}")
    t0 = time.time()
    while WAIT_FOR_RESULT_S and time.time() - t0 < WAIT_FOR_RESULT_S and read_status().get("state") in ("starting", "running"): time.sleep(2)
    if WAIT_FOR_RESULT_S:
        show(read_status()); print(OUT.read_text(errors="replace")[-2500:] if OUT.exists() else "")
