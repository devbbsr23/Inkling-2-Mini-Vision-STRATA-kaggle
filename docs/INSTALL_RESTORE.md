# Install, restore, start

## A. Fresh Windows install
1. Install Python 3.11+ (python.org build, includes SQLite FTS5) and OpenSSH client. Clone/extract this repo to any folder.
2. `.\scripts\install.ps1` - creates `.venv`, runs the tests (scratch data only, the real data folder is never touched).
3. `.\.venv\Scripts\python.exe -I chat_manager\app.py set-password` (you type it; it is stored only as a scrypt hash in `chat_manager_data\auth.json`).
4. Create `api_key_view_command_for_me.txt` in the repo root from the `.example` (one line: `ssh <your alias> cat <path>/api_key`). Your SSH alias/config stays yours; this repo never edits it.
5. Restore the database (if you have one): `chat_manager\app.py restore <backup file>`; or copy `chat_manager_data\` from your own backup while the server is stopped.

## B. New Kaggle session - order
Kaggle (existing cells, unchanged): `one_click_server_restore.py` -> `cell1_restore_model.py` -> `web_tool_restore.py` -> `cell2_start_server.py` -> `cell4_web_tool.py` (ACTION="start").
Then paste `chat_manager/kaggle_cell5_verify_strata_ui.py` into a cell: **read-only**; expects `RESULT: COMPATIBLE` (55/55 files identical to the verified 0.1.69 UI).
If it says DIFFERENT, stop; the Windows UI copy was verified only against 0.1.69.
The new UI is **not** restored on Kaggle: it is served from Windows. Kaggle keeps its own original UI at 18080.

## C. Windows side after Kaggle is up
1. `python kaggle_scripts\link_with_pc.py --detach`
2. `.\scripts\start.ps1` (manual; stop it with Ctrl+C). A fresh API key is fetched through the approved note command, in memory only.
3. Open `http://127.0.0.1:18100/strata/`.

## D. Rollback
* Back to the original STRATA page: stop the Chat Manager; use `http://127.0.0.1:18080/` (untouched).
* Original UI files: `chat_manager/_backups/strata_ui_0.1.69_20261129/` (verify with `sha256sum -c MANIFEST.sha256`).
* Code: `git checkout <tag>`; the database needs no change (no schema change between releases without a migration, see UPDATING).
