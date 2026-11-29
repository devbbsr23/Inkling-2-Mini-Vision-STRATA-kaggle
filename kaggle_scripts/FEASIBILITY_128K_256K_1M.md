# Read-only feasibility: 128K / 256K / 1M context on 2x Tesla T4 (STRATA 0.1.69, Inkling-2-Mini SQ-20)

Date 2026-11-26. Made WITHOUT restarting or reconfiguring anything. Nothing here is measured at 128K+; "est." = derived from the
STRATA source constants (`terminal/strata_control/inkling_fit.py`) plus our measured 32K run. The engine's own load decides the real answer.

## Measured now (running server, 32K, parallel 1, vision on)
- Model files: all 3,072 experts in VRAM, none on host. GPU1 = layers 0-9 (1280 experts), GPU0 = layers 10-23 (1792 experts). P2P between GPUs works.
- VRAM used: GPU0 11,513 MiB, GPU1 10,081 MiB (total 21,594 MiB of 2 x 15,360). Free: 3,399 + 4,831 MiB = 8,230 MiB.
- Engine ledger: "runner+KV took 982 MiB (max_batch=512), DSpark took 0 MiB" (drafter is off: `--draft off`).
- Host: 31 GiB RAM (cgroup limit 30 GiB), about 27 GiB available, nothing of the model is held in host RAM.
- Note: 982 MiB for runner+KV at 32K is LESS than the fp16 formula (1.25 GB), so the real KV format/placement at 32K is uncertain. I give fp16 (conservative) and fp8.

## KV-cache size (est.; formula: global KV 32,768 B/token fp16 or 16,384 B fp8, plus fixed SWA/short-conv state 0.17 / 0.09 GB, parallel 1)
| Context | tokens | KV fp16 | KV fp8 | KV k8v4 |
|---|---|---|---|---|
| 32K  | 32,768    | 1.25 GB (1.16 GiB) | 0.63 GB (0.58 GiB) | 0.5 GiB |
| 128K | 131,072   | 4.47 GB (4.16 GiB) | 2.23 GB (2.08 GiB) | 1.6 GiB |
| 256K | 262,144   | 8.76 GB (8.16 GiB) | 4.38 GB (4.08 GiB) | 3.1 GiB |
| 1M   | 1,048,576 | 34.5 GB (32.2 GiB) | 17.3 GB (16.1 GiB) | 12.3 GiB |

## Fit on 2x T4 (30 GiB free total at start; weights footprint 20.1 GiB measured; reserve 1 GiB per GPU) - est.
| Context | KV | VRAM needed | Free VRAM | Verdict | Host RAM extra |
|---|---|---|---|---|---|
| 32K  | fp16 | 23.2 GiB | 29.1 | fits (running now) | none |
| 128K | fp16 | 26.2 GiB | 29.1 | **fits, about 2.9 GiB spare in total** (the per-GPU split is uneven, so tighter on one card) | none expected |
| 128K | fp8  | 24.2 GiB | 29.1 | fits, 5 GiB spare | none |
| 256K | fp16 | 30.2 GiB | 29.1 | **does not fit by about 1.1 GiB**: KV or experts would spill to host RAM | about 1-3 GiB pinned (KV) |
| 256K | fp8  | 26.2 GiB | 29.1 | fits (est.), quality cost of fp8 KV unmeasured here | none |
| 256K | k8v4 | 25.2 GiB | 29.1 | fits (est.) | none |
| 1M   | fp16 | 54.2 GiB | 29.1 | impossible in VRAM | about 25 GiB: exceeds the 30 GiB cgroup once the OS is counted |
| 1M   | fp8  | 38.2 GiB | 29.1 | not in VRAM; needs about 9 GiB host spill | about 9-17 GiB, unverified, and slow |

Host RAM: with experts all on GPU the process needs about 4 GB. A KV spill adds pinned RAM equal to the spilled KV. Loading reads the 20 GB file once
(reclaimable page cache; cell 1/2 drop it for the model files only). 30 GiB cgroup limit stays the ceiling.

## Engine support
- `strata-inkling --serve` accepts `--max-context N` (and `--kv auto|fp16|fp8|k8v8|k8v4`, `--kv-offload auto|on|off`, `--parallel 1..64`).
  `inkling_fit.py`: CONTEXTS 8K..256K, MAX_CONTEXT 1,048,576. HF config: `model_max_length` 1,048,576.
- `strata launch --plan` (read-only, run for 128K, 256K, 1M): all three are accepted. 128K and 256K: no warnings, **no extra engine arguments**
  (kv default, no rope scaling, same DSpark/dual-GPU layout). 1M: warning "more than the model was trained on (256K). Setup adds rope scaling (experimental); answers may get less reliable."
- Engine has automatic "Host KV Offload": it spills KV to mapped pinned host RAM when VRAM is short (log lines `Auto Host KV Offload ...`). That keeps a too-big context from crashing but slows decode.
- Additional configuration for 128K: none. For 256K: none required by the plan, but VRAM is too tight at fp16; either use `--kv fp8`/`k8v4` (halves/reduces KV) or accept host spill.

## Vision
The Vision file (636 MB) is a separate CPU image reader (GPU reader only from 24 GB cards), independent of `--max-context`, so it stays compatible.
Image tokens count against the context. CPU image time is unchanged (about 80 s for 0.26 MP on this 4-vCPU box). No re-test done.

## Offloading
- 128K: no CPU/RAM expert offload needed (est.).
- 256K: fp16 needs a host spill of roughly 1+ GiB; fp8/k8v4 do not. Experts stay on GPU in all estimates, but the engine may move some experts to host if the KV leaves too little room (unverified).
- 1M: not feasible without large host spill; no verified 1M arguments exist.

## Performance (est., NOT measured)
- Decode now: about 30.5 tok/s at short context. Attention reads the whole filled KV per token: at 128K filled about 4.3 GB per token, 256K about 8.6 GB. At roughly 200-250 GB/s effective on a T4 that adds about 20 ms (128K) / 40 ms (256K) per token on top of about 32 ms, so expect about 20 tok/s with a full 128K context and about 14 tok/s at a full 256K (fp16, in VRAM). fp8 KV is about half the added time. Little slowdown while the context is mostly empty.
- Any KV in host RAM travels over PCIe (about 10 GB/s): a full spilled 256K would drop to a few tok/s.
- Prefill is not measured; long prompts on a T4 will take minutes (attention grows quadratically). Time-to-first-token will grow with prompt length, not with the max-context setting.
- Server restart for a context change: stop the model (about 70 s to reload), 20 GB read from disk.

## Recommendation
128K with default (fp16) KV is feasible by estimate with about 3 GiB of total spare VRAM; fp8 KV gives more. Try 128K first (needs your approval to restart).
256K: only after 128K succeeds; prefer `KV_FORMAT="fp8"`. 1M: not feasible on this hardware; the startup script refuses it.

## Proposed 128K startup (NOT executed)
Via the new cell 2 (`CONTEXT = "128K"`, parallel 1, kv auto). It runs exactly:
```
/kaggle/temp/strata-home/bin/strata serve --profile /kaggle/temp/strata-home/profiles/inkling-2-mini-sq-20-128k.json \
    --host 127.0.0.1 --port 8080 --parallel 1 --offline          # env: STRATA_API_KEY from the mode-600 key file
```
Profile = copy of the tested profile with only `--max-context 131072`. Engine line expected in the log:
`strata-inkling --serve --native .../Inkling-2-Mini-SQ-20.strata --max-context 131072 --vision .../Inkling-2-Mini-Vision.strata --gpus 1,0 --layer-split auto --draft off`
Official equivalent (from `strata launch --plan`): `strata launch --model sq-20 --family inkling-2-mini --data-dir /kaggle/temp/strata-models --context 128k --vision on --parallel 1 --tune skip --access local --port 8080 --gpu-roles 0=helper,1=main`.
Expected after load: about 5 GiB more VRAM in use (total about 26 GiB), 4-5 min total with checks, host RAM about the same as now.
256K option: `CONTEXT = "256K"; KV_FORMAT = "fp8"`. 1M: refused unless `VERIFIED_1M = True`.
