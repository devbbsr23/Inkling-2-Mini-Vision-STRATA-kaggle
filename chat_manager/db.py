import hashlib
import sqlite3
import threading
import uuid
import json
import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

import migrations

logger = logging.getLogger("chat_manager.db")


class ChatDBError(Exception):
    pass


class NotFoundError(ChatDBError):
    pass


class DatabaseCorruptError(ChatDBError):
    pass


class ArchivedConversationError(ChatDBError):
    """The conversation is archived: unarchive it explicitly before adding messages or turns."""


class RequestConflictError(ChatDBError):
    """A client_request_id was reused with different request content."""


CHECKPOINT_MODES = ("PASSIVE", "FULL", "RESTART", "TRUNCATE")

TURN_STATES = ("pending", "streaming", "complete", "interrupted", "failed")
# complete is final. interrupted/failed may be resumed or retried. No state ever re-enters pending.
TURN_TRANSITIONS = {
    "pending": {"streaming", "complete", "interrupted", "failed"},
    "streaming": {"complete", "interrupted", "failed"},
    "interrupted": {"streaming", "complete", "failed"},
    "failed": {"streaming"},
    "complete": set(),
}


def request_fingerprint(user_content: str) -> str:
    """Stable fingerprint of the request content, used to detect a reused client_request_id with different content."""
    return hashlib.sha256(str(user_content).encode("utf-8")).hexdigest()


_clock_lock = threading.Lock()
_last_clock = None


def utcnow() -> str:
    """UTC timestamp, strictly increasing within this process.

    The Windows clock ticks only about every 15 ms, so two events in the same tick would otherwise get identical
    timestamps and an arbitrary order. Each call returns at least 1 microsecond more than the previous one.
    """
    global _last_clock
    with _clock_lock:
        now = datetime.now(timezone.utc)
        if _last_clock is not None and now <= _last_clock:
            now = _last_clock + timedelta(microseconds=1)
        _last_clock = now
        return now.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def default_data_dir() -> Path:
    return Path(__file__).resolve().parent.parent / "chat_manager_data"


def default_db_path() -> Path:
    return default_data_dir() / "chat.db"


def _json_dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _json_loads(s: Any) -> Any:
    if s is None:
        return None
    try:
        return json.loads(s)
    except Exception:
        return None


def _row_to_dict(row: sqlite3.Row, json_fields: tuple = (), bool_fields: tuple = ()) -> dict:
    d = dict(row)
    for f in json_fields:
        if f in d:
            d[f] = _json_loads(d[f])
    for f in bool_fields:
        if f in d and d[f] is not None:
            d[f] = bool(d[f])
    return d


class ChatDB:
    def __init__(self, path, *, busy_timeout_ms=5000, check_on_open=True, backup_dir=None, create=True, migrate=True):
        self.path = Path(path)
        self.busy_timeout_ms = int(busy_timeout_ms)
        self.check_on_open = bool(check_on_open)
        self.backup_dir = Path(backup_dir) if backup_dir is not None else None
        self.create = bool(create)
        self.migrate = bool(migrate)

        # UNC / network path refusal
        s = str(self.path)
        if s.startswith("\\\\") or s.startswith("//"):
            raise ChatDBError("UNC/network paths are not supported (WAL requires a local filesystem)")

        if self.create:
            self.path.parent.mkdir(parents=True, exist_ok=True)

        self._local = threading.local()
        self._lock = threading.Lock()
        self._conns = {}  # sqlite3.Connection -> owning Thread, so connections of finished threads can be reclaimed
        self._init_done = False
        self._closed = False

        if not self.create and not self.path.exists():
            raise ChatDBError(f"database does not exist: {self.path}")
        # Fail fast: open, check and migrate now, so a corrupt or too-new database is reported at startup.
        self._conn()

    # ---------- connection management ----------

    def _new_connection(self) -> sqlite3.Connection:
        self._prune_dead_connections()
        conn = sqlite3.connect(str(self.path), isolation_level=None, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            if self.check_on_open and not self._init_done:
                # Read-only check FIRST: a corrupt file must be reported without being modified
                # (switching journal mode would write to the file header).
                qc = conn.execute("PRAGMA quick_check").fetchone()
                if qc is None or str(qc[0]).lower() != "ok":
                    raise DatabaseCorruptError("database failed quick_check")
            conn.execute("PRAGMA journal_mode=WAL")
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            if str(mode).lower() != "wal":
                raise ChatDBError(f"failed to enable WAL mode (got {mode!r})")
            conn.execute("PRAGMA synchronous=FULL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute(f"PRAGMA busy_timeout={int(self.busy_timeout_ms)}")
        except sqlite3.DatabaseError as exc:
            conn.close()
            raise DatabaseCorruptError(f"cannot open database: {exc}") from exc
        except BaseException:
            conn.close()
            raise
        with self._lock:
            self._conns[conn] = threading.current_thread()
        return conn

    def _discard(self, conn: sqlite3.Connection) -> None:
        with self._lock:
            self._conns.pop(conn, None)
        try:
            conn.close()
        except Exception:
            pass

    def _prune_dead_connections(self) -> int:
        """Close connections whose owning thread has finished (they can never be used again)."""
        me = threading.current_thread()
        with self._lock:
            dead = [c for c, t in self._conns.items() if t is not me and not t.is_alive()]
            for c in dead:
                del self._conns[c]
        for c in dead:
            try:
                c.close()
            except Exception:
                pass
        return len(dead)

    def release_connection(self) -> None:
        """Close the CURRENT thread's connection. Worker threads should call this before they exit.

        The next use from this thread transparently opens a new connection. Not allowed inside a transaction.
        """
        if getattr(self._local, "tx_depth", 0):
            raise ChatDBError("cannot release the connection inside a transaction")
        conn = getattr(self._local, "conn", None)
        self._local.conn = None
        if conn is not None:
            self._discard(conn)

    def open_connection_count(self) -> int:
        """Number of connections currently open (finished threads' connections are reclaimed first)."""
        self._prune_dead_connections()
        with self._lock:
            return len(self._conns)

    def _conn(self) -> sqlite3.Connection:
        if self._closed:
            raise ChatDBError("ChatDB is closed")
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = self._new_connection()
            try:
                self._ensure_initialized(conn)
            except BaseException:
                self._discard(conn)   # never cache a connection whose initialization failed
                raise
            self._local.conn = conn
        return conn

    def _ensure_initialized(self, conn: sqlite3.Connection):
        with self._lock:
            if self._init_done:
                return
            if self.check_on_open:
                qc = conn.execute("PRAGMA quick_check").fetchone()
                if qc is None or str(qc[0]).lower() != "ok":
                    raise DatabaseCorruptError("database failed quick_check")
            if not self.migrate:
                have = migrations.current_version(conn)
                latest = max(m.version for m in migrations.MIGRATIONS)
                if have > latest:
                    raise ChatDBError(f"database schema version {have} is newer than this code (latest {latest})")
                if have < latest:
                    raise ChatDBError(f"database schema version {have} is older than this code (latest {latest}): run 'init' to migrate it first")
                self._init_done = True
                return
            def before_apply(from_version, to_version):
                if self.backup_dir is not None:
                    import backup
                    # a damaged search index is derived data and must not block the safety backup
                    backup.create_backup(self.path, self.backup_dir, label=f"premigrate_v{from_version}", allow_damaged_index=True)
            migrations.migrate(conn, before_apply=before_apply)
            # ensure app_meta.db_id
            row = conn.execute("SELECT value FROM app_meta WHERE key='db_id'").fetchone()
            if row is None:
                conn.execute("INSERT INTO app_meta(key, value) VALUES ('db_id', ?)", (uuid.uuid4().hex,))
            self._init_done = True

    def close(self):
        with self._lock:
            self._closed = True
            conns = list(self._conns)
            self._conns = {}
        for c in conns:
            try:
                c.close()
            except Exception:
                pass
        self._local.conn = None

    def __enter__(self):
        self._conn()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    # ---------- transactions ----------

    def transaction(self):
        return _Transaction(self)

    # ---------- conversations ----------

    def create_conversation(self, title="", system_prompt="", settings=None, metadata=None, conversation_id=None) -> dict:
        conn = self._conn()
        cid = conversation_id or uuid.uuid4().hex
        now = utcnow()
        settings_json = _json_dumps(settings if settings is not None else {})
        metadata_json = _json_dumps(metadata if metadata is not None else {})
        conn.execute(
            "INSERT INTO conversations(conversation_id, title, system_prompt, settings_json, metadata, created_at, updated_at, last_message_at, pinned, archived) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 0)",
            (cid, title, system_prompt, settings_json, metadata_json, now, now, now),
        )
        return self.get_conversation(cid)

    def get_conversation(self, conversation_id) -> dict:
        conn = self._conn()
        row = conn.execute("SELECT * FROM conversations WHERE conversation_id=?", (conversation_id,)).fetchone()
        if row is None:
            raise NotFoundError(f"conversation not found: {conversation_id}")
        return _row_to_dict(row, ("settings_json", "metadata"), ("pinned", "archived")) | {"settings": _json_loads(row["settings_json"]), "metadata": _json_loads(row["metadata"])}

    def list_conversations(self, include_archived=False, archived_only=False, pinned_first=True, limit=100, offset=0) -> list:
        conn = self._conn()
        where = []
        params = []
        if archived_only:
            where.append("archived = 1")
        elif not include_archived:
            where.append("archived = 0")
        where_sql = ("WHERE " + " AND ".join(where)) if where else ""
        order = []
        if pinned_first:
            order.append("pinned DESC")
        order.append("last_message_at DESC")
        order.append("created_at DESC")
        order.append("c.rowid DESC")  # deterministic for events that still share a timestamp (e.g. other processes)
        sql = (
            "SELECT c.*, (SELECT COUNT(*) FROM messages m WHERE m.conversation_id = c.conversation_id) AS message_count "
            "FROM conversations c " + where_sql + " ORDER BY " + ", ".join(order) + " LIMIT ? OFFSET ?"
        )
        params.extend([int(limit), int(offset)])
        rows = conn.execute(sql, params).fetchall()
        out = []
        for r in rows:
            d = _row_to_dict(r, ("settings_json", "metadata"), ("pinned", "archived"))
            d["settings"] = _json_loads(r["settings_json"])
            d["metadata"] = _json_loads(r["metadata"])
            d["message_count"] = int(r["message_count"])
            out.append(d)
        return out

    def rename_conversation(self, conversation_id, title) -> dict:
        conn = self._conn()
        now = utcnow()
        cur = conn.execute("UPDATE conversations SET title=?, updated_at=? WHERE conversation_id=?", (title, now, conversation_id))
        if cur.rowcount == 0:
            raise NotFoundError(f"conversation not found: {conversation_id}")
        return self.get_conversation(conversation_id)

    def update_conversation(self, conversation_id, system_prompt=None, settings=None, metadata=None) -> dict:
        conn = self._conn()
        with self.transaction():
            row = conn.execute("SELECT * FROM conversations WHERE conversation_id=?", (conversation_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"conversation not found: {conversation_id}")
            now = utcnow()
            new_sp = system_prompt if system_prompt is not None else row["system_prompt"]
            new_settings = _json_dumps(settings) if settings is not None else row["settings_json"]
            new_metadata = _json_dumps(metadata) if metadata is not None else row["metadata"]
            conn.execute(
                "UPDATE conversations SET system_prompt=?, settings_json=?, metadata=?, updated_at=? WHERE conversation_id=?",
                (new_sp, new_settings, new_metadata, now, conversation_id),
            )
        return self.get_conversation(conversation_id)

    def set_archived(self, conversation_id, archived: bool) -> dict:
        conn = self._conn()
        now = utcnow()
        cur = conn.execute("UPDATE conversations SET archived=?, updated_at=? WHERE conversation_id=?", (1 if archived else 0, now, conversation_id))
        if cur.rowcount == 0:
            raise NotFoundError(f"conversation not found: {conversation_id}")
        return self.get_conversation(conversation_id)

    def set_pinned(self, conversation_id, pinned: bool) -> dict:
        conn = self._conn()
        now = utcnow()
        cur = conn.execute("UPDATE conversations SET pinned=?, updated_at=? WHERE conversation_id=?", (1 if pinned else 0, now, conversation_id))
        if cur.rowcount == 0:
            raise NotFoundError(f"conversation not found: {conversation_id}")
        return self.get_conversation(conversation_id)

    # ---------- messages ----------

    def append_message(self, conversation_id, role, content="", *, reasoning="", tool_calls=None, tool_call_id=None, tool_name=None, status="complete", turn_id=None, metadata=None, model=None, usage=None, message_id=None) -> dict:
        if role not in ("system", "user", "assistant", "tool"):
            raise ValueError(f"invalid role: {role}")
        if status not in ("complete", "streaming", "interrupted", "failed"):
            raise ValueError(f"invalid status: {status}")
        conn = self._conn()
        with self.transaction():
            self._require_open_conversation(conn, conversation_id)
            max_seq = conn.execute("SELECT COALESCE(MAX(sequence_number),0) AS m FROM messages WHERE conversation_id=?", (conversation_id,)).fetchone()["m"]
            seq = int(max_seq) + 1
            mid = message_id or uuid.uuid4().hex
            now = utcnow()
            tool_calls_json = _json_dumps(tool_calls) if tool_calls is not None else None
            metadata_json = _json_dumps(metadata if metadata is not None else {})
            usage_json = _json_dumps(usage) if usage is not None else None
            conn.execute(
                "INSERT INTO messages(message_id, conversation_id, sequence_number, role, content, reasoning, tool_calls_json, tool_call_id, tool_name, status, turn_id, metadata, created_at, model, usage_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (mid, conversation_id, seq, role, content, reasoning, tool_calls_json, tool_call_id, tool_name, status, turn_id, metadata_json, now, model, usage_json),
            )
            conn.execute("UPDATE conversations SET last_message_at=?, updated_at=? WHERE conversation_id=?", (now, now, conversation_id))
        return self.get_message(mid)

    @staticmethod
    def _require_open_conversation(conn, conversation_id) -> None:
        row = conn.execute("SELECT archived FROM conversations WHERE conversation_id=?", (conversation_id,)).fetchone()
        if row is None:
            raise NotFoundError(f"conversation not found: {conversation_id}")
        if row["archived"]:
            raise ArchivedConversationError(f"conversation is archived, unarchive it first: {conversation_id}")

    def get_message(self, message_id) -> dict:
        conn = self._conn()
        row = conn.execute("SELECT * FROM messages WHERE message_id=?", (message_id,)).fetchone()
        if row is None:
            raise NotFoundError(f"message not found: {message_id}")
        return self._message_dict(row)

    def get_messages(self, conversation_id, *, after_sequence=0, limit=None, statuses=None) -> list:
        conn = self._conn()
        where = ["conversation_id=?", "sequence_number > ?"]
        params = [conversation_id, int(after_sequence)]
        if statuses:
            placeholders = ",".join("?" * len(statuses))
            where.append(f"status IN ({placeholders})")
            params.extend(statuses)
        sql = "SELECT * FROM messages WHERE " + " AND ".join(where) + " ORDER BY sequence_number ASC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))
        rows = conn.execute(sql, params).fetchall()
        return [self._message_dict(r) for r in rows]

    def _message_dict(self, row) -> dict:
        d = dict(row)
        d["tool_calls"] = _json_loads(d.pop("tool_calls_json"))
        d["metadata"] = _json_loads(d.pop("metadata"))
        d["usage"] = _json_loads(d.pop("usage_json"))
        return d

    def append_to_message(self, message_id, content_delta="", reasoning_delta="") -> dict:
        conn = self._conn()
        with self.transaction():
            row = conn.execute("SELECT status FROM messages WHERE message_id=?", (message_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"message not found: {message_id}")
            if row["status"] == "complete":
                raise ValueError("cannot append to a complete message")
            conn.execute(
                "UPDATE messages SET content = content || ?, reasoning = reasoning || ? WHERE message_id=?",
                (content_delta, reasoning_delta, message_id),
            )
        return self.get_message(message_id)

    def set_message_status(self, message_id, status, *, usage=None, model=None) -> dict:
        if status not in ("complete", "streaming", "interrupted", "failed"):
            raise ValueError(f"invalid status: {status}")
        conn = self._conn()
        with self.transaction():
            self._set_message_status_tx(conn, message_id, status, usage, model)
        return self.get_message(message_id)

    def _set_message_status_tx(self, conn, message_id, status, usage, model) -> None:
        row = conn.execute("SELECT * FROM messages WHERE message_id=?", (message_id,)).fetchone()
        if row is None:
            raise NotFoundError(f"message not found: {message_id}")
        old = row["status"]
        allowed = {
            "streaming": {"complete", "interrupted", "failed"},
            "interrupted": {"streaming", "complete", "failed"},
            "failed": {"streaming"},
            "complete": set(),
        }
        if status not in allowed.get(old, set()):
            raise ValueError(f"illegal transition: {old} -> {status}")
        usage_json = _json_dumps(usage) if usage is not None else row["usage_json"]
        model_val = model if model is not None else row["model"]
        conn.execute("UPDATE messages SET status=?, usage_json=?, model=? WHERE message_id=?", (status, usage_json, model_val, message_id))
        # the end (or restart) of a response is real conversation activity: keep last_message_at monotonic and current
        now = utcnow()
        conn.execute(
            "UPDATE conversations SET last_message_at = max(last_message_at, ?), updated_at = ? WHERE conversation_id=?",
            (now, now, row["conversation_id"]),
        )

    # ---------- turns ----------

    def create_turn(self, conversation_id, client_request_id, state="pending", request_hash=None) -> tuple:
        """Create a turn. Returns (turn, created). A repeated identical request returns the existing turn
        (created=False); a repeated client_request_id with a different request_hash raises RequestConflictError."""
        if state not in TURN_STATES:
            raise ValueError(f"invalid state: {state}")
        conn = self._conn()
        with self.transaction():
            existing = conn.execute("SELECT * FROM turns WHERE conversation_id=? AND client_request_id=?", (conversation_id, client_request_id)).fetchone()
            if existing is not None:
                self._check_same_request(existing, request_hash)
                return self._turn_dict(existing), False
            self._require_open_conversation(conn, conversation_id)
            tid = uuid.uuid4().hex
            now = utcnow()
            conn.execute(
                "INSERT INTO turns(turn_id, conversation_id, client_request_id, state, started_at, request_hash) VALUES (?, ?, ?, ?, ?, ?)",
                (tid, conversation_id, client_request_id, state, now, request_hash),
            )
        return self.get_turn(tid), True

    @staticmethod
    def _check_same_request(existing_row, request_hash) -> None:
        old = existing_row["request_hash"]
        if old is not None and request_hash is not None and old != request_hash:
            raise RequestConflictError(
                f"client_request_id {existing_row['client_request_id']!r} was already used with different request content"
            )

    def get_turn(self, turn_id) -> dict:
        conn = self._conn()
        row = conn.execute("SELECT * FROM turns WHERE turn_id=?", (turn_id,)).fetchone()
        if row is None:
            raise NotFoundError(f"turn not found: {turn_id}")
        return self._turn_dict(row)

    def get_turn_by_request(self, conversation_id, client_request_id) -> Optional[dict]:
        conn = self._conn()
        row = conn.execute("SELECT * FROM turns WHERE conversation_id=? AND client_request_id=?", (conversation_id, client_request_id)).fetchone()
        if row is None:
            return None
        return self._turn_dict(row)

    def _turn_dict(self, row) -> dict:
        d = dict(row)
        d["usage"] = _json_loads(d.pop("usage_json"))
        return d

    def update_turn(self, turn_id, *, state=None, error=None, usage=None) -> dict:
        conn = self._conn()
        with self.transaction():
            row = conn.execute("SELECT * FROM turns WHERE turn_id=?", (turn_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"turn not found: {turn_id}")
            old_state = row["state"]
            new_state = state if state is not None else old_state
            if new_state not in TURN_STATES:
                raise ValueError(f"invalid state: {new_state}")
            if old_state == "complete":
                raise ValueError("a completed turn is final and cannot be changed")
            if new_state != old_state and new_state not in TURN_TRANSITIONS[old_state]:
                raise ValueError(f"illegal turn transition: {old_state} -> {new_state}")
            finished_at = row["finished_at"]
            error_val = error if error is not None else row["error"]
            if new_state == "streaming":
                finished_at = None  # resumed or retried: not finished any more
                if error is None:
                    error_val = None
            elif new_state in ("complete", "interrupted", "failed") and finished_at is None:
                finished_at = utcnow()
            usage_json = _json_dumps(usage) if usage is not None else row["usage_json"]
            conn.execute(
                "UPDATE turns SET state=?, finished_at=?, error=?, usage_json=? WHERE turn_id=?",
                (new_state, finished_at, error_val, usage_json, turn_id),
            )
        return self.get_turn(turn_id)

    def start_turn(self, conversation_id, client_request_id, user_content, *, model=None, metadata=None) -> dict:
        conn = self._conn()
        with self.transaction():
            fingerprint = request_fingerprint(user_content)
            existing = conn.execute("SELECT * FROM turns WHERE conversation_id=? AND client_request_id=?", (conversation_id, client_request_id)).fetchone()
            if existing is not None:
                self._check_same_request(existing, fingerprint)
                turn = self._turn_dict(existing)
                msgs = conn.execute("SELECT * FROM messages WHERE turn_id=? ORDER BY sequence_number ASC", (turn["turn_id"],)).fetchall()
                user_msg = None
                assistant_msg = None
                for m in msgs:
                    md = self._message_dict(m)
                    if md["role"] == "user" and user_msg is None:
                        user_msg = md
                    elif md["role"] == "assistant" and assistant_msg is None:
                        assistant_msg = md
                return {"turn": turn, "user_message": user_msg, "assistant_message": assistant_msg, "created": False}
            self._require_open_conversation(conn, conversation_id)
            tid = uuid.uuid4().hex
            now = utcnow()
            conn.execute(
                "INSERT INTO turns(turn_id, conversation_id, client_request_id, state, started_at, request_hash) VALUES (?, ?, ?, 'streaming', ?, ?)",
                (tid, conversation_id, client_request_id, now, fingerprint),
            )
            max_seq = conn.execute("SELECT COALESCE(MAX(sequence_number),0) AS m FROM messages WHERE conversation_id=?", (conversation_id,)).fetchone()["m"]
            seq = int(max_seq) + 1
            user_mid = uuid.uuid4().hex
            user_meta = _json_dumps(metadata if metadata is not None else {})
            conn.execute(
                "INSERT INTO messages(message_id, conversation_id, sequence_number, role, content, reasoning, tool_calls_json, tool_call_id, tool_name, status, turn_id, metadata, created_at, model, usage_json) "
                "VALUES (?, ?, ?, 'user', ?, '', NULL, NULL, NULL, 'complete', ?, ?, ?, NULL, NULL)",
                (user_mid, conversation_id, seq, user_content, tid, user_meta, now),
            )
            assistant_mid = uuid.uuid4().hex
            conn.execute(
                "INSERT INTO messages(message_id, conversation_id, sequence_number, role, content, reasoning, tool_calls_json, tool_call_id, tool_name, status, turn_id, metadata, created_at, model, usage_json) "
                "VALUES (?, ?, ?, 'assistant', '', '', NULL, NULL, NULL, 'streaming', ?, '{}', ?, ?, NULL)",
                (assistant_mid, conversation_id, seq + 1, tid, now, model),
            )
            conn.execute("UPDATE conversations SET last_message_at=?, updated_at=? WHERE conversation_id=?", (now, now, conversation_id))
            return {
                "turn": self.get_turn(tid),
                "user_message": self.get_message(user_mid),
                "assistant_message": self.get_message(assistant_mid),
                "created": True,
            }

    def mark_interrupted_streams(self) -> dict:
        conn = self._conn()
        with self.transaction():
            now = utcnow()
            cur = conn.execute("UPDATE messages SET status='interrupted' WHERE status='streaming'")
            msg_count = cur.rowcount
            cur = conn.execute("UPDATE turns SET state='interrupted', finished_at=? WHERE state IN ('streaming','pending')", (now,))
            turn_count = cur.rowcount
        return {"messages": int(msg_count), "turns": int(turn_count)}

    # ---------- search ----------

    def search_messages(self, query, *, limit=20, offset=0, conversation_id=None, include_archived=True, raw=False) -> list:
        conn = self._conn()
        if raw:
            match_query = query
        else:
            tokens = [t for t in query.split() if t.strip()]
            if not tokens:
                return []
            safe = []
            for t in tokens:
                safe.append('"' + t.replace('"', '""') + '"')
            match_query = " ".join(safe)
        where = ["m.conversation_id = c.conversation_id"]
        params = []
        if conversation_id is not None:
            where.append("m.conversation_id = ?")
            params.append(conversation_id)
        if not include_archived:
            where.append("c.archived = 0")
        sql = (
            "SELECT m.message_id, m.conversation_id, c.title AS conversation_title, m.sequence_number, m.role, "
            "snippet(messages_fts, 0, '[', ']', '...', 12) AS snippet, bm25(messages_fts) AS rank, m.created_at "
            "FROM messages_fts f "
            "JOIN messages m ON m.rid = f.rowid "
            "JOIN conversations c ON c.conversation_id = m.conversation_id "
            "WHERE messages_fts MATCH ? AND " + " AND ".join(where) + " "
            "ORDER BY rank ASC, m.created_at DESC, m.rid DESC "
            "LIMIT ? OFFSET ?"
        )
        params.insert(0, match_query)
        params.extend([int(limit), int(offset)])
        rows = conn.execute(sql, params).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["rank"] = float(d["rank"]) if d["rank"] is not None else None
            out.append(d)
        return out

    # ---------- attachments ----------

    def add_attachment(self, message_id, sha256, mime_type, filename, size, storage_path, attachment_id=None) -> dict:
        if len(sha256) != 64:
            raise ValueError("sha256 must be 64 hex chars")
        if size < 0:
            raise ValueError("size must be >= 0")
        conn = self._conn()
        with self.transaction():
            row = conn.execute("SELECT message_id FROM messages WHERE message_id=?", (message_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"message not found: {message_id}")
            aid = attachment_id or uuid.uuid4().hex
            now = utcnow()
            conn.execute(
                "INSERT INTO attachments(attachment_id, message_id, sha256, mime_type, filename, size, storage_path, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (aid, message_id, sha256, mime_type, filename, int(size), storage_path, now),
            )
        return self.get_attachment(aid)

    def get_attachment(self, attachment_id) -> dict:
        conn = self._conn()
        row = conn.execute("SELECT * FROM attachments WHERE attachment_id=?", (attachment_id,)).fetchone()
        if row is None:
            raise NotFoundError(f"attachment not found: {attachment_id}")
        return dict(row)

    def get_attachments(self, message_id) -> list:
        conn = self._conn()
        rows = conn.execute("SELECT * FROM attachments WHERE message_id=? ORDER BY created_at ASC", (message_id,)).fetchall()
        return [dict(r) for r in rows]

    # ---------- summaries ----------

    def add_summary(self, conversation_id, covers_seq_from, covers_seq_to, content, *, token_count=None, active=True, metadata=None) -> dict:
        if covers_seq_from < 1 or covers_seq_to < covers_seq_from:
            raise ValueError("invalid covers range")
        conn = self._conn()
        with self.transaction():
            row = conn.execute("SELECT conversation_id FROM conversations WHERE conversation_id=?", (conversation_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"conversation not found: {conversation_id}")
            max_seq = conn.execute("SELECT COALESCE(MAX(sequence_number),0) AS m FROM messages WHERE conversation_id=?", (conversation_id,)).fetchone()["m"]
            if covers_seq_to > int(max_seq):
                raise ValueError("covers_seq_to exceeds current max sequence")
            sid = uuid.uuid4().hex
            now = utcnow()
            metadata_json = _json_dumps(metadata if metadata is not None else {})
            conn.execute(
                "INSERT INTO summaries(summary_id, conversation_id, covers_seq_from, covers_seq_to, content, token_count, active, created_at, metadata) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (sid, conversation_id, int(covers_seq_from), int(covers_seq_to), content, token_count, 1 if active else 0, now, metadata_json),
            )
        return self.get_summary(sid)

    def get_summary(self, summary_id) -> dict:
        conn = self._conn()
        row = conn.execute("SELECT * FROM summaries WHERE summary_id=?", (summary_id,)).fetchone()
        if row is None:
            raise NotFoundError(f"summary not found: {summary_id}")
        return self._summary_dict(row)

    def _summary_dict(self, row) -> dict:
        d = dict(row)
        d["metadata"] = _json_loads(d.pop("metadata"))
        d["active"] = bool(d["active"])
        return d

    def list_summaries(self, conversation_id, *, active_only=False) -> list:
        conn = self._conn()
        where = ["conversation_id=?"]
        params = [conversation_id]
        if active_only:
            where.append("active=1")
        rows = conn.execute("SELECT * FROM summaries WHERE " + " AND ".join(where) + " ORDER BY covers_seq_from ASC, created_at ASC", params).fetchall()
        return [self._summary_dict(r) for r in rows]

    def set_summary_active(self, summary_id, active) -> dict:
        conn = self._conn()
        cur = conn.execute("UPDATE summaries SET active=? WHERE summary_id=?", (1 if active else 0, summary_id))
        if cur.rowcount == 0:
            raise NotFoundError(f"summary not found: {summary_id}")
        return self.get_summary(summary_id)

    # ---------- integrity / stats ----------

    def integrity_check(self, full=True) -> list:
        conn = self._conn()
        pragma = "integrity_check" if full else "quick_check"
        rows = conn.execute(f"PRAGMA {pragma}").fetchall()
        return [str(r[0]) for r in rows]

    def foreign_key_check(self) -> list:
        conn = self._conn()
        rows = conn.execute("PRAGMA foreign_key_check").fetchall()
        return [dict(r) for r in rows]

    def schema_version(self) -> int:
        conn = self._conn()
        return migrations.current_version(conn)

    def journal_mode(self) -> str:
        conn = self._conn()
        return str(conn.execute("PRAGMA journal_mode").fetchone()[0])

    def stats(self) -> dict:
        conn = self._conn()
        counts = {}
        for table in ("conversations", "turns", "messages", "attachments", "summaries"):
            counts[table] = int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
        db_id = None
        row = conn.execute("SELECT value FROM app_meta WHERE key='db_id'").fetchone()
        if row is not None:
            db_id = row["value"]
        file_size = self.path.stat().st_size if self.path.exists() else 0
        wal_path = Path(str(self.path) + "-wal")
        wal_size = wal_path.stat().st_size if wal_path.exists() else 0
        return {
            "counts": counts,
            "schema_version": self.schema_version(),
            "db_id": db_id,
            "file_size": file_size,
            "wal_size": wal_size,
        }

    def fts_integrity(self) -> list:
        """Problems reported by FTS5's own integrity-check (compares the index with the messages table). [] = healthy."""
        import backup
        return backup.fts_integrity_problems(self._conn())

    def rebuild_fts(self) -> dict:
        """Rebuild the search index from the messages table. Derived data only: messages are never touched."""
        conn = self._conn()
        with self.transaction():
            conn.execute("INSERT INTO messages_fts(messages_fts) VALUES('rebuild')")
        problems = self.fts_integrity()
        if problems:
            raise ChatDBError(f"search index still inconsistent after rebuild: {problems}")
        return {"messages_indexed": int(conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0])}

    def checkpoint(self, mode="PASSIVE"):
        if not isinstance(mode, str) or mode.upper() not in CHECKPOINT_MODES:
            raise ValueError(f"invalid checkpoint mode {mode!r}; allowed: {', '.join(CHECKPOINT_MODES)}")
        mode = mode.upper()
        conn = self._conn()
        rows = conn.execute(f"PRAGMA wal_checkpoint({mode})").fetchall()
        return [dict(r) for r in rows] if rows else []


class _Transaction:
    def __init__(self, db: ChatDB):
        self.db = db
        self.conn = db._conn()
        self.depth = getattr(self.db._local, "tx_depth", 0)
        self.is_outer = self.depth == 0
        self.savepoint = None

    def __enter__(self):
        if self.is_outer:
            self.conn.execute("BEGIN IMMEDIATE")
            self.db._local.tx_depth = 1
        else:
            self.savepoint = f"sp_{self.depth}_{id(self)}"
            self.conn.execute(f"SAVEPOINT {self.savepoint}")
            self.db._local.tx_depth = self.depth + 1
        return self.conn

    def _rollback_quietly(self) -> None:
        """Roll back after a failure so the connection is usable again; drop the connection if even that fails."""
        try:
            self.conn.execute("ROLLBACK")
        except sqlite3.Error:
            if self.conn.in_transaction:
                # cannot get out of the transaction: never hand this connection out again
                self.db._local.conn = None
                self.db._discard(self.conn)

    def __exit__(self, exc_type, exc, tb):
        if self.is_outer:
            self.db._local.tx_depth = 0
            if exc_type is None:
                try:
                    self.conn.execute("COMMIT")
                except BaseException:
                    # COMMIT can fail (deferred foreign-key violation, disk full, busy). SQLite then keeps the
                    # transaction OPEN, which would poison every later write on this connection.
                    self._rollback_quietly()
                    raise
            else:
                self._rollback_quietly()
        else:
            self.db._local.tx_depth = self.depth
            if exc_type is None:
                try:
                    self.conn.execute(f"RELEASE SAVEPOINT {self.savepoint}")
                except BaseException:
                    try:
                        self.conn.execute(f"ROLLBACK TO SAVEPOINT {self.savepoint}")
                        self.conn.execute(f"RELEASE SAVEPOINT {self.savepoint}")
                    except sqlite3.Error:
                        pass
                    raise
            else:
                try:
                    self.conn.execute(f"ROLLBACK TO SAVEPOINT {self.savepoint}")
                    self.conn.execute(f"RELEASE SAVEPOINT {self.savepoint}")
                except sqlite3.Error:
                    pass
        return False
