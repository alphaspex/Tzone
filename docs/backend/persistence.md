# Persistence: SQLite registry and Hugging Face Bucket snapshots

This subsystem consisted of two separate storage paths: db.py for server-side MCP metadata and OAuth state, and bucket_store.py for the browser UI's SQLite database file.

## db.py: server-side registry

TzoneDatabase used Python's sqlite3 module and defaulted to /tmp/loopiter.sqlite3 (overridable with SQLITE_DB_PATH). Its reported mode was sqlite_ephemeral; it described persistence as ephemeral.

On first connection it:
- Creates parent directories if necessary.
- Opens SQLite with cross-thread access enabled and a 10-second connection timeout.
- Enables WAL journaling, normal synchronous mode, foreign keys and a busy timeout.
- Creates the schema and commits it.
- Attempts to set the database, WAL and shared-memory files to owner-only mode 0600.

The schema contained two tables.

### mcp_servers

Stores MCP connection ID, unique name, remote URL, configured and detected transport, protocol version, serialized request headers, enabled flag, cached tool schemas, last status/error, last checked timestamp and creation/update timestamps.

CRUD helpers include list_mcp_servers, get_mcp_server, get_mcp_server_by_name, upsert_mcp_server, update_mcp_discovery and delete_mcp_server. Upsert validates name and URL, truncates names to 80 characters, normalizes transport, and preserves stored secret values when the UI sends back masked headers.

### github_oauth_states

Stores OAuth state, associated MCP server ID, PKCE code verifier, expiry and creation time. Creating a new state removes expired records first. Consuming a state only returns an unexpired record and deletes it after retrieval, making it one-time use.

The class also provides UTC timestamp, prefixed random ID, safe JSON decoding and MCP record formatting helpers.

## bucket_store.py: browser SQLite file in a Hugging Face Bucket

The bucket bridge is separate from TzoneDatabase. It reads/writes an opaque SQLite database snapshot used by the browser UI.

Configuration:
- HF_TOKEN authenticates bucket operations.
- HF_BUCKET_ID defaults to Gletrix/G1_db.
- HF_BUCKET_DB_PATH defaults to tzone.sqlite3.
- The previous snapshot is retained under tzone.previous.sqlite3.
- Maximum accepted database size is 32 MiB.

read_database() downloads the configured file into a temporary directory and returns its bytes. A remote 404 is translated to FileNotFoundError, indicating that the first database has not yet been created.

write_database() rejects non-byte payloads and payloads outside the 16-byte to 32-MiB range. It writes to a temporary file, checks the SQLite file signature and runs PRAGMA quick_check in read-only mode. If the current remote database exists, it is downloaded and added as the previous snapshot before the new file is uploaded. A re-entrant lock serializes operations inside the process.

Errors are converted to safe BucketStoreError messages rather than returning raw remote exceptions to the client.

## HTTP and browser flow

The old server exposed GET /api/db and PUT /api/db behind the signed UI-session cookie. Downloads used application/vnd.sqlite3, no-store caching and a SHA-256 ETag. Uploads required application/octet-stream and a valid content length. The UI used sql.js to load/export a browser-side database and queued writes to the bucket bridge.

## Removal impact

Neither storage subsystem was required by the NVIDIA model wrappers. The registry, browser database route and Hugging Face Bucket bridge were removed with the general backend. The model package uses no database and does not store chat history or messages.