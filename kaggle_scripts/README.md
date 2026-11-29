# QUICK START after a NEW Kaggle session (4 steps + stop)
| Step | Where | File | What |
|---|---|---|---|
| 1 | Kaggle cell | `one_click_server_restore.py` | restores the compiled runtime from `/kaggle/working/strata_compiled/` (seconds). Falls back to the official GitHub install |
| 2 | Kaggle cell | `cell1_restore_model.py` | downloads SQ-20 + Vision (resumable), checks disk space, verifies size + SHA-256 |
| 3 | Kaggle cell | `cell2_start_server.py` | starts the server (set `CONTEXT` at the top; default 128K); never restarts a running one |
| 4 | Windows PC | `python link_with_pc.py` | checks Kaggle + server, opens `127.0.0.1:18080 -> Kaggle:8080`, verifies the model; `--detach` / `--stop`, `--check-only` |
| stop | Kaggle cell | `cell3_stop_server.py` | stops only the STRATA server + engine (SIGTERM; `DRY_RUN=True` lists first) |
Steps 1 and 3 run as a BACKGROUND subprocess: the cell returns in about 1 s. Follow with `!tail -f /kaggle/working/logs/restore_runtime_latest.log` (step 1) or `.../start_server_latest.log` (step 3); status JSON: `restore_runtime_status.json`, `start_server_status.json` (running / success / already_running / dry_run / failed). Options are set at the top of each cell as before; `WAIT_FOR_RESULT_S` waits in the cell if you prefer.
Step 2 (`cell1_restore_model.py`) passes `--no-start` to `strata install`, so it only downloads and verifies (it never starts a server). It still runs in the foreground.
Compiled-runtime pack: `/kaggle/working/strata_compiled/` (1.16 GB, no models, no API key) with a PC copy in `D:\Ai_projects\kaggle3
estore_package\`.
If `/kaggle/working/strata_compiled` is missing in a new session, upload the two files from `restore_package` there, then run step 1.
If the pack was not created yet (fresh install path): after step 2 run step 1 once more to save it.
Step 4 needs your existing `kaggle3` ssh alias to point at the new session's tunnel; the script never edits your SSH config.

---
# STRATA + Inkling-2-Mini SQ-20 on Kaggle (2x Tesla T4): manual restore and start

Files in this folder (`D:\Ai_projects\kaggle3\kaggle_scripts\`):
- `cell1_restore_model.py`: install the STRATA runtime, download and verify SQ-20 + Vision (resumable).
- `cell2_start_server.py`: start the server (choose the context size at the top).
- `FEASIBILITY_128K_256K_1M.md`: the read-only context assessment.
Neither cell was run end to end on a fresh session yet (see "Validation status" at the end).

## 1. Start a fresh Kaggle session
1. Start the notebook with the 2x T4 accelerator and Internet on. `/kaggle/temp` and `/kaggle/working/models` content from older sessions may not exist or may reappear; ignore `/kaggle/working/models` (never use it).
2. Keep your SSH/Cloudflare tunnel cell running as before. These cells do not touch it.
3. Each cell can be pasted into a notebook cell, or run from SSH: `python3 cell1_restore_model.py`.
Everything under `/kaggle/temp` is lost when the container is replaced; `/kaggle/working/logs` is kept.

## 2. Cell 1: restore / download (about 3 min download + 1-3 min checks)
Paste `cell1_restore_model.py`, run it. It:
- installs the official STRATA Terminal from github.com/Niko1221/Strata (skipped when present);
- checks free space on `/kaggle/temp` before downloading (needs 3 GB margin);
- runs `strata install` (STRATA's resumable downloader: `.part`, `.part.chunks`, `.part.src` are kept, so an interrupted download resumes where it stopped);
- never overwrites a complete file, never deletes anything, never starts a server;
- prints progress every 15 s, then verifies size + SHA-256 of both files.
Re-run it any time: complete files are detected and skipped. `CHECK_ONLY = True` inspects without installing.
Pinned values: SQ-20 19,346,685,952 B `0bbfd52344f0dd4779a7807b5f73554a812f24c035e6877b63cd0d499f7e1b97`; Vision 636,526,592 B `6589eff47f9c20bc3a032faa3d449f10bf4f04a84cc6b2ee8a44d51d2b6fc677`.
Success ends with `RESULT: SUCCESS`; otherwise `RESULT: FAILED` and the reason. Files that fail verification are kept, not deleted.

## 3. Verify the model files by hand (optional)
```
cd /kaggle/temp/strata-models/models/inkling-2-mini
ls -l *.strata ; sha256sum Inkling-2-Mini-SQ-20.strata Inkling-2-Mini-Vision.strata
```
Cell 1 stores a size+mtime+hash record in `/kaggle/temp/strata-models/.verified.json` so cell 2 does not re-hash 20 GB on every run.

## 4. Cell 2: start the server
Edit the CONFIG block at the top, then run:
- `CONTEXT`: `"32K"`, `"128K"` (default), `"256K"`, `"1M"`.
- `KV_FORMAT`: `"auto"` (default) or `"fp8"` / `"k8v4"` (less KV memory, slight quality cost).
- `ALLOW_HOST_KV_SPILL`: False. If the estimate says the context does not fit in VRAM, the cell STOPS instead of spilling to RAM. Set True only if you accept a much slower decode.
- `VERIFIED_1M`: False. 1M is refused (no verified arguments; the model was trained at 256K; KV 17-34 GB).
- `DRY_RUN = True`: do all checks and print the exact command, start nothing.
The cell: refuses if a server is already running (exits at once, touches nothing); checks both model files and both GPUs (needs both near-empty); runs the fit estimate; copies the tested profile with only `--max-context` changed; starts `strata serve --host 127.0.0.1 --port 8080 --parallel 1 --offline` detached with the API key in the environment variable `STRATA_API_KEY`; waits for the model to load; then confirms the engine log shows the requested `--max-context` and that the listener is 127.0.0.1 only.
GPU roles are as tested: GPU 1 = Main, GPU 0 = Helper. The model stays loaded in VRAM between requests (one engine process, `--parallel 1`).
Key: `/kaggle/temp/strata-home/state/api_key` (mode 600). Reused if present, created if not. It is never printed or logged.
It never chooses a different context, CPU-only mode or another model if something does not fit. It stops and tells you why.
Success ends with `RESULT: SUCCESS - STRATA is up`. That only means the server loaded. Send a real request (section 6) before trusting it.

## 5. Choosing a context (summary of the feasibility file)
- 32K: tested, works (about 30.5 tok/s decode).
- 128K: fits by estimate (about 3 GiB spare total). Try this first. Needs a restart (approval).
- 256K: fp16 KV does not fit by estimate (about 1 GiB short); use `KV_FORMAT = "fp8"` or accept spill. Only after 128K passes.
- 1M: not feasible on 2x T4.
All of 128K and above are estimates until run once. Decode slows as the context fills.

## 6. Connect from Windows (existing SSH port-forward setup)
```
ssh -v -N -o ExitOnForwardFailure=yes -L 127.0.0.1:18080:127.0.0.1:8080 kaggle3
```
Endpoint: `http://127.0.0.1:18080/v1` (model id `inkling-2-mini-sq-20`). The key is read from the server by the benchmark script; do not paste it anywhere:
```
cd D:\Ai_projects\kaggle3\benchmark
.\.venv\Scripts\python.exe strata_studio.py caps      # shows model max / configured context / usable output
.\.venv\Scripts\python.exe strata_studio.py bench      # short speed test
```
The benchmark tool checks the live context before sending any request. Its logs go to `benchmark\results\` (and `benchmark\logs\` for new records).
Do not expose 8080 publicly and do not create a Cloudflare tunnel for inference.

## 7. Inspect logs after an interrupted session
Kaggle: `/kaggle/working/logs/` (kept): `restore_*.log` (cell 1), `startup_*.log`, `server_*.log`, `engine_*.log`, `resources_*.log` (cell 2), plus the earlier `monitor_*`, `events.log`, `download.log`, `checksums.log`.
Newest first: `ls -t /kaggle/working/logs | head`. Last errors: `grep -iE "error|fail|cuda|oom" /kaggle/working/logs/engine_*.log | tail`.
Memory kills: `cat /sys/fs/cgroup/memory.events` (oom_kill must be 0).
Windows copies: `D:\Ai_projects\kaggle3\logs\` (streamed by `stream.sh`, resumes by byte offset).
If the container was replaced, `/kaggle/temp` is gone: run cell 1 again (the download restarts from zero, because the `.part` files were lost with the container).

## 8. Restart manually in the same session without re-downloading
Models stay in `/kaggle/temp/strata-models` for the whole session. Re-run only cell 2.
If a server is running and you want a different context, a person must stop it first. Cell 2 never does:
```
ps -eo pid,etime,args | grep -E "[s]erve/server.py|[s]trata-inkling --serve" | cut -c1-120
kill -TERM <pid of serve/server.py>        # then check: nvidia-smi shows both GPUs near 0 MiB
```
(The stop step is not tested here, so check that the GPUs are free before running cell 2; it refuses to start while GPU memory is occupied.)
The model stops being resident and takes about 70-120 s to load again. Change `CONTEXT`, run cell 2.

## Validation status (2026-11-26)
Done: both scripts compile; cell 2 against the running 32K server exited with "already running" and changed nothing; cell 2 with `CONTEXT="1M"` refused; cell 1 in `CHECK_ONLY` saw both files valid; the fit estimate was computed for all contexts.
NOT done (as instructed): no download, no server start/restart, no inference. So the full cell 1 `strata install` path and the cell 2 start path (including the profile copy and `--max-context` check) are untested. Run cell 2 once with `DRY_RUN = True` on a fresh session before relying on it.


## Web tools (model-driven tool calling) - added 2026-11-27
Order for a NEW Kaggle session (steps 1-3 unchanged):
1. `one_click_server_restore.py` (STRATA runtime) -> 2. `cell1_restore_model.py` (models)
2b. **`web_tool_restore.py`** (NEW; run before the start-server cell): restores Playwright + headless Chromium + the gateway source from `/kaggle/working/web_tool` (persisted; apt libraries are re-installed when missing; ~1 s if nothing is missing)
3. `cell2_start_server.py` (STRATA) -> 3b. **`cell4_web_tool.py`** (NEW; `ACTION = "start" | "stop" | "restart" | "status"`) -> 4. `link_with_pc.py` (now also forwards 127.0.0.1:18090 -> gateway 8090 when the gateway is up; `--no-gateway` to skip)
Use `http://127.0.0.1:18090/v1` (or open `http://127.0.0.1:18090/`, the same chat panel) for tool use; `http://127.0.0.1:18080` stays the direct STRATA link (no tools). Same API key for both.
Tools: fetch_webpage, browser_navigate, browser_extract, browser_screenshot (modular registry: add a module in `web_gateway/tools/`, then `python build_web_tool_restore.py`). The MODEL decides when to call them; the gateway only validates/executes. Gateway config: `/kaggle/working/web_tool/config.json`. Tests: `web_gateway/tests/test_local.py` (Windows, 50 checks) and `benchmark/gateway_e2e_test.py` (real model).
