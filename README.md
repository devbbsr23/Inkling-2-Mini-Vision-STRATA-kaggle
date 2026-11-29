# strata-sqlite-chat

The **STRATA web UI served from Windows, with every conversation stored in a local SQLite database** (the single source of truth).
Kaggle only does inference and web tools. Nothing persistent lives on Kaggle.

```
Browser -> http://127.0.0.1:18100/strata/   (Chat Manager, Windows, login + CSRF)
        -> Windows SQLite (chat_manager_data/chat.db)      <- conversations, reasoning, tool traces, attachments
        -> SSH forward 127.0.0.1:18090 -> Kaggle web-tool gateway (8090) -> STRATA server (8080)
```

* **Primary UI:** `http://127.0.0.1:18100/strata/` - the verified STRATA 0.1.69 UI, byte-identical except one file (`chatstore.js`, the SQLite adapter).
  The Chat Manager's own page at `/` stays available but is not needed.
* **OpenAI-compatible API (from the PC):** `http://127.0.0.1:18080/v1` (STRATA directly) or `http://127.0.0.1:18090/v1` (with web tools).
  Port 8080 exists only inside Kaggle; 18080 is its SSH forward. See [docs/OPENAI_API.md](docs/OPENAI_API.md).
* **Python standard library only**, Python 3.11+. No packages to install.

## Quick start (Windows)
1. `.\scripts\install.ps1`  (venv + the full test suite on scratch data)
2. Once: `.\.venv\Scripts\python.exe -I chat_manager\app.py set-password`  (hidden prompt)
3. Copy `api_key_view_command_for_me.txt.example` to `api_key_view_command_for_me.txt` and put your own `ssh <alias> cat <path>/api_key` line in it (git-ignored).
4. New Kaggle session: run your restore cells, then `kaggle_cell5_verify_strata_ui.py` (read-only) - see [docs/INSTALL_RESTORE.md](docs/INSTALL_RESTORE.md).
5. `python kaggle_scripts\link_with_pc.py --detach`, then `.\scripts\start.ps1`, open `http://127.0.0.1:18100/strata/`.

## Layout
| Path | What |
|---|---|
| `chat_manager/` | backend: `server.py` (HTTP, auth routes), `auth.py` (scrypt password, sessions, CSRF), `db.py` + `schema*.sql` + `migrations.py` (SQLite), `ui_store.py` (STRATA chat <-> SQLite, revisions), `strata_host.py` (serves `/strata/`, strict API allowlist, SSE relay, tool-trace events), `upstream.py` (gateway client, approved key retrieval), `backup.py`/`restore.py`, `app.py` (CLI) |
| `chat_manager/strata_ui/` | the STRATA UI copy (55 files) + `MANIFEST.sha256` |
| `chat_manager/strata_ui_shim/chatstore.js` | the one replaced file (source of the adapter) |
| `chat_manager/_backups/strata_ui_0.1.69_20261129/` | the verified ORIGINAL UI from Kaggle, with manifests (rollback point and test baseline) |
| `chat_manager/kaggle_cell5_verify_strata_ui.py` | read-only Kaggle compatibility cell |
| `chat_manager/tests/` | 311 tests (mock STRATA + temporary databases only) |
| `kaggle_scripts/` | your existing Kaggle restore cells and gateway - copied unchanged, do not edit |
| `scripts/` | install / start / backup helpers (manual, no autostart) |
| `tools/check_openai_endpoint.py` | verifies an OpenAI-compatible endpoint |
| `docs/` | install/restore, updating, security, OpenAI API |

## Screenshot
The STRATA **Monitor** tab, served from Windows at `http://127.0.0.1:18100/strata/#monitor` while the Kaggle model (Inkling-2-Mini SQ-20, 128K context) is generating: live speed, GPU load, VRAM, temperature, power, PCIe and CPU.

![STRATA Monitor tab served at 127.0.0.1:18100/strata/#monitor, showing the model generating at 29.8 tokens/s with GPU, VRAM, power and CPU graphs](docs/images/strata-monitor.jpg)

### Model, hardware and "Connect your tools"
The STRATA settings page shows the loaded model (Inkling-2-Mini-SQ-20, engine 0.1.69, 131,072-token context, images on), the Kaggle hardware (2x Tesla T4, 31 GB RAM) and ready-made client addresses.

![STRATA settings page: Model and engine, This PC (Tesla T4 x2, Xeon, 31 GB), and Connect your tools with the OpenAI and Anthropic base URLs](docs/images/strata-settings-connect.jpg)

> **Note on the addresses in this screenshot.** STRATA prints the address of the page it is opened from, so it shows `http://127.0.0.1:18100/v1`. This Chat Manager does **not** serve `/v1` on port 18100 (it returns 404). In this setup use the SSH-forwarded STRATA endpoint **`http://127.0.0.1:18080/v1`** (or `http://127.0.0.1:18090/v1` with web tools) with your Kaggle API key. See [docs/OPENAI_API.md](docs/OPENAI_API.md).

## Never in this repo
`api_key_view_command_for_me.txt`, `auth.json`, any `*.db`/`-wal`/`-shm`, database backups, `.venv`, logs. See `.gitignore` and [docs/SECURITY.md](docs/SECURITY.md).

## Upstream project and licensing
This project builds on **STRATA** by [Niko1221](https://github.com/niko1221) and the Strata contributors: <https://github.com/niko1221/strata> (MIT). It is an unofficial, independent integration, not affiliated with or endorsed by the upstream project. See [ACKNOWLEDGMENTS.md](ACKNOWLEDGMENTS.md).

The STRATA UI files are MIT-licensed; the upstream licence is kept in [docs/STRATA_LICENSE_MIT.txt](docs/STRATA_LICENSE_MIT.txt). The rest of this repository has no licence file yet.
