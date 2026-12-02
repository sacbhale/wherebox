-- AI agents (MCP clients) registered through OAuth dynamic client registration (RFC 7591).
-- ``info`` is the client's registration as JSON; tokens are rows in ``sessions``.
CREATE TABLE oauth_clients (
    client_id TEXT PRIMARY KEY,
    info TEXT NOT NULL,
    created_at TEXT NOT NULL
);
