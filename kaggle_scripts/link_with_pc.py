#!/usr/bin/env python3
"""link_with_pc.py - STEP 4 (run on your WINDOWS PC): link a local port to the STRATA server running in Kaggle.

    python link_with_pc.py                 # check Kaggle + server, open the tunnel, keep it alive (Ctrl+C closes only the tunnel)
    python link_with_pc.py --check-only    # only check; opens nothing
    python link_with_pc.py --detach        # same, but in the background (pid saved); close later with:  python link_with_pc.py --stop

What it does (standard library only, no packages):
  1. reaches Kaggle with your EXISTING ssh alias (default `kaggle3`). It never edits ~/.ssh/config and never turns host-key checking off.
  2. checks on Kaggle that the STRATA server process is running, that 8080 listens on 127.0.0.1 only, and asks /health (the API key is used
     ON the Kaggle side for that call and is never printed or stored on this PC).
  3. opens   ssh -N -L 127.0.0.1:<local-port>:127.0.0.1:8080 <alias>   (local side bound to 127.0.0.1 only; nothing is exposed to your LAN).
  4. verifies the model through the tunnel (key read over ssh into memory only), then reconnects automatically if the link drops.
Endpoint on this PC:  http://127.0.0.1:<local-port>/v1     model id: inkling-2-mini-sq-20
If the alias cannot connect after a NEW Kaggle session, the Cloudflare tunnel hostname of the alias is stale: update it the way you
normally do (this script will not touch your SSH configuration) and run it again.
Logs: D:\\Ai_projects\\kaggle3\\benchmark\\logs\\link_<timestamp>.log  (no secrets).
"""
import argparse, datetime as dt, json, os, socket, subprocess, sys, time, urllib.request, urllib.error

ALIAS_DEFAULT = "kaggle3"
KEY_PATH = "/kaggle/temp/strata-home/state/api_key"
HERE = os.path.dirname(os.path.abspath(__file__))
LOGDIR = os.path.normpath(os.path.join(HERE, "..", "benchmark", "logs"))
PIDFILE = os.path.join(LOGDIR, "link_with_pc.pid")
STAMP = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
LOGPATH = os.path.join(LOGDIR, f"link_{STAMP}.log")
_secrets = []

def log(msg=""):
    line = f"{dt.datetime.now().strftime('%H:%M:%S')} {msg}"
    for s in _secrets: line = line.replace(s, "<redacted>")
    print(line, flush=True)
    try:
        os.makedirs(LOGDIR, exist_ok=True)
        with open(LOGPATH, "a", encoding="utf-8") as f: f.write(line + "\n")
    except Exception: pass

SSH_BASE = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=25", "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=4"]

def ssh(alias, remote_cmd, timeout=60):
    try:
        r = subprocess.run(SSH_BASE + [alias, remote_cmd], capture_output=True, text=True, timeout=timeout, errors="replace")
        return r.returncode, r.stdout, r.stderr
    except subprocess.TimeoutExpired: return 124, "", "timeout"
    except FileNotFoundError: return 127, "", "ssh.exe not found on this PC (install the Windows OpenSSH client)"

def reachable(alias, tries=3):
    err = ""
    for i in range(tries):
        rc, out, err = ssh(alias, "echo OK; hostname; uptime -p", 45)
        if rc == 0 and out.startswith("OK"):
            return True, out.strip().splitlines()[1:], ""
        time.sleep(3)   # the first connection after a new session sometimes needs a retry
    return False, [], err.strip()[:400]

REMOTE_CHECK = r"""
python3 - <<'PY'
import os, re, json, socket, urllib.request
pids = []
for p in filter(str.isdigit, os.listdir('/proc')):
    try: c = open(f'/proc/{p}/cmdline','rb').read().replace(b'\0',b' ').decode(errors='replace')
    except Exception: continue
    if re.match(r'\S*/strata-inkling\s+--serve', c):
        m = re.search(r'--max-context (\d+)', c); pids.append((p, m.group(1) if m else '?'))
print('ENGINE', json.dumps(pids))
scope = set()
for fn in ('/proc/net/tcp', '/proc/net/tcp6'):
    try:
        for ln in open(fn).read().splitlines()[1:]:
            f = ln.split()
            if f[3] == '0A' and int(f[1].split(':')[1], 16) == 8080: scope.add(f[1].split(':')[0])
    except Exception: pass
print('LISTEN', json.dumps(sorted(scope)))
try:
    k = open('__KEY__').read().strip()
    r = urllib.request.Request('http://127.0.0.1:8080/health', headers={'Authorization': 'Bearer ' + k})
    print('HEALTH', urllib.request.urlopen(r, timeout=10).read().decode()[:400])
except Exception as e:
    print('HEALTH error', type(e).__name__)
PY
""".replace("__KEY__", KEY_PATH)

def remote_status(alias):
    rc, out, err = ssh(alias, REMOTE_CHECK, 60)
    d = {}
    for ln in out.splitlines():
        k, _, v = ln.partition(" ")
        d[k] = v
    return d, err.strip()[:300]

def port_in_use(port):
    s = socket.socket(); s.settimeout(1.0)
    try: s.connect(("127.0.0.1", port)); return True
    except Exception: return False
    finally: s.close()

def http_json(url, key=None, timeout=15):
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {key}"} if key else {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r: return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e: return e.code, None
    except Exception as e: return None, str(type(e).__name__)

def read_key(alias):
    rc, out, _ = ssh(alias, f"cat {KEY_PATH}", 40)
    k = out.strip()
    if rc == 0 and len(k) >= 8: _secrets.append(k); return k
    return None

def verify_tunnel(alias, lport):
    key = read_key(alias)
    if not key: log("  (could not read the API key over ssh to verify the model; tunnel itself is up)"); return None
    code, js = http_json(f"http://127.0.0.1:{lport}/v1/models", key)
    if code == 200 and js and js.get("data"):
        m = js["data"][0]
        log(f"  through the tunnel: model={m.get('id')} status={(m.get('status') or {}).get('value')} context={m.get('context_length')} output_limit={(m.get('limit') or {}).get('output')}")
        return True
    log(f"  through the tunnel: /v1/models answered {code} {js if not isinstance(js, dict) else ''}")
    return False

def stop_detached():
    try: pid = int(open(PIDFILE).read().strip())
    except Exception: print("no detached link recorded (no pid file)"); return 1
    r = subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, text=True)
    print(r.stdout.strip() or r.stderr.strip())
    try: os.remove(PIDFILE)
    except Exception: pass
    return 0

def main():
    ap = argparse.ArgumentParser(description="Link a local port on this PC to the STRATA server on Kaggle")
    ap.add_argument("--alias", default=ALIAS_DEFAULT, help="existing ssh alias (default kaggle3)")
    ap.add_argument("--local-port", type=int, default=18080, help="port on THIS PC (default 18080)")
    ap.add_argument("--remote-port", type=int, default=8080)
    ap.add_argument("--check-only", action="store_true"); ap.add_argument("--no-retry", action="store_true")
    ap.add_argument("--detach", action="store_true", help="run in the background"); ap.add_argument("--stop", action="store_true", help="stop the detached link")
    ap.add_argument("--max-retries", type=int, default=20)
    ap.add_argument("--gateway-port", type=int, default=18090, help="port on THIS PC for the web-tool gateway (default 18090)")
    ap.add_argument("--gateway-remote-port", type=int, default=8090)
    ap.add_argument("--no-gateway", action="store_true", help="do not add the web-tool gateway forward")
    a = ap.parse_args()
    if a.stop: sys.exit(stop_detached())
    if a.detach:
        os.makedirs(LOGDIR, exist_ok=True)
        args = [sys.executable, os.path.abspath(__file__)] + [x for x in sys.argv[1:] if x != "--detach"]
        p = subprocess.Popen(args, creationflags=0x00000008 | 0x00000200, stdin=subprocess.DEVNULL,
                             stdout=open(os.path.join(LOGDIR, f"link_{STAMP}.out"), "w"), stderr=subprocess.STDOUT)
        open(PIDFILE, "w").write(str(p.pid)); print(f"started in the background (pid {p.pid}); log {LOGPATH}; stop with: python link_with_pc.py --stop"); return

    log(f"=== link_with_pc: alias={a.alias} local 127.0.0.1:{a.local_port} -> Kaggle 127.0.0.1:{a.remote_port} (log {LOGPATH}) ===")
    ok, info, err = reachable(a.alias)
    if not ok:
        log(f"FAILED: cannot reach Kaggle with ssh alias '{a.alias}'. {err}")
        log("  Most likely the Kaggle session is new/stale: update the alias target (Cloudflare hostname) as you normally do. If ssh says 'Host key verification failed', "
            "accept the new host key manually once (ssh " + a.alias + "); this script never disables host-key checking.")
        sys.exit(2)
    log(f"Kaggle reachable: {' | '.join(info)}")
    st, err = remote_status(a.alias)
    log(f"engine processes: {st.get('ENGINE', '?')}   listeners on :8080 (0100007F = 127.0.0.1 only): {st.get('LISTEN', '?')}")
    log(f"server /health: {st.get('HEALTH', 'n/a')}")
    engine_ok = st.get("ENGINE", "[]") not in ("[]", "")
    health_ok = '"loaded": true' in st.get("HEALTH", "")
    if not engine_ok or not health_ok:
        log("FAILED: the STRATA server is not running/loaded on Kaggle. Run step 3 (cell2_start_server.py) first and wait for 'RESULT: SUCCESS'.")
        sys.exit(3)
    if set(json.loads(st.get("LISTEN", "[]") or "[]")) - {"0100007F"}: log("WARNING: the server listens on a non-loopback address on Kaggle; I did not change it.")
    forwards = [(a.local_port, a.remote_port, "STRATA")]
    if not a.no_gateway:
        rc, out, _ = ssh(a.alias, "curl -s -m 5 http://127.0.0.1:%d/gateway/health" % a.gateway_remote_port, 40)
        try: gw = json.loads(out) if rc == 0 and out.strip().startswith("{") else None
        except ValueError: gw = None
        if gw:
            log(f"web-tool gateway on Kaggle: UP, tools {gw.get('tools')}, upstream {gw.get('upstream', {}).get('status')}")
            forwards.append((a.gateway_port, a.gateway_remote_port, "web-tool gateway"))
        else:
            log("web-tool gateway is NOT running on Kaggle (cell4_web_tool.py not started): linking STRATA only. Start the gateway, then run this script again to add it.")
    if a.check_only: log("CHECK_ONLY: Kaggle and server are healthy; nothing opened."); return

    todo = []
    for lport, rport, name in forwards:
        if port_in_use(lport):
            if name == "STRATA":
                code, js = http_json(f"http://127.0.0.1:{lport}/health")
                if code in (200, 401, 403) or (isinstance(js, dict) and js.get("service") == "strata"):
                    log(f"127.0.0.1:{lport} already answers like the STRATA server (HTTP {code}): that link is already open, keeping it. (Use --local-port N for a second link.)")
                    verify_tunnel(a.alias, lport); continue
            else:
                code, js = http_json(f"http://127.0.0.1:{lport}/gateway/health")
                if isinstance(js, dict) and js.get("service") == "strata-web-gateway":
                    log(f"127.0.0.1:{lport} already answers like the web-tool gateway: that link is already open, keeping it."); continue
            log(f"FAILED: local port {lport} is used by something else (HTTP {code}). Choose another port (--local-port / --gateway-port)."); sys.exit(4)
        todo.append((lport, rport, name))
    if not todo: log("all links are already open. Nothing to do."); return

    cmd = ["ssh", "-N", "-o", "BatchMode=yes", "-o", "ExitOnForwardFailure=yes", "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=4", "-o", "ConnectTimeout=25"]
    for lport, rport, name in todo: cmd += ["-L", f"127.0.0.1:{lport}:127.0.0.1:{rport}"]
    cmd.append(a.alias)
    def all_up(): return all(port_in_use(l) for l, _, _ in todo)
    attempts = 0
    while True:
        attempts += 1
        log(f"opening tunnel (attempt {attempts}): {' '.join(cmd)}")
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        t0 = time.time()
        while time.time() - t0 < 30 and not all_up() and proc.poll() is None: time.sleep(0.5)
        if proc.poll() is not None or not all_up():
            e = ""
            try: e = proc.stderr.read()[:300] if proc.poll() is not None else ""
            except Exception: pass
            log(f"tunnel did not come up. {e.strip()}")
            try: proc.terminate()
            except Exception: pass
        else:
            for lport, rport, name in todo:
                if name == "STRATA":
                    log(f"LINKED: http://127.0.0.1:{lport}/v1  (STRATA direct, bound to 127.0.0.1 only)"); verify_tunnel(a.alias, lport)
                else:
                    log(f"LINKED: http://127.0.0.1:{lport}/v1  (web-tool gateway, bound to 127.0.0.1 only; chat panel also at http://127.0.0.1:{lport}/)")
                    code, js = http_json(f"http://127.0.0.1:{lport}/gateway/health")
                    log(f"  through the tunnel: gateway health {code} tools={(js or {}).get('tools') if isinstance(js, dict) else js}")
            log("keep this window open (or use --detach). Ctrl+C closes the tunnel only; the Kaggle server and gateway keep running. Key: never printed.")
            try:
                while proc.poll() is None: time.sleep(2)
            except KeyboardInterrupt:
                log("Ctrl+C: closing the tunnel (the Kaggle server is NOT stopped)"); proc.terminate(); return
            log(f"tunnel process ended (exit {proc.returncode}); checking Kaggle ...")
        if a.no_retry or attempts >= a.max_retries: log("giving up."); sys.exit(5)
        time.sleep(min(60, 5 * attempts))
        ok, _, err = reachable(a.alias, 2)
        if not ok: log(f"Kaggle not reachable right now ({err[:120]}); will keep trying. If the session ended, run steps 1-4 again.")

if __name__ == "__main__":
    main()
