import argparse
import os
import logging
import sys
from pathlib import Path

# 'python -I' does not put the script directory on sys.path; make sibling imports work either way.
sys.path.insert(0, str(Path(__file__).resolve().parent))

import auth as authmod
import backup
import restore
from db import ChatDB, ChatDBError, NotFoundError, default_data_dir, default_db_path

logger = logging.getLogger("chat_manager.app")


def _data_dir(args) -> Path:
    return Path(args.data_dir) if args.data_dir else default_data_dir()


def _db_path(args) -> Path:
    return _data_dir(args) / "chat.db"


def _backup_dir(args) -> Path:
    return _data_dir(args) / "backups"


def _open_existing(args) -> ChatDB:
    """Open an EXISTING, already-migrated database for a read-only command.

    A wrong --data-dir must give a clear error, never a freshly created empty database, and a read command must
    not migrate anything: that is what 'init' is for.
    """
    return ChatDB(_db_path(args), busy_timeout_ms=args.busy_timeout_ms, create=False, migrate=False)


def cmd_init(args) -> int:
    db_path = _db_path(args)
    with ChatDB(db_path, busy_timeout_ms=args.busy_timeout_ms, backup_dir=_backup_dir(args)) as db:
        stats = db.stats()
    print(f"initialized: {db_path}")
    print(f"schema_version: {stats['schema_version']}")
    print(f"db_id: {stats['db_id']}")
    return 0


def cmd_status(args) -> int:
    db_path = _db_path(args)
    with _open_existing(args) as db:
        stats = db.stats()
        integrity = db.integrity_check()
        fk = db.foreign_key_check()
        journal = db.journal_mode()
        fts = db.fts_integrity()
    print(f"database: {db_path}")
    print(f"schema_version: {stats['schema_version']}")
    print(f"db_id: {stats['db_id']}")
    print(f"journal_mode: {journal}")
    print(f"file_size: {stats['file_size']} bytes")
    print(f"wal_size: {stats['wal_size']} bytes")
    print("counts:")
    for table, count in stats["counts"].items():
        print(f"  {table}: {count}")
    print(f"integrity_check: {'ok' if integrity == ['ok'] else integrity}")
    print(f"foreign_key_check: {'ok' if not fk else fk}")
    print(f"fts_integrity: {'ok' if not fts else fts}")
    return 0 if (integrity == ["ok"] and not fk and not fts) else 2


def cmd_fts_check(args) -> int:
    with _open_existing(args) as db:
        problems = db.fts_integrity()
    if problems:
        print("search index is DAMAGED (messages are not affected). Run: reindex", file=sys.stderr)
        for p in problems:
            print(f"  - {p}", file=sys.stderr)
        return 2
    print("fts_integrity: ok")
    return 0


def cmd_reindex(args) -> int:
    # Rebuilding derived data needs a writable connection but never changes the schema: still no migration here.
    with ChatDB(_db_path(args), busy_timeout_ms=args.busy_timeout_ms, create=False, migrate=False) as db:
        result = db.rebuild_fts()
    print(f"search index rebuilt: {result['messages_indexed']} messages indexed")
    return 0


def cmd_list(args) -> int:
    db_path = _db_path(args)
    with _open_existing(args) as db:
        convs = db.list_conversations(
            include_archived=args.include_archived,
            archived_only=args.archived_only,
            pinned_first=not args.no_pinned_first,
            limit=args.limit,
            offset=args.offset,
        )
    if not convs:
        print("no conversations")
        return 0
    for c in convs:
        flags = []
        if c.get("pinned"):
            flags.append("pinned")
        if c.get("archived"):
            flags.append("archived")
        flag_str = f" [{','.join(flags)}]" if flags else ""
        print(f"{c['conversation_id']}  {c['title'] or '(untitled)'}{flag_str}  messages={c['message_count']}  last={c['last_message_at']}")
    return 0


def cmd_search(args) -> int:
    db_path = _db_path(args)
    with _open_existing(args) as db:
        results = db.search_messages(
            args.query,
            limit=args.limit,
            offset=args.offset,
            conversation_id=args.conversation_id,
            include_archived=not args.exclude_archived,
            raw=args.raw,
        )
    if not results:
        print("no matches")
        return 0
    for r in results:
        print(f"{r['message_id']}  conv={r['conversation_id']}  seq={r['sequence_number']}  role={r['role']}  rank={r['rank']:.4f}")
        print(f"  title: {r['conversation_title']}")
        print(f"  snippet: {r['snippet']}")
    return 0


def cmd_backup(args) -> int:
    db_path = _db_path(args)
    bdir = _backup_dir(args)
    if not db_path.exists():
        raise ChatDBError(f"database does not exist: {db_path}")
    result = backup.create_backup(db_path, bdir, label=args.label, keep=args.keep, allow_damaged_index=args.allow_damaged_index)
    print(f"backup created: {result.path}")
    print(f"  sha256: {result.sha256}")
    print(f"  size: {result.size} bytes")
    print(f"  schema_version: {result.schema_version}")
    print(f"  db_id: {result.db_id}")
    return 0


def cmd_verify(args) -> int:
    result = backup.verify_backup(args.file)
    if result.ok:
        print(f"OK: {args.file}")
        print(f"  schema_version: {result.schema_version}")
        print(f"  sha256: {result.sha256}")
        return 0
    print(f"FAILED: {args.file}", file=sys.stderr)
    for p in result.problems:
        print(f"  - {p}", file=sys.stderr)
    return 1


def cmd_restore(args) -> int:
    db_path = _db_path(args)
    result = restore.restore_backup(
        args.file,
        db_path,
        replace=args.replace,
        preserve_dir=_backup_dir(args),
    )
    print(f"restored: {result.restored_path}")
    print(f"verified: {result.verified}")
    print(f"schema_version: {result.schema_version}")
    if result.preserved_copy is not None:
        print(f"preserved_copy: {result.preserved_copy}")
    for kept in result.kept_originals:
        print(f"kept_original: {kept}")
    return 0


def cmd_serve(args) -> int:
    import server
    argv = ["--data-dir", str(_data_dir(args)), "--port", str(args.port), "--upstream", args.upstream,
            "--busy-timeout-ms", str(args.busy_timeout_ms)]
    if args.key_command_file:
        argv += ["--key-command-file", args.key_command_file]
    if getattr(args, "allow_admin_writes", False):
        argv += ["--allow-admin-writes"]
    return server.main(argv)


def _interactive_console() -> bool:
    """True only for a real interactive console. On Windows os.isatty() is also True for the NUL device, so ask the console API."""
    try:
        if not sys.stdin.isatty():
            return False
        if os.name == "nt":
            import ctypes
            mode = ctypes.c_uint()
            handle = ctypes.windll.kernel32.GetStdHandle(-10)          # STD_INPUT_HANDLE
            return bool(ctypes.windll.kernel32.GetConsoleMode(handle, ctypes.byref(mode)))
        return True
    except Exception:
        return False


def cmd_set_password(args) -> int:
    """Set or change the login password. Interactive only: the prompts are hidden and nothing is accepted from a pipe, an
    argument or an environment variable, so the password cannot end up in a log, a history file or this tool's output."""
    import getpass
    import auth
    if not _interactive_console():
        print("error: run this yourself in a terminal; the password is typed at a hidden prompt and never passed any other way.", file=sys.stderr)
        return 1
    store = auth.PasswordStore(_data_dir(args) / auth.AUTH_FILE)
    current = getpass.getpass("Current password: ") if store.is_configured() else None
    first = getpass.getpass(f"New password (at least {auth.MIN_PASSWORD_LEN} characters): ")
    if first != getpass.getpass("Repeat the new password: "):
        print("error: the two entries differ; nothing was changed.", file=sys.stderr)
        return 1
    result = store.set_password(first, current)
    print(f"Password saved (salted scrypt hash, generation {result['generation']}) in {store.path}")
    print("File access restricted to your Windows account." if result["acl_restricted"] else "Warning: could not restrict the file's permissions; protect the data folder yourself.")
    print("Every existing login session is now invalid. Restart the server if it is running." if result["generation"] > 1 else "Start the server with: app.py serve")
    return 0


def cmd_auth_status(args) -> int:
    import auth
    info = auth.PasswordStore(_data_dir(args) / auth.AUTH_FILE).info()
    if not info["configured"]:
        print("login password: NOT SET (the server will not start); run: app.py set-password")
        return 0
    print(f"login password: set (generation {info['generation']}, updated {info['updated_at']}, {info['kdf']})")
    return 0


def cmd_backups(args) -> int:
    bdir = _backup_dir(args)
    backups = backup.list_backups(bdir)
    if not backups:
        print("no backups found")
        return 0
    for b in backups:
        print(f"{b['created']}  {b['size']:>12}  {b['label'] or '(scheduled)'}  {b['path']}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="chat_manager CLI (init/status/list/search/fts-check/reindex/backup/verify/restore/backups)"
    )
    parser.add_argument("--data-dir", default=None, help="data directory (default: <project>/chat_manager_data)")
    parser.add_argument("--busy-timeout-ms", type=int, default=5000, help="SQLite busy timeout in ms")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="create/migrate the database")
    p_init.set_defaults(func=cmd_init)

    p_status = sub.add_parser("status", help="show database status")
    p_status.set_defaults(func=cmd_status)

    p_list = sub.add_parser("list", help="list conversations")
    p_list.add_argument("--include-archived", action="store_true", help="include archived conversations")
    p_list.add_argument("--archived-only", action="store_true", help="only archived conversations")
    p_list.add_argument("--no-pinned-first", action="store_true", help="do not sort pinned first")
    p_list.add_argument("--limit", type=int, default=100)
    p_list.add_argument("--offset", type=int, default=0)
    p_list.set_defaults(func=cmd_list)

    p_search = sub.add_parser("search", help="search message content")
    p_search.add_argument("query", help="search query")
    p_search.add_argument("--limit", type=int, default=20)
    p_search.add_argument("--offset", type=int, default=0)
    p_search.add_argument("--conversation-id", default=None)
    p_search.add_argument("--exclude-archived", action="store_true", help="exclude archived conversations")
    p_search.add_argument("--raw", action="store_true", help="pass the query to FTS5 verbatim")
    p_search.set_defaults(func=cmd_search)

    p_backup = sub.add_parser("backup", help="create a backup")
    p_backup.add_argument("--label", default="", help="optional label")
    p_backup.add_argument("--keep", type=int, default=14, help="keep N scheduled backups")
    p_backup.add_argument("--allow-damaged-index", action="store_true", help="back up even if only the search index is damaged")
    p_backup.set_defaults(func=cmd_backup)

    p_verify = sub.add_parser("verify", help="verify a backup file")
    p_verify.add_argument("file", help="backup file to verify")
    p_verify.set_defaults(func=cmd_verify)

    p_restore = sub.add_parser("restore", help="restore a backup into the data dir")
    p_restore.add_argument("file", help="backup file to restore")
    p_restore.add_argument("--replace", action="store_true", help="replace an existing target database")
    p_restore.set_defaults(func=cmd_restore)

    p_fts = sub.add_parser("fts-check", help="check the search index with FTS5's own integrity-check")
    p_fts.set_defaults(func=cmd_fts_check)

    p_reindex = sub.add_parser("reindex", help="rebuild the search index from the messages (messages are not touched)")
    p_reindex.set_defaults(func=cmd_reindex)

    p_backups = sub.add_parser("backups", help="list backups")
    p_backups.set_defaults(func=cmd_backups)

    p_serve = sub.add_parser("serve", help="start the local chat interface (manual start; binds 127.0.0.1 only)")
    p_serve.add_argument("--port", type=int, default=18100)
    p_serve.add_argument("--upstream", default="http://127.0.0.1:18090", help="the SSH-forwarded gateway")
    p_serve.add_argument("--key-command-file", default=None, help="note holding the approved 'ssh <alias> cat <path>/api_key' command (default: <project>/../api_key_view_command_for_me.txt)")
    p_serve.add_argument("--allow-admin-writes", action="store_true", help="let the STRATA page change the server's run config / shared settings (off by default)")
    p_serve.set_defaults(func=cmd_serve)

    p_pw = sub.add_parser("set-password", help="set/change the login password (interactive, hidden prompt; run it yourself)")
    p_pw.set_defaults(func=cmd_set_password)

    p_as = sub.add_parser("auth-status", help="show whether a login password is set (never shows it)")
    p_as.set_defaults(func=cmd_auth_status)

    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except NotFoundError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except ChatDBError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except backup.BackupError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except restore.RestoreError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except authmod.AuthConfigError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except Exception as e:
        logger.exception("unexpected error")
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
