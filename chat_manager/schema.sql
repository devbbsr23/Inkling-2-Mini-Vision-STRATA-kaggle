CREATE TABLE app_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE conversations (
    conversation_id TEXT PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    system_prompt TEXT NOT NULL DEFAULT '',
    settings_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(settings_json)),
    metadata TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(metadata)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_message_at TEXT NOT NULL,
    pinned INTEGER NOT NULL DEFAULT 0 CHECK (pinned IN (0,1)),
    archived INTEGER NOT NULL DEFAULT 0 CHECK (archived IN (0,1))
);

CREATE INDEX idx_conversations_activity ON conversations (archived, pinned DESC, last_message_at DESC);

CREATE TABLE turns (
    turn_id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL REFERENCES conversations(conversation_id) ON DELETE RESTRICT,
    client_request_id TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending','streaming','complete','interrupted','failed')),
    started_at TEXT NOT NULL,
    finished_at TEXT,
    error TEXT,
    usage_json TEXT CHECK (usage_json IS NULL OR json_valid(usage_json)),
    UNIQUE (conversation_id, client_request_id)
);

CREATE INDEX idx_turns_conversation_started ON turns (conversation_id, started_at);

CREATE TABLE messages (
    rid INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id TEXT NOT NULL UNIQUE,
    conversation_id TEXT NOT NULL REFERENCES conversations(conversation_id) ON DELETE RESTRICT,
    sequence_number INTEGER NOT NULL CHECK (sequence_number >= 1),
    role TEXT NOT NULL CHECK (role IN ('system','user','assistant','tool')),
    content TEXT NOT NULL DEFAULT '',
    reasoning TEXT NOT NULL DEFAULT '',
    tool_calls_json TEXT CHECK (tool_calls_json IS NULL OR json_valid(tool_calls_json)),
    tool_call_id TEXT,
    tool_name TEXT,
    status TEXT NOT NULL DEFAULT 'complete' CHECK (status IN ('complete','streaming','interrupted','failed')),
    turn_id TEXT REFERENCES turns(turn_id) ON DELETE RESTRICT,
    metadata TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(metadata)),
    created_at TEXT NOT NULL,
    model TEXT,
    usage_json TEXT CHECK (usage_json IS NULL OR json_valid(usage_json)),
    UNIQUE (conversation_id, sequence_number)
);

CREATE INDEX idx_messages_turn_id ON messages (turn_id);
CREATE INDEX idx_messages_conversation_status ON messages (conversation_id, status);

CREATE TABLE attachments (
    attachment_id TEXT PK,
    message_id TEXT NOT NULL REFERENCES messages(message_id) ON DELETE RESTRICT,
    sha256 TEXT NOT NULL CHECK (length(sha256) = 64),
    mime_type TEXT NOT NULL,
    filename TEXT NOT NULL,
    size INTEGER NOT NULL CHECK (size >= 0),
    storage_path TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX idx_attachments_message_id ON attachments (message_id);
CREATE INDEX idx_attachments_sha256 ON attachments (sha256);

CREATE TABLE summaries (
    summary_id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL REFERENCES conversations(conversation_id) ON DELETE RESTRICT,
    covers_seq_from INTEGER NOT NULL,
    covers_seq_to INTEGER NOT NULL,
    content TEXT NOT NULL,
    token_count INTEGER,
    active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0,1)),
    created_at TEXT NOT NULL,
    metadata TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(metadata)),
    CHECK (covers_seq_from >= 1 AND covers_seq_to >= covers_seq_from)
);

CREATE INDEX idx_summaries_conversation_active ON summaries (conversation_id, active);

CREATE VIRTUAL TABLE messages_fts USING fts5(
    content,
    reasoning,
    content='messages',
    content_rowid='rid',
    tokenize='unicode61 remove_diacritics 2'
);

CREATE TRIGGER messages_ai AFTER INSERT ON messages BEGIN
    INSERT INTO messages_fts(rowid, content, reasoning)
    VALUES (new.rid, new.content, new.reasoning);
END;

CREATE TRIGGER messages_au AFTER UPDATE OF content, reasoning ON messages BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, content, reasoning)
    VALUES ('delete', old.rid, old.content, old.reasoning);
    INSERT INTO messages_fts(rowid, content, reasoning)
    VALUES (new.rid, new.content, new.reasoning);
END;

CREATE TRIGGER messages_ad AFTER DELETE ON messages BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, content, reasoning)
    VALUES ('delete', old.rid, old.content, old.reasoning);
END;

CREATE TRIGGER messages_no_delete BEFORE DELETE ON messages BEGIN
    SELECT RAISE(ABORT, 'messages are permanent');
END;

CREATE TRIGGER messages_complete_immutable BEFORE UPDATE ON messages
WHEN OLD.status = 'complete' AND (
    NEW.content IS NOT OLD.content
    OR NEW.reasoning IS NOT OLD.reasoning
    OR NEW.role IS NOT OLD.role
    OR NEW.sequence_number IS NOT OLD.sequence_number
    OR NEW.conversation_id IS NOT OLD.conversation_id
    OR NEW.status IS NOT OLD.status
    OR NEW.tool_calls_json IS NOT OLD.tool_calls_json
    OR NEW.message_id IS NOT OLD.message_id
) BEGIN
    SELECT RAISE(ABORT, 'complete messages are immutable');
END;

CREATE TRIGGER messages_seq_immutable BEFORE UPDATE OF sequence_number, conversation_id, message_id ON messages BEGIN
    SELECT RAISE(ABORT, 'message identity and sequence are immutable');
END;
