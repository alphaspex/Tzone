"""Minimal SQLite persistence for MCP server connections and GitHub OAuth state."""
from __future__ import annotations
import json, os, sqlite3, threading, uuid
from datetime import datetime, timezone
from typing import Any
from security import mask_headers, merge_masked_headers

DEFAULT_SQLITE_PATH = "/tmp/loopiter.sqlite3"

def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"

def _safe_json_loads(raw: Any, default: Any) -> Any:
    try:
        return json.loads(raw) if isinstance(raw, str) else default
    except (TypeError, json.JSONDecodeError):
        return default

class TzoneDatabase:
    """Stores only MCP connection metadata and short-lived GitHub OAuth state."""
    def __init__(self, *, sqlite_path: str | None = None, **_ignored: Any) -> None:
        self.sqlite_path = (sqlite_path or DEFAULT_SQLITE_PATH).strip()
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None

    @property
    def active_mode(self) -> str:
        return "sqlite_ephemeral"

    def status_info(self) -> dict[str, Any]:
        return {"active_mode": self.active_mode, "sqlite_path": self.sqlite_path, "persistence": "ephemeral"}

    def _ensure_sqlite(self) -> sqlite3.Connection:
        with self._lock:
            if self._conn is None:
                parent = os.path.dirname(self.sqlite_path)
                if parent:
                    os.makedirs(parent, exist_ok=True)
                conn = sqlite3.connect(self.sqlite_path, check_same_thread=False, timeout=10.0)
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
                conn.execute("PRAGMA foreign_keys=ON")
                conn.execute("PRAGMA busy_timeout=5000")
                self._conn = conn
                self._create_schema(conn)
                # MCP/GitHub tokens are stored in SQLite; keep DB and WAL files private
                # from the separate unprivileged shell execution identity.
                for suffix in ("", "-wal", "-shm"):
                    try:
                        os.chmod(self.sqlite_path + suffix, 0o600)
                    except FileNotFoundError:
                        pass
            return self._conn

    @staticmethod
    def _create_schema(conn: sqlite3.Connection) -> None:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS mcp_servers (
          id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE, url TEXT NOT NULL,
          transport TEXT NOT NULL DEFAULT 'auto', detected_transport TEXT,
          protocol_version TEXT, headers_json TEXT NOT NULL DEFAULT '{}',
          enabled INTEGER NOT NULL DEFAULT 1, tools_cache_json TEXT NOT NULL DEFAULT '[]',
          last_status TEXT NOT NULL DEFAULT 'unknown', last_error TEXT NOT NULL DEFAULT '',
          last_checked_at TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS github_oauth_states (
          state TEXT PRIMARY KEY, server_id TEXT NOT NULL, code_verifier TEXT NOT NULL,
          expires_at TEXT NOT NULL, created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_github_oauth_states_expiry ON github_oauth_states(expires_at);
        """)
        conn.commit()

    def init_schema(self) -> None:
        self._ensure_sqlite()

    def query(self, sql: str, params: list[Any] | tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._ensure_sqlite()
            cur = conn.execute(sql, list(params))
            rows = [dict(row) for row in cur.fetchall()] if cur.description else []
            conn.commit()
            return rows

    def query_one(self, sql: str, params: list[Any] | tuple[Any, ...] = ()) -> dict[str, Any] | None:
        rows = self.query(sql, params)
        return rows[0] if rows else None

    def list_mcp_servers(self, *, include_raw_secrets: bool = False) -> list[dict[str, Any]]:
        rows = self.query("SELECT * FROM mcp_servers ORDER BY created_at ASC")
        return [self._format_mcp_server(row, include_raw_secrets=include_raw_secrets) for row in rows]

    def get_mcp_server(self, server_id: str, *, include_raw_secrets: bool = False) -> dict[str, Any] | None:
        row = self.query_one("SELECT * FROM mcp_servers WHERE id=?", [server_id])
        return self._format_mcp_server(row, include_raw_secrets=include_raw_secrets) if row else None

    def get_mcp_server_by_name(self, name: str, *, include_raw_secrets: bool = False) -> dict[str, Any] | None:
        row = self.query_one("SELECT * FROM mcp_servers WHERE name=?", [name])
        return self._format_mcp_server(row, include_raw_secrets=include_raw_secrets) if row else None

    def upsert_mcp_server(
        self, *, name: str, url: str, transport: str = "auto",
        headers: dict[str, Any] | None = None, enabled: bool = True,
        server_id: str | None = None,
    ) -> dict[str, Any]:
        clean_name, clean_url = str(name or "").strip()[:80], str(url or "").strip()
        if not clean_name or not clean_url:
            raise ValueError("MCP server name and URL are required.")
        norm_transport = str(transport or "auto").strip().lower().replace("-", "_")
        if norm_transport not in {"auto", "streamable_http", "sse"}:
            raise ValueError("MCP transport must be auto, streamable_http, or sse.")
        existing = self.query_one("SELECT * FROM mcp_servers WHERE id=?", [server_id]) if server_id else self.query_one("SELECT * FROM mcp_servers WHERE name=?", [clean_name])
        now = utc_now_iso()
        if existing:
            sid = existing["id"]
            old_headers = _safe_json_loads(existing.get("headers_json"), {})
            merged = merge_masked_headers(old_headers, headers)
            self.query(
                """UPDATE mcp_servers SET name=?, url=?, transport=?, headers_json=?, enabled=?, updated_at=? WHERE id=?""",
                [clean_name, clean_url, norm_transport, json.dumps(merged, ensure_ascii=False), int(bool(enabled)), now, sid],
            )
            return self.get_mcp_server(sid) or {}
        sid = server_id or new_id("mcp")
        clean_headers = {str(k).strip(): str(v) for k,v in (headers or {}).items() if str(k).strip() and v is not None}
        self.query(
            """INSERT INTO mcp_servers (id,name,url,transport,headers_json,enabled,tools_cache_json,last_status,last_error,created_at,updated_at)
               VALUES (?,?,?,?,?,?,'[]','unknown','',?,?)""",
            [sid, clean_name, clean_url, norm_transport, json.dumps(clean_headers, ensure_ascii=False), int(bool(enabled)), now, now],
        )
        return self.get_mcp_server(sid) or {}

    def update_mcp_discovery(
        self, server_id: str, *, detected_transport: str | None, protocol_version: str | None,
        tools: list[dict[str, Any]] | None, status: str, error: str = "",
    ) -> dict[str, Any] | None:
        now = utc_now_iso()
        if tools is None:
            self.query("UPDATE mcp_servers SET last_status=?,last_error=?,last_checked_at=?,updated_at=? WHERE id=?",
                       [status, str(error)[:1000], now, now, server_id])
        else:
            self.query(
                """UPDATE mcp_servers SET detected_transport=?,protocol_version=?,tools_cache_json=?,
                   last_status=?,last_error=?,last_checked_at=?,updated_at=? WHERE id=?""",
                [detected_transport, protocol_version, json.dumps(tools, ensure_ascii=False), status, str(error)[:1000], now, now, server_id],
            )
        return self.get_mcp_server(server_id)

    def delete_mcp_server(self, server_id: str) -> bool:
        if not self.query_one("SELECT id FROM mcp_servers WHERE id=?", [server_id]):
            return False
        self.query("DELETE FROM mcp_servers WHERE id=?", [server_id])
        self.query("DELETE FROM github_oauth_states WHERE server_id=?", [server_id])
        return True

    def create_github_oauth_state(self, state: str, server_id: str, code_verifier: str, expires_at: str) -> None:
        now = utc_now_iso()
        self.query("DELETE FROM github_oauth_states WHERE expires_at<=?", [now])
        self.query(
            "INSERT INTO github_oauth_states(state,server_id,code_verifier,expires_at,created_at) VALUES(?,?,?,?,?)",
            [state, server_id, code_verifier, expires_at, now],
        )

    def consume_github_oauth_state(self, state: str) -> dict[str, Any] | None:
        now = utc_now_iso()
        saved = self.query_one("SELECT state,server_id,code_verifier,expires_at FROM github_oauth_states WHERE state=? AND expires_at>?", [state, now])
        if saved:
            self.query("DELETE FROM github_oauth_states WHERE state=?", [state])
        return saved

    @staticmethod
    def _format_mcp_server(row: dict[str, Any], *, include_raw_secrets: bool = False) -> dict[str, Any]:
        raw_headers = _safe_json_loads(row.get("headers_json"), {})
        return {
            "id": row["id"], "name": row["name"], "url": row["url"],
            "transport": row.get("transport") or "auto",
            "detected_transport": row.get("detected_transport"),
            "protocol_version": row.get("protocol_version"),
            "headers": raw_headers if include_raw_secrets else mask_headers(raw_headers),
            "authorization_configured": any(str(k).lower()=="authorization" and str(v).lower().startswith("bearer ") for k,v in raw_headers.items()),
            "github_oauth_supported": (row.get("url") or "").rstrip("/").lower()=="https://api.githubcopilot.com/mcp",
            "enabled": bool(int(row.get("enabled") or 0)),
            "tools": _safe_json_loads(row.get("tools_cache_json"), []),
            "last_status": row.get("last_status") or "unknown",
            "last_error": row.get("last_error") or "",
            "last_checked_at": row.get("last_checked_at"),
            "created_at": row["created_at"], "updated_at": row["updated_at"],
        }
