"""ui_store.py - maps STRATA-UI chat records onto the Phase 2.1 SQLite database (Stage 1 of the STRATA UI integration).

The STRATA web UI keeps a chat as ONE record {id, title, time, messages[...]} and saves the whole record on every change.
Windows SQLite is the only authority, and its rules are permanent-originals + sequence order, so a save is translated into
row operations on the EXISTING db.ChatDB API (no SQL here, no schema change, no second database):

* a new chat id            -> a new conversation (revision 1) and one row per message;
* the same chat saved again -> nothing is added twice (a message is the same when its canonical form is the same);
* new messages at the end   -> only those are appended;
* a shorter list that is a prefix of the stored one (the UI's "rewind: hide the rest") -> nothing is deleted, only the view
  length in the conversation metadata changes, and saving the full list again (Undo) restores the view;
* an edited / regenerated / rewound-then-continued chat (the lists diverge) -> the stored conversation is NEVER changed:
  a linked REVISION conversation is created that copies the common prefix and appends the new messages. The UI keeps its
  one chat id and always sees the latest revision; the original stays complete in the database, with the other revisions;
* "delete" in the UI -> archive (all revisions); a later save of that chat id un-archives it (the UI's Undo);
* everything the UI knows about a message that has no column (tool traces, thinking time, token meta, stopped / error
  flags, image previews, file names, timestamps, any future field) goes losslessly into the message metadata.

A conversation made by the Phase 3 / 4 chat page (a 32-hex id, no UI metadata) is shown in the STRATA UI as a chat with the
same id and can be continued from there; nothing about it is rewritten.
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
from datetime import datetime
from typing import Optional

import db as dbmod

CHAT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
MAX_MESSAGES = 20000
MAX_TEXT_CHARS = 4_000_000
MAX_EXTRA_BYTES = 6_000_000      # JSON size of the non-column fields of one message
MAX_TITLE_CHARS = 300
UI_ROLES = ("user", "assistant")
_COLUMN_KEYS = ("role", "text", "reasoning")
META_KEY = "strata_ui_chat"      # in conversations.metadata
MSG_KEY = "strata_ui"            # in messages.metadata


class UiStoreError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code = status, code


# ---------------------------------------------------------------- pure mapping helpers
def conv_id(chat_id: str, rev: int) -> str:
    """Deterministic 32-hex conversation id (so the Phase 3 page, whose routes accept hex ids only, can read these too)."""
    return hashlib.sha256(f"strata-ui:{chat_id}:{rev}".encode("utf-8")).hexdigest()[:32]


def _ms(iso: Optional[str]) -> int:
    try:
        return int(datetime.fromisoformat((iso or "").replace("Z", "+00:00")).timestamp() * 1000)
    except ValueError:
        return 0


def canon(m: dict) -> str:
    """Canonical form used to decide whether two messages are the same. Missing and empty text / reasoning are equal."""
    d = {k: v for k, v in m.items() if k not in _COLUMN_KEYS}
    d["role"], d["text"] = m.get("role"), m.get("text") or ""
    if m.get("reasoning"):
        d["reasoning"] = m["reasoning"]
    return json.dumps(d, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _status_of(m: dict) -> str:
    if m.get("error"):
        return "failed"
    if m.get("stopped") or m.get("interrupted"):
        return "interrupted"
    return "complete"


def _validate_message(m, i: int) -> dict:
    if not isinstance(m, dict):
        raise UiStoreError(400, "bad_message", f"message {i} is not an object")
    if m.get("role") not in UI_ROLES:
        raise UiStoreError(400, "bad_message", f"message {i}: role must be 'user' or 'assistant'")
    for k in ("text", "reasoning"):
        v = m.get(k, "")
        if v is None:
            v = ""
        if not isinstance(v, str):
            raise UiStoreError(400, "bad_message", f"message {i}: {k} must be a string")
        if len(v) > MAX_TEXT_CHARS:
            raise UiStoreError(400, "too_large", f"message {i}: {k} is too long")
    extra = {k: v for k, v in m.items() if k not in _COLUMN_KEYS}
    if len(json.dumps(extra, ensure_ascii=False)) > MAX_EXTRA_BYTES:
        raise UiStoreError(400, "too_large", f"message {i}: attached data is too large")
    return m


def _to_columns(m: dict) -> tuple:
    extra = {k: v for k, v in m.items() if k not in _COLUMN_KEYS}
    return (m["role"], m.get("text") or "", m.get("reasoning") or "", _status_of(m), {MSG_KEY: extra})


class UiStore:
    def __init__(self, database: dbmod.ChatDB):
        self.db = database
        self._locks: dict = {}
        self._locks_guard = threading.Lock()

    # ------------------------------------------------------------ plumbing
    def _lock(self, chat_id: str) -> threading.Lock:
        with self._locks_guard:
            return self._locks.setdefault(chat_id, threading.Lock())

    @staticmethod
    def _check_id(chat_id) -> str:
        if not isinstance(chat_id, str) or not CHAT_ID_RE.match(chat_id):
            raise UiStoreError(400, "bad_chat_id", "chat id must be 1-64 letters, digits, '-' or '_'")
        return chat_id

    def _get(self, cid: str) -> Optional[dict]:
        try:
            return self.db.get_conversation(cid)
        except dbmod.NotFoundError:
            return None

    def _chain(self, chat_id: str) -> list:
        """[(rev, conversation)] for one chat, oldest first. Empty when the chat is unknown."""
        base = self._get(conv_id(chat_id, 1)) or self._get(chat_id)
        if base is None:
            return []
        out, rev = [(1, base)], 2
        while True:
            c = self._get(conv_id(chat_id, rev))
            if c is None:
                return out
            out.append((rev, c))
            rev += 1

    def _row_to_ui(self, row: dict) -> dict:
        extra = (row.get("metadata") or {}).get(MSG_KEY)
        m = {"role": row["role"], "text": row["content"]}
        if row["reasoning"]:
            m["reasoning"] = row["reasoning"]
        if extra is not None:
            m.update(extra)
            return m
        # a message written by the Phase 3 / 4 chat page (no UI metadata): a faithful, deterministic UI form
        m["time"] = _ms(row["created_at"])
        if row["status"] == "failed":
            err = ""
            if row.get("turn_id"):
                try:
                    err = self.db.get_turn(row["turn_id"]).get("error") or ""
                except dbmod.NotFoundError:
                    pass
            m["error"] = err or "The request failed."
        elif row["status"] in ("interrupted", "streaming"):
            m["stopped"] = True
        return m

    def _stored(self, conv: dict) -> list:
        return self.db.get_messages(conv["conversation_id"])

    def _meta(self, conv: dict) -> dict:
        return dict((conv.get("metadata") or {}).get(META_KEY) or {})

    def _title_of(self, conv: dict) -> str:
        t = self._meta(conv).get("ui_title")
        if t is not None:                       # the UI's own title, even when it is intentionally empty
            return t
        return re.sub(r" \(revision \d+\)$", "", conv["title"] or "")

    def _record(self, chat_id: str, rev: int, conv: dict, rows: Optional[list] = None) -> dict:
        rows = self._stored(conv) if rows is None else rows
        meta = self._meta(conv)
        view = meta.get("view_len")
        msgs = [self._row_to_ui(r) for r in rows]
        if isinstance(view, int) and 0 <= view < len(msgs):
            msgs = msgs[:view]
        rec = dict(meta.get("fields") or {})
        rec.update({"id": chat_id, "title": self._title_of(conv),
                    "time": meta.get("time") or _ms(conv.get("last_message_at")), "messages": msgs})
        return rec

    def _info(self, chat_id: str, chain: list) -> dict:
        rev, conv = chain[-1]
        return {"rev": rev, "revisions": len(chain), "conversation_id": conv["conversation_id"], "archived": bool(conv["archived"]),
                "hidden_after": (self._meta(conv).get("view_len"))}

    # ------------------------------------------------------------ reads
    def list_chats(self, archived: bool = False) -> dict:
        """All chats (latest revision of each), newest first: {"chats": [record...], "info": {chat_id: {...}}}."""
        groups: dict = {}
        for c in self.db.list_conversations(include_archived=True, pinned_first=False, limit=100000):
            m = (c.get("metadata") or {}).get(META_KEY) or {}
            chat_id = m.get("chat_id") or c["conversation_id"]
            groups.setdefault(chat_id, []).append((int(m.get("rev") or 1), c))
        chats, info = [], {}
        for chat_id, items in groups.items():
            items.sort(key=lambda t: t[0])
            if bool(items[-1][1]["archived"]) != bool(archived):
                continue
            rev, conv = items[-1]
            chats.append(self._record(chat_id, rev, conv))
            info[chat_id] = {"rev": rev, "revisions": len(items), "conversation_id": conv["conversation_id"],
                             "archived": bool(conv["archived"]), "hidden_after": self._meta(conv).get("view_len")}
        chats.sort(key=lambda r: r.get("time") or 0, reverse=True)
        return {"chats": chats, "info": {r["id"]: info[r["id"]] for r in chats}}

    def get_chat(self, chat_id: str) -> dict:
        self._check_id(chat_id)
        chain = self._chain(chat_id)
        if not chain:
            raise UiStoreError(404, "not_found", "chat not found")
        rev, conv = chain[-1]
        return {"chat": self._record(chat_id, rev, conv), "info": self._info(chat_id, chain)}

    def revisions(self, chat_id: str) -> dict:
        self._check_id(chat_id)
        chain = self._chain(chat_id)
        if not chain:
            raise UiStoreError(404, "not_found", "chat not found")
        out = []
        for rev, conv in chain:
            out.append({"rev": rev, "conversation_id": conv["conversation_id"], "title": conv["title"], "created_at": conv["created_at"],
                        "message_count": len(self._stored(conv)), "archived": bool(conv["archived"]), "latest": rev == chain[-1][0],
                        "supersedes": self._meta(conv).get("supersedes"), "diverged_at": self._meta(conv).get("diverged_at")})
        return {"chat_id": chat_id, "revisions": out}

    def search(self, query: str, limit: int = 30) -> dict:
        hits = self.db.search_messages(query, limit=limit)
        out, cache = [], {}
        for h in hits:
            cid = h["conversation_id"]
            if cid not in cache:
                conv = self._get(cid)
                m = self._meta(conv) if conv else {}
                chat_id = m.get("chat_id") or cid
                chain = self._chain(chat_id)
                cache[cid] = (chat_id, int(m.get("rev") or 1), chain[-1][0] if chain else 1, (conv or {}).get("archived"))
            chat_id, rev, latest, arch = cache[cid]
            out.append({"chat_id": chat_id, "title": re.sub(r" \(revision \d+\)$", "", h["conversation_title"] or ""), "snippet": h["snippet"],
                        "sequence": h["sequence_number"], "role": h["role"], "revision": rev, "latest_revision": rev == latest, "archived": bool(arch)})
        return {"results": out}

    # ------------------------------------------------------------ writes
    def save_chat(self, chat_id: str, chat: dict) -> dict:
        """Idempotent 'put' of a whole UI chat record. Never modifies or deletes a stored message."""
        self._check_id(chat_id)
        if not isinstance(chat, dict):
            raise UiStoreError(400, "bad_request", "chat must be an object")
        if chat.get("id") not in (None, chat_id):
            raise UiStoreError(400, "bad_request", "chat.id does not match the URL")
        msgs = chat.get("messages")
        if not isinstance(msgs, list) or len(msgs) > MAX_MESSAGES:
            raise UiStoreError(400, "bad_request", "messages must be a list")
        title = chat.get("title") or ""
        if not isinstance(title, str) or len(title) > MAX_TITLE_CHARS:
            raise UiStoreError(400, "bad_request", f"title must be a string of at most {MAX_TITLE_CHARS} characters")
        t = chat.get("time")
        if t is not None and (not isinstance(t, (int, float)) or isinstance(t, bool)):
            raise UiStoreError(400, "bad_request", "time must be a number")
        incoming = [_validate_message(m, i) for i, m in enumerate(msgs)]
        fields = {k: v for k, v in chat.items() if k not in ("messages", "id", "title", "time")}
        if len(json.dumps(fields, ensure_ascii=False)) > 200_000:
            raise UiStoreError(400, "too_large", "chat fields are too large")

        with self._lock(chat_id):
            try:
                with self.db.transaction():
                    return self._save_locked(chat_id, title, t, fields, incoming)
            except dbmod.ArchivedConversationError as exc:     # should not happen (we unarchive first); never lose the reason
                raise UiStoreError(409, "archived", str(exc)) from exc

    def _first_line_title(self, incoming: list) -> str:
        for m in incoming:
            if m["role"] == "user" and (m.get("text") or "").strip():
                return (m["text"].strip().splitlines()[0])[:60] or "New chat"
        return "New chat"

    def _db_title(self, title: str, incoming: list, rev: int) -> str:
        base = title.strip() or self._first_line_title(incoming)
        return base if rev == 1 else f"{base} (revision {rev})"

    def _meta_for(self, chat_id, rev, title, t, fields, view_len, extra=None) -> dict:
        m = {"chat_id": chat_id, "rev": rev, "ui_title": title, "time": t, "fields": fields, "view_len": view_len, "origin": "strata_ui"}
        m.update(extra or {})
        return m

    def _append_all(self, cid: str, items: list) -> int:
        for m in items:
            role, text, reasoning, status, md = _to_columns(m)
            self.db.append_message(cid, role, text, reasoning=reasoning, status=status, metadata=md)
        return len(items)

    def _save_locked(self, chat_id, title, t, fields, incoming) -> dict:
        now_ms = t if t is not None else None
        chain = self._chain(chat_id)
        if not chain:                                                     # ---- new chat
            cid = conv_id(chat_id, 1)
            self.db.create_conversation(title=self._db_title(title, incoming, 1), conversation_id=cid,
                                        metadata={META_KEY: self._meta_for(chat_id, 1, title, now_ms, fields, None)})
            n = self._append_all(cid, incoming)
            return {"chat_id": chat_id, "rev": 1, "revision_created": False, "created": True, "appended": n, "unchanged": 0,
                    "hidden_after": None, "conversation_id": cid}

        rev, conv = chain[-1]
        cid = conv["conversation_id"]
        unarchived = False
        if conv["archived"]:                                              # the UI's Undo after a delete saves the chat again
            for _r, c in chain:
                self.db.set_archived(c["conversation_id"], False)
            unarchived = True
        rows = self._stored(conv)
        stored = [self._row_to_ui(r) for r in rows]
        stored_c = [canon(m) for m in stored]
        inc_c = [canon(m) for m in incoming]
        p = 0
        while p < len(incoming) and p < len(stored) and inc_c[p] == stored_c[p]:
            p += 1

        report = {"chat_id": chat_id, "revision_created": False, "created": False, "unarchived": unarchived, "conversation_id": cid, "rev": rev}
        old_meta = self._meta(conv)

        if p == len(incoming):                                            # equal, or a shorter prefix: hide-only, nothing deleted
            view = None if len(incoming) == len(stored) else len(incoming)
            report.update(appended=0, unchanged=len(incoming), hidden_after=view)
            target_cid, target_rev = cid, rev
        elif p == len(stored):                                            # pure extension: append the new tail
            n = self._append_all(cid, incoming[p:])
            report.update(appended=n, unchanged=p, hidden_after=None)
            target_cid, target_rev = cid, rev
        else:                                                             # divergence inside stored history -> linked revision
            new_rev = rev + 1
            target_cid = conv_id(chat_id, new_rev)
            self.db.create_conversation(title=self._db_title(title, incoming, new_rev), conversation_id=target_cid,
                                        system_prompt=conv.get("system_prompt") or "", settings=conv.get("settings") or {},
                                        metadata={META_KEY: self._meta_for(chat_id, new_rev, title, now_ms, fields, None,
                                                                          {"supersedes": cid, "diverged_at": p})})
            for r in rows[:p]:                                            # copy the common prefix (originals stay where they are)
                md = dict(r.get("metadata") or {})
                md["copied_from"] = r["message_id"]
                status = "interrupted" if r["status"] == "streaming" else r["status"]
                self.db.append_message(target_cid, r["role"], r["content"], reasoning=r["reasoning"], tool_calls=r.get("tool_calls"),
                                       tool_call_id=r.get("tool_call_id"), tool_name=r.get("tool_name"), status=status, metadata=md,
                                       model=r.get("model"), usage=r.get("usage"))
            n = self._append_all(target_cid, incoming[p:])
            report.update(revision_created=True, rev=new_rev, conversation_id=target_cid, appended=n, unchanged=0, copied=p,
                          diverged_at=p, hidden_after=None)
            target_rev = new_rev
            conv = self._get(target_cid)

        # conversation-level state (title, time, extra fields, view length) - metadata/title only, never messages
        meta = self._meta(conv if report["revision_created"] else conv)
        if not report["revision_created"]:
            meta = dict(old_meta)
            meta.update(chat_id=chat_id, rev=target_rev, ui_title=title, fields=fields, view_len=report["hidden_after"], origin=meta.get("origin") or "strata_ui")
            if t is not None:
                meta["time"] = t
            md_all = dict(conv.get("metadata") or {})
            md_all[META_KEY] = meta
            if md_all != (conv.get("metadata") or {}):
                self.db.update_conversation(target_cid, metadata=md_all)
            new_title = self._db_title(title, incoming, target_rev)
            if title.strip() and conv["title"] != new_title:
                self.db.rename_conversation(target_cid, new_title)
            elif not title.strip() and conv["title"] == self._db_title("", [], target_rev) and new_title != conv["title"]:
                self.db.rename_conversation(target_cid, new_title)       # still the "New chat" placeholder: use the first line now that there is one
        report["title"] = title
        return report

    def archive(self, chat_id: str, archived: bool) -> dict:
        """The UI's delete (archived=True) and its Undo (False). Applies to every revision; nothing is deleted."""
        self._check_id(chat_id)
        with self._lock(chat_id):
            chain = self._chain(chat_id)
            if not chain:
                raise UiStoreError(404, "not_found", "chat not found")
            with self.db.transaction():
                for _r, c in chain:
                    self.db.set_archived(c["conversation_id"], bool(archived))
            return {"chat_id": chat_id, "archived": bool(archived), "revisions": len(chain)}
