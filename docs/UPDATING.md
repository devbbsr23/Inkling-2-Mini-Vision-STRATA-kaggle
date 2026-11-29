# Updating without losing data
The database lives in `chat_manager_data\` which is **outside git** (ignored). Updating code never touches it.
1. Stop the Chat Manager.  2. `.\scripts\backup-db.ps1 -Label pre-update` (verified copy).  3. `git pull` (or extract the new release over the code, never over `chat_manager_data\`).
4. `python -I chat_manager\app.py status` (shows schema version) and run `.\scripts\install.ps1` tests.  5. `.\scripts\start.ps1`.
Schema changes only ship as numbered migrations in `migrations.py`, which are applied with a backup first; read the release notes before pulling.
Keep a second copy of your database backups outside GitHub (the repo is not a backup of your conversations).
If you change `chat_manager/strata_ui/`, regenerate its `MANIFEST.sha256` and update the pinned hashes in the Kaggle cell.
