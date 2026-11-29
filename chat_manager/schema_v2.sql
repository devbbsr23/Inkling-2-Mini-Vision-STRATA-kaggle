-- Migration 2 (Phase 2.1 corrective maintenance). Applied on top of schema.sql (migration 1), which is never edited.
-- Statements are split with sqlite3.complete_statement, so comments must not contain semicolons.

-- A. attachments: v1 declared "attachment_id TEXT PK" (a type name, not a key). Rebuild with a real primary key.
-- Existing rows are all kept. A NULL or repeated attachment_id gets a fresh random id, the first holder of an id keeps it.
CREATE TABLE attachments_v2 (
    attachment_id TEXT NOT NULL PRIMARY KEY,
    message_id TEXT NOT NULL REFERENCES messages(message_id) ON DELETE RESTRICT,
    sha256 TEXT NOT NULL CHECK (length(sha256) = 64),
    mime_type TEXT NOT NULL,
    filename TEXT NOT NULL,
    size INTEGER NOT NULL CHECK (size >= 0),
    storage_path TEXT NOT NULL,
    created_at TEXT NOT NULL
);

INSERT INTO attachments_v2 (attachment_id, message_id, sha256, mime_type, filename, size, storage_path, created_at)
SELECT
    CASE
        WHEN attachment_id IS NULL
          OR rowid NOT IN (SELECT min(rowid) FROM attachments WHERE attachment_id IS NOT NULL GROUP BY attachment_id)
        THEN lower(hex(randomblob(16)))
        ELSE attachment_id
    END,
    message_id, sha256, mime_type, filename, size, storage_path, created_at
FROM attachments
ORDER BY rowid;

DROP TABLE attachments;

ALTER TABLE attachments_v2 RENAME TO attachments;

CREATE INDEX idx_attachments_message_id ON attachments (message_id);
CREATE INDEX idx_attachments_sha256 ON attachments (sha256);

-- G1. fingerprint of the request that created a turn (sha256 of the user content), used to detect a reused request id with different content.
ALTER TABLE turns ADD COLUMN request_hash TEXT;

-- G2. once a message is complete, EVERY column is frozen (v1 left tool metadata, turn id, timestamps, model, usage and metadata open).
DROP TRIGGER messages_complete_immutable;

CREATE TRIGGER messages_complete_immutable BEFORE UPDATE ON messages
WHEN OLD.status = 'complete' AND (
    NEW.rid IS NOT OLD.rid
    OR NEW.message_id IS NOT OLD.message_id
    OR NEW.conversation_id IS NOT OLD.conversation_id
    OR NEW.sequence_number IS NOT OLD.sequence_number
    OR NEW.role IS NOT OLD.role
    OR NEW.content IS NOT OLD.content
    OR NEW.reasoning IS NOT OLD.reasoning
    OR NEW.tool_calls_json IS NOT OLD.tool_calls_json
    OR NEW.tool_call_id IS NOT OLD.tool_call_id
    OR NEW.tool_name IS NOT OLD.tool_name
    OR NEW.status IS NOT OLD.status
    OR NEW.turn_id IS NOT OLD.turn_id
    OR NEW.metadata IS NOT OLD.metadata
    OR NEW.created_at IS NOT OLD.created_at
    OR NEW.model IS NOT OLD.model
    OR NEW.usage_json IS NOT OLD.usage_json
) BEGIN
    SELECT RAISE(ABORT, 'complete messages are immutable');
END;

-- G3. a completed turn is final, it cannot return to streaming and nothing about it can change.
CREATE TRIGGER turns_complete_immutable BEFORE UPDATE ON turns
WHEN OLD.state = 'complete' AND (
    NEW.turn_id IS NOT OLD.turn_id
    OR NEW.conversation_id IS NOT OLD.conversation_id
    OR NEW.client_request_id IS NOT OLD.client_request_id
    OR NEW.state IS NOT OLD.state
    OR NEW.started_at IS NOT OLD.started_at
    OR NEW.finished_at IS NOT OLD.finished_at
    OR NEW.error IS NOT OLD.error
    OR NEW.usage_json IS NOT OLD.usage_json
    OR NEW.request_hash IS NOT OLD.request_hash
) BEGIN
    SELECT RAISE(ABORT, 'complete turns are immutable');
END;

CREATE TRIGGER turns_request_hash_immutable BEFORE UPDATE OF request_hash ON turns
WHEN OLD.request_hash IS NOT NULL AND NEW.request_hash IS NOT OLD.request_hash BEGIN
    SELECT RAISE(ABORT, 'request_hash is immutable once set');
END;

-- G4. an archived conversation accepts no new messages or turns until it is explicitly unarchived.
CREATE TRIGGER messages_reject_archived BEFORE INSERT ON messages
WHEN (SELECT archived FROM conversations WHERE conversation_id = NEW.conversation_id) = 1 BEGIN
    SELECT RAISE(ABORT, 'conversation is archived');
END;

CREATE TRIGGER turns_reject_archived BEFORE INSERT ON turns
WHEN (SELECT archived FROM conversations WHERE conversation_id = NEW.conversation_id) = 1 BEGIN
    SELECT RAISE(ABORT, 'conversation is archived');
END;
