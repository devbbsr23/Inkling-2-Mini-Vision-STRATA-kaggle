# Security notes
* Secrets are never in the repo: the API key is fetched at start-up from the output of your own note command and held in memory; the login password is only a scrypt hash in `chat_manager_data\auth.json` (ignored).
* The server binds 127.0.0.1 only; all routes except the login page need a session cookie (HttpOnly, SameSite=Strict); state-changing calls need the CSRF token; lockout grows after failed logins.
* `/strata/` relays only an allowlist of STRATA routes; there is no open proxy. Admin writes (`config`, `settings` POST) are off unless `--allow-admin-writes`.
* The STRATA page may keep its own key in browser localStorage if you type one there (testing arrangement); with none set, the server injects the key.
* Before every push run `python tools/scan_secrets.py` (and review `git status`). Treat any key that ever appeared in a commit as compromised and rotate it (a new Kaggle session issues a new key).
