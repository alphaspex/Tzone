"""Cloudflare D1 (`tzone-db`) + Authenticated D1 Worker Gateway + SQLite `/tmp/tzone.db` fallback.

Supports three seamless persistence modes with identical schema and parameterized SQL:
1. Cloudflare D1 HTTPS REST API (`CF_API_TOKEN` + `CF_ACCOUNT_ID` + `CF_D1_DATABASE_ID`)
2. Authenticated Cloudflare D1 Worker Gateway (`CF_D1_GATEWAY_URL` + `CF_D1_GATEWAY_TOKEN`)
3. Automatic local `/tmp/tzone.db` SQLite fallback when remote credentials are absent or unreachable.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from security import mask_headers, merge_masked_headers

DEFAULT_CF_ACCOUNT_ID = "ad2f9bcb89b0518e9160277fa7467f8d"
DEFAULT_CF_D1_DATABASE_ID = "60c0bc69-d31c-43c6-9b36-4b2616a21281"
DEFAULT_CF_D1_GATEWAY_URL = "https://tzone-d1-gateway.alphaspex.workers.dev"
DEFAULT_SQLITE_PATH = "/tmp/tzone.db"

SCHEMA_STATEMENTS = [
    """CREATE TABLE IF NOT EXISTS conversations (
      id TEXT PRIMARY KEY,
      title TEXT NOT NULL DEFAULT 'New Conversation',
      reasoning_mode TEXT NOT NULL DEFAULT 'fast',
      system_prompt TEXT NOT NULL DEFAULT '',
      metadata_json TEXT NOT NULL DEFAULT '{}',
      created_at TEXT NOT NULL,
      updated_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_conversations_updated_at ON conversations(updated_at DESC)",
    """CREATE TABLE IF NOT EXISTS messages (
      id TEXT PRIMARY KEY,
      conversation_id TEXT NOT NULL,
      seq INTEGER NOT NULL DEFAULT 0,
      role TEXT NOT NULL,
      content TEXT NOT NULL DEFAULT '',
      reasoning_mode TEXT,
      reasoning_trace_json TEXT NOT NULL DEFAULT '[]',
      tool_calls_json TEXT NOT NULL DEFAULT '[]',
      tool_call_id TEXT,
      media_ids_json TEXT NOT NULL DEFAULT '[]',
      model TEXT,
      usage_json TEXT NOT NULL DEFAULT '{}',
      created_at TEXT NOT NULL,
      FOREIGN KEY (conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
    )""",
    "CREATE INDEX IF NOT EXISTS idx_messages_conv_seq ON messages(conversation_id, seq ASC, created_at ASC)",
    """CREATE TABLE IF NOT EXISTS mcp_servers (
      id TEXT PRIMARY KEY,
      name TEXT NOT NULL UNIQUE,
      url TEXT NOT NULL,
      transport TEXT NOT NULL DEFAULT 'auto',
      detected_transport TEXT,
      protocol_version TEXT,
      headers_json TEXT NOT NULL DEFAULT '{}',
      enabled INTEGER NOT NULL DEFAULT 1,
      tools_cache_json TEXT NOT NULL DEFAULT '[]',
      last_status TEXT NOT NULL DEFAULT 'unknown',
      last_error TEXT NOT NULL DEFAULT '',
      last_checked_at TEXT,
      created_at TEXT NOT NULL,
      updated_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS custom_tools (
      id TEXT PRIMARY KEY,
      name TEXT NOT NULL UNIQUE,
      description TEXT NOT NULL DEFAULT '',
      method TEXT NOT NULL DEFAULT 'POST',
      url_template TEXT NOT NULL,
      headers_json TEXT NOT NULL DEFAULT '{}',
      body_template TEXT NOT NULL DEFAULT '',
      parameters_schema_json TEXT NOT NULL DEFAULT '{"type":"object","properties":{},"required":[]}',
      response_extract_path TEXT NOT NULL DEFAULT '',
      timeout_seconds INTEGER NOT NULL DEFAULT 30,
      enabled INTEGER NOT NULL DEFAULT 1,
      created_at TEXT NOT NULL,
      updated_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS media_assets (
      id TEXT PRIMARY KEY,
      conversation_id TEXT,
      modality TEXT NOT NULL,
      mime_type TEXT NOT NULL,
      filename TEXT NOT NULL DEFAULT '',
      size_bytes INTEGER NOT NULL DEFAULT 0,
      sha256 TEXT NOT NULL DEFAULT '',
      storage_backend TEXT NOT NULL,
      storage_uri TEXT NOT NULL,
      bucket_rel_path TEXT NOT NULL DEFAULT '',
      source TEXT NOT NULL DEFAULT 'upload',
      summary TEXT NOT NULL DEFAULT '',
      metadata_json TEXT NOT NULL DEFAULT '{}',
      created_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_media_assets_conv ON media_assets(conversation_id, created_at DESC)",
    """CREATE TABLE IF NOT EXISTS github_oauth_states (
      state TEXT PRIMARY KEY,
      server_id TEXT NOT NULL,
      code_verifier TEXT NOT NULL,
      expires_at TEXT NOT NULL,
      created_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_github_oauth_states_expiry ON github_oauth_states(expires_at)",
]


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def _normalize_param(value: Any) -> Any:
    if isinstance(value, bool):
        return 1 if value else 0
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return value


def _safe_json_loads(raw: Any, default: Any) -> Any:
    if isinstance(raw, (dict, list)):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return default
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return default


class DatabaseError(RuntimeError):
    """Raised when a database query fails."""


class TzoneDatabase:
    """Unified Cloudflare D1 (REST or Worker Gateway) + SQLite `/tmp/tzone.db` client."""

    def __init__(
        self,
        *,
        cf_account_id: str | None = None,
        cf_database_id: str | None = None,
        cf_api_token: str | None = None,
        cf_gateway_url: str | None = None,
        cf_gateway_token: str | None = None,
        sqlite_path: str | None = None,
        auto_fallback: bool | None = None,
        timeout: float = 15.0,
    ) -> None:
        self.cf_account_id = (
            cf_account_id
            or os.environ.get("CF_ACCOUNT_ID")
            or os.environ.get("CLOUDFLARE_ACCOUNT_ID")
            or DEFAULT_CF_ACCOUNT_ID
        ).strip()
        self.cf_database_id = (
            cf_database_id
            or os.environ.get("CF_D1_DATABASE_ID")
            or os.environ.get("CF_DATABASE_ID")
            or DEFAULT_CF_D1_DATABASE_ID
        ).strip()
        self.cf_api_token = (
            cf_api_token
            if cf_api_token is not None
            else (os.environ.get("CF_API_TOKEN") or os.environ.get("CLOUDFLARE_API_TOKEN") or "")
        ).strip()
        self.cf_gateway_url = (
            cf_gateway_url
            or os.environ.get("CF_D1_GATEWAY_URL")
            or DEFAULT_CF_D1_GATEWAY_URL
        ).strip().rstrip("/")
        self.cf_gateway_token = (
            cf_gateway_token
            if cf_gateway_token is not None
            else (os.environ.get("CF_D1_GATEWAY_TOKEN") or "")
        ).strip()
        self.sqlite_path = (
            sqlite_path
            or os.environ.get("SQLITE_DB_PATH")
            or DEFAULT_SQLITE_PATH
        ).strip()
        if auto_fallback is None:
            env_fb = os.environ.get("CF_D1_AUTO_FALLBACK", "1").strip().lower()
            self.auto_fallback = env_fb not in ("0", "false", "no")
        else:
            self.auto_fallback = bool(auto_fallback)

        self.timeout = float(timeout)
        self._sqlite_lock = threading.RLock()
        self._sqlite_conn: sqlite3.Connection | None = None
        self._sqlite_initialized = False
        self._last_remote_error: str = ""
        self._remote_degraded_to_sqlite = False

        if self.cf_api_token and self.cf_account_id and self.cf_database_id:
            self.configured_mode = "d1_rest"
        elif self.cf_gateway_token and self.cf_gateway_url:
            self.configured_mode = "d1_gateway"
        else:
            self.configured_mode = "sqlite_fallback"

    @property
    def active_mode(self) -> str:
        if self._remote_degraded_to_sqlite:
            return "sqlite_fallback"
        return self.configured_mode

    def status_info(self) -> dict[str, Any]:
        return {
            "active_mode": self.active_mode,
            "configured_mode": self.configured_mode,
            "d1_database_name": "tzone-db",
            "d1_database_id": self.cf_database_id,
            "d1_gateway_url": self.cf_gateway_url,
            "sqlite_fallback_path": self.sqlite_path,
            "degraded_to_fallback": self._remote_degraded_to_sqlite,
            "last_remote_error": self._last_remote_error or None,
        }

    def _ensure_sqlite(self) -> sqlite3.Connection:
        with self._sqlite_lock:
            if self._sqlite_conn is None:
                parent = os.path.dirname(self.sqlite_path)
                if parent:
                    os.makedirs(parent, exist_ok=True)
                conn = sqlite3.connect(self.sqlite_path, check_same_thread=False, timeout=10.0)
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
                conn.execute("PRAGMA foreign_keys=ON")
                conn.execute("PRAGMA busy_timeout=5000")
                self._sqlite_conn = conn
            if not self._sqlite_initialized:
                for stmt in SCHEMA_STATEMENTS:
                    self._sqlite_conn.execute(stmt)
                self._sqlite_conn.commit()
                self._sqlite_initialized = True
            return self._sqlite_conn

    def _execute_sqlite(self, sql: str, params: list[Any] | tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        norm_params = [_normalize_param(p) for p in params]
        with self._sqlite_lock:
            conn = self._ensure_sqlite()
            cur = conn.execute(sql, norm_params)
            rows = [dict(r) for r in cur.fetchall()] if cur.description else []
            conn.commit()
            return rows

    def _post_d1_envelope(self, url: str, token: str, payload: dict[str, Any]) -> list[dict[str, Any]]:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = Request(
            url,
            data=body,
            method="POST",
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": "TzoneBackend/2.0",
            },
        )
        try:
            with urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
        except HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            raise DatabaseError(f"D1 HTTP {exc.code}: {err_body[:500]}") from exc
        except URLError as exc:
            raise DatabaseError(f"D1 network error: {exc.reason}") from exc

        try:
            parsed = json.loads(raw) if raw else {}
        except json.JSONDecodeError as exc:
            raise DatabaseError(f"Invalid D1 JSON response: {raw[:300]}") from exc

        if not parsed.get("success", False):
            errs = parsed.get("errors") or []
            raise DatabaseError(f"D1 query error: {errs}")

        result = parsed.get("result")
        if isinstance(result, list) and result:
            first = result[0]
            if isinstance(first, dict):
                if first.get("success") is False:
                    raise DatabaseError(f"D1 statement failed: {first}")
                rows = first.get("results")
                return rows if isinstance(rows, list) else []
        return []

    def _execute_remote(self, sql: str, params: list[Any] | tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        norm_params = [_normalize_param(p) for p in params]
        payload: dict[str, Any] = {"sql": sql}
        if norm_params:
            payload["params"] = norm_params

        if self.configured_mode == "d1_rest":
            url = (
                f"https://api.cloudflare.com/client/v4/accounts/"
                f"{self.cf_account_id}/d1/database/{self.cf_database_id}/query"
            )
            return self._post_d1_envelope(url, self.cf_api_token, payload)

        if self.configured_mode == "d1_gateway":
            url = f"{self.cf_gateway_url}/query"
            return self._post_d1_envelope(url, self.cf_gateway_token, payload)

        raise DatabaseError("Remote D1 mode is not configured.")

    def query(self, sql: str, params: list[Any] | tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        if self.active_mode in ("d1_rest", "d1_gateway"):
            try:
                # Enforce foreign keys per D1 transaction/statement where relevant
                return self._execute_remote(sql, params)
            except DatabaseError as exc:
                self._last_remote_error = str(exc)
                if not self.auto_fallback:
                    raise
                print(
                    f"[TzoneDB] Remote D1 error ({exc}); falling back to local SQLite {self.sqlite_path}",
                    flush=True,
                )
                self._remote_degraded_to_sqlite = True
                return self._execute_sqlite(sql, params)
        return self._execute_sqlite(sql, params)

    def query_one(self, sql: str, params: list[Any] | tuple[Any, ...] = ()) -> dict[str, Any] | None:
        rows = self.query(sql, params)
        return rows[0] if rows else None

    def init_schema(self) -> None:
        """Initialize all 5 Tzone tables and indexes in active DB (and local fallback)."""
        self._ensure_sqlite()
        if self.configured_mode in ("d1_rest", "d1_gateway") and not self._remote_degraded_to_sqlite:
            try:
                if self.configured_mode == "d1_gateway":
                    self._post_d1_envelope(
                        f"{self.cf_gateway_url}/query",
                        self.cf_gateway_token,
                        {"batch": [{"sql": stmt, "params": []} for stmt in SCHEMA_STATEMENTS]},
                    )
                else:
                    for stmt in SCHEMA_STATEMENTS:
                        self._execute_remote(stmt)
            except DatabaseError as exc:
                self._last_remote_error = str(exc)
                if not self.auto_fallback:
                    raise
                print(
                    f"[TzoneDB] Remote schema init failed ({exc}); using SQLite fallback {self.sqlite_path}",
                    flush=True,
                )
                self._remote_degraded_to_sqlite = True

    # ------------------------------------------------------------------
    # Conversations & Messages
    # ------------------------------------------------------------------
    def list_conversations(self, limit: int = 80) -> list[dict[str, Any]]:
        rows = self.query(
            """SELECT id, title, reasoning_mode, system_prompt, metadata_json, created_at, updated_at
               FROM conversations
               ORDER BY updated_at DESC
               LIMIT ?""",
            [max(1, min(int(limit), 200))],
        )
        return [self._format_conversation(r) for r in rows]

    def get_conversation(self, conv_id: str) -> dict[str, Any] | None:
        row = self.query_one(
            """SELECT id, title, reasoning_mode, system_prompt, metadata_json, created_at, updated_at
               FROM conversations WHERE id = ?""",
            [conv_id],
        )
        if not row:
            return None
        conv = self._format_conversation(row)
        conv["messages"] = self.list_messages(conv_id)
        conv["media_assets"] = self.list_media_for_conversation(conv_id)
        return conv

    def create_conversation(
        self,
        *,
        conv_id: str | None = None,
        title: str = "New Conversation",
        reasoning_mode: str = "fast",
        system_prompt: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        cid = conv_id or new_id("conv")
        now = utc_now_iso()
        mode = reasoning_mode if reasoning_mode in ("fast", "thinking", "ultra") else "fast"
        clean_title = (title or "New Conversation").strip()[:160] or "New Conversation"
        meta_json = json.dumps(metadata or {}, ensure_ascii=False)
        self.query(
            """INSERT INTO conversations (id, title, reasoning_mode, system_prompt, metadata_json, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            [cid, clean_title, mode, (system_prompt or "")[:16000], meta_json, now, now],
        )
        return {
            "id": cid,
            "title": clean_title,
            "reasoning_mode": mode,
            "system_prompt": (system_prompt or "")[:16000],
            "metadata": metadata or {},
            "created_at": now,
            "updated_at": now,
        }

    def update_conversation(
        self,
        conv_id: str,
        *,
        title: str | None = None,
        reasoning_mode: str | None = None,
        system_prompt: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        existing = self.query_one("SELECT * FROM conversations WHERE id = ?", [conv_id])
        if not existing:
            return None
        new_title = (title.strip()[:160] if isinstance(title, str) and title.strip() else existing["title"])
        new_mode = (
            reasoning_mode
            if reasoning_mode in ("fast", "thinking", "ultra")
            else existing["reasoning_mode"]
        )
        new_sys = (
            system_prompt[:16000]
            if isinstance(system_prompt, str)
            else existing["system_prompt"]
        )
        new_meta = (
            json.dumps(metadata, ensure_ascii=False)
            if isinstance(metadata, dict)
            else existing["metadata_json"]
        )
        now = utc_now_iso()
        self.query(
            """UPDATE conversations
               SET title = ?, reasoning_mode = ?, system_prompt = ?, metadata_json = ?, updated_at = ?
               WHERE id = ?""",
            [new_title, new_mode, new_sys, new_meta, now, conv_id],
        )
        return self.get_conversation(conv_id)

    def touch_conversation(self, conv_id: str, *, title_if_default: str | None = None) -> None:
        now = utc_now_iso()
        if title_if_default:
            clean = title_if_default.strip().replace("\n", " ")[:72]
            if clean:
                self.query(
                    """UPDATE conversations
                       SET updated_at = ?,
                           title = CASE WHEN title = 'New Conversation' THEN ? ELSE title END
                       WHERE id = ?""",
                    [now, clean, conv_id],
                )
                return
        self.query("UPDATE conversations SET updated_at = ? WHERE id = ?", [now, conv_id])

    def delete_conversation(self, conv_id: str) -> bool:
        existing = self.query_one("SELECT id FROM conversations WHERE id = ?", [conv_id])
        if not existing:
            return False
        self.query("DELETE FROM messages WHERE conversation_id = ?", [conv_id])
        self.query("DELETE FROM conversations WHERE id = ?", [conv_id])
        return True

    def list_messages(self, conv_id: str, limit: int = 200) -> list[dict[str, Any]]:
        rows = self.query(
            """SELECT id, conversation_id, seq, role, content, reasoning_mode,
                      reasoning_trace_json, tool_calls_json, tool_call_id,
                      media_ids_json, model, usage_json, created_at
               FROM messages
               WHERE conversation_id = ?
               ORDER BY seq ASC, created_at ASC
               LIMIT ?""",
            [conv_id, max(1, min(int(limit), 500))],
        )
        return [self._format_message(r) for r in rows]

    def get_message(self, message_id: str) -> dict[str, Any] | None:
        row = self.query_one("SELECT * FROM messages WHERE id = ?", [message_id])
        return self._format_message(row) if row else None

    def edit_user_message_and_truncate(self, message_id: str, content: str) -> dict[str, Any] | None:
        """Edit one user turn and remove every later message so the chat can continue from it."""
        row = self.query_one(
            "SELECT id, conversation_id, seq, role FROM messages WHERE id = ?",
            [message_id],
        )
        if not row:
            return None
        if row.get("role") != "user":
            raise ValueError("Only user messages can be edited.")

        clean_content = (content or "")[:32000]
        self.query(
            """UPDATE messages
               SET content = ?, reasoning_mode = NULL, reasoning_trace_json = '[]',
                   tool_calls_json = '[]', tool_call_id = NULL, model = NULL, usage_json = '{}'
               WHERE id = ?""",
            [clean_content, message_id],
        )
        self.query(
            "DELETE FROM messages WHERE conversation_id = ? AND seq > ?",
            [row["conversation_id"], row["seq"]],
        )
        self.touch_conversation(row["conversation_id"])
        return self.get_conversation(row["conversation_id"])

    def add_message(
        self,
        *,
        conversation_id: str,
        role: str,
        content: str,
        msg_id: str | None = None,
        reasoning_mode: str | None = None,
        reasoning_trace: list[dict[str, Any]] | None = None,
        tool_calls: list[dict[str, Any]] | None = None,
        tool_call_id: str | None = None,
        media_ids: list[str] | None = None,
        model: str | None = None,
        usage: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        mid = msg_id or new_id("msg")
        now = utc_now_iso()
        seq_row = self.query_one(
            "SELECT COALESCE(MAX(seq), 0) + 1 AS next_seq FROM messages WHERE conversation_id = ?",
            [conversation_id],
        )
        seq = int((seq_row or {}).get("next_seq") or 1)
        self.query(
            """INSERT INTO messages (
                 id, conversation_id, seq, role, content, reasoning_mode,
                 reasoning_trace_json, tool_calls_json, tool_call_id,
                 media_ids_json, model, usage_json, created_at
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                mid,
                conversation_id,
                seq,
                role,
                content or "",
                reasoning_mode,
                json.dumps(reasoning_trace or [], ensure_ascii=False),
                json.dumps(tool_calls or [], ensure_ascii=False),
                tool_call_id,
                json.dumps(media_ids or [], ensure_ascii=False),
                model,
                json.dumps(usage or {}, ensure_ascii=False),
                now,
            ],
        )
        self.touch_conversation(conversation_id)
        return {
            "id": mid,
            "conversation_id": conversation_id,
            "seq": seq,
            "role": role,
            "content": content or "",
            "reasoning_mode": reasoning_mode,
            "reasoning_trace": reasoning_trace or [],
            "tool_calls": tool_calls or [],
            "tool_call_id": tool_call_id,
            "media_ids": media_ids or [],
            "model": model,
            "usage": usage or {},
            "created_at": now,
        }

    # ------------------------------------------------------------------
    # Remote MCP Servers
    # ------------------------------------------------------------------
    def list_mcp_servers(self, *, include_raw_secrets: bool = False) -> list[dict[str, Any]]:
        rows = self.query("SELECT * FROM mcp_servers ORDER BY created_at ASC")
        return [self._format_mcp_server(r, include_raw_secrets=include_raw_secrets) for r in rows]

    def get_mcp_server(self, server_id: str, *, include_raw_secrets: bool = False) -> dict[str, Any] | None:
        row = self.query_one("SELECT * FROM mcp_servers WHERE id = ?", [server_id])
        return self._format_mcp_server(row, include_raw_secrets=include_raw_secrets) if row else None

    def get_mcp_server_by_name(self, name: str, *, include_raw_secrets: bool = False) -> dict[str, Any] | None:
        row = self.query_one("SELECT * FROM mcp_servers WHERE name = ?", [name])
        return self._format_mcp_server(row, include_raw_secrets=include_raw_secrets) if row else None

    def upsert_mcp_server(
        self,
        *,
        name: str,
        url: str,
        transport: str = "auto",
        headers: dict[str, Any] | None = None,
        enabled: bool = True,
        server_id: str | None = None,
    ) -> dict[str, Any]:
        clean_name = (name or "").strip()[:80]
        if not clean_name:
            raise ValueError("MCP server name is required.")
        norm_transport = (transport or "auto").strip().lower().replace("-", "_")
        if norm_transport not in ("auto", "streamable_http", "sse"):
            norm_transport = "auto"

        existing = (
            self.query_one("SELECT * FROM mcp_servers WHERE id = ?", [server_id])
            if server_id
            else self.query_one("SELECT * FROM mcp_servers WHERE name = ?", [clean_name])
        )
        now = utc_now_iso()
        if existing:
            sid = existing["id"]
            stored_headers = _safe_json_loads(existing.get("headers_json"), {})
            merged_headers = merge_masked_headers(stored_headers, headers)
            self.query(
                """UPDATE mcp_servers
                   SET name = ?, url = ?, transport = ?, headers_json = ?, enabled = ?, updated_at = ?
                   WHERE id = ?""",
                [
                    clean_name,
                    url.strip(),
                    norm_transport,
                    json.dumps(merged_headers, ensure_ascii=False),
                    1 if enabled else 0,
                    now,
                    sid,
                ],
            )
            return self.get_mcp_server(sid, include_raw_secrets=False) or {}

        sid = server_id or new_id("mcp")
        clean_headers = {
            str(k).strip(): str(v)
            for k, v in (headers or {}).items()
            if str(k).strip() and v is not None
        }
        self.query(
            """INSERT INTO mcp_servers (
                 id, name, url, transport, headers_json, enabled,
                 tools_cache_json, last_status, last_error, created_at, updated_at
               ) VALUES (?, ?, ?, ?, ?, ?, '[]', 'unknown', '', ?, ?)""",
            [
                sid,
                clean_name,
                url.strip(),
                norm_transport,
                json.dumps(clean_headers, ensure_ascii=False),
                1 if enabled else 0,
                now,
                now,
            ],
        )
        return self.get_mcp_server(sid, include_raw_secrets=False) or {}

    def update_mcp_discovery(
        self,
        server_id: str,
        *,
        detected_transport: str | None,
        protocol_version: str | None,
        tools: list[dict[str, Any]] | None,
        status: str,
        error: str = "",
    ) -> dict[str, Any] | None:
        now = utc_now_iso()
        if tools is not None:
            self.query(
                """UPDATE mcp_servers
                   SET detected_transport = ?, protocol_version = ?, tools_cache_json = ?,
                       last_status = ?, last_error = ?, last_checked_at = ?, updated_at = ?
                   WHERE id = ?""",
                [
                    detected_transport,
                    protocol_version,
                    json.dumps(tools, ensure_ascii=False),
                    status,
                    error[:1000],
                    now,
                    now,
                    server_id,
                ],
            )
        else:
            self.query(
                """UPDATE mcp_servers
                   SET last_status = ?, last_error = ?, last_checked_at = ?, updated_at = ?
                   WHERE id = ?""",
                [status, error[:1000], now, now, server_id],
            )
        return self.get_mcp_server(server_id, include_raw_secrets=False)

    def delete_mcp_server(self, server_id: str) -> bool:
        row = self.query_one("SELECT id FROM mcp_servers WHERE id = ?", [server_id])
        if not row:
            return False
        self.query("DELETE FROM mcp_servers WHERE id = ?", [server_id])
        self.query("DELETE FROM github_oauth_states WHERE server_id = ?", [server_id])
        return True

    def create_github_oauth_state(
        self, state: str, server_id: str, code_verifier: str, expires_at: str
    ) -> None:
        now = utc_now_iso()
        self.query("DELETE FROM github_oauth_states WHERE expires_at <= ?", [now])
        self.query(
            """INSERT INTO github_oauth_states (state, server_id, code_verifier, expires_at, created_at)
               VALUES (?, ?, ?, ?, ?)""",
            [state, server_id, code_verifier, expires_at, now],
        )

    def consume_github_oauth_state(self, state: str) -> dict[str, Any] | None:
        now = utc_now_iso()
        row = self.query_one(
            """SELECT state, server_id, code_verifier, expires_at
               FROM github_oauth_states WHERE state = ? AND expires_at > ?""",
            [state, now],
        )
        if row:
            self.query("DELETE FROM github_oauth_states WHERE state = ?", [state])
        return row

    # ------------------------------------------------------------------
    # Custom HTTP / Webhook Tools
    # ------------------------------------------------------------------
    def list_custom_tools(self, *, include_raw_secrets: bool = False) -> list[dict[str, Any]]:
        rows = self.query("SELECT * FROM custom_tools ORDER BY created_at ASC")
        return [self._format_custom_tool(r, include_raw_secrets=include_raw_secrets) for r in rows]

    def get_custom_tool(self, tool_id: str, *, include_raw_secrets: bool = False) -> dict[str, Any] | None:
        row = self.query_one("SELECT * FROM custom_tools WHERE id = ?", [tool_id])
        return self._format_custom_tool(row, include_raw_secrets=include_raw_secrets) if row else None

    def get_custom_tool_by_name(self, name: str, *, include_raw_secrets: bool = False) -> dict[str, Any] | None:
        row = self.query_one("SELECT * FROM custom_tools WHERE name = ?", [name])
        return self._format_custom_tool(row, include_raw_secrets=include_raw_secrets) if row else None

    def upsert_custom_tool(
        self,
        *,
        name: str,
        description: str,
        method: str,
        url_template: str,
        headers: dict[str, Any] | None = None,
        body_template: str = "",
        parameters_schema: dict[str, Any] | None = None,
        response_extract_path: str = "",
        timeout_seconds: int = 30,
        enabled: bool = True,
        tool_id: str | None = None,
    ) -> dict[str, Any]:
        clean_name = (name or "").strip()
        upper_method = (method or "POST").strip().upper()
        if upper_method not in ("GET", "POST", "PUT", "PATCH", "DELETE"):
            raise ValueError(f"Unsupported HTTP method '{upper_method}'.")
        schema = parameters_schema if isinstance(parameters_schema, dict) else {"type": "object", "properties": {}, "required": []}
        if schema.get("type") != "object":
            schema = {"type": "object", "properties": schema.get("properties", {}), "required": schema.get("required", [])}
        if not isinstance(schema.get("properties"), dict):
            schema["properties"] = {}

        timeout_clamped = max(1, min(int(timeout_seconds or 30), 120))
        existing = (
            self.query_one("SELECT * FROM custom_tools WHERE id = ?", [tool_id])
            if tool_id
            else self.query_one("SELECT * FROM custom_tools WHERE name = ?", [clean_name])
        )
        now = utc_now_iso()
        if existing:
            tid = existing["id"]
            stored_headers = _safe_json_loads(existing.get("headers_json"), {})
            merged_headers = merge_masked_headers(stored_headers, headers)
            self.query(
                """UPDATE custom_tools
                   SET name = ?, description = ?, method = ?, url_template = ?,
                       headers_json = ?, body_template = ?, parameters_schema_json = ?,
                       response_extract_path = ?, timeout_seconds = ?, enabled = ?, updated_at = ?
                   WHERE id = ?""",
                [
                    clean_name,
                    (description or "").strip()[:1000],
                    upper_method,
                    url_template.strip(),
                    json.dumps(merged_headers, ensure_ascii=False),
                    body_template or "",
                    json.dumps(schema, ensure_ascii=False),
                    (response_extract_path or "").strip()[:240],
                    timeout_clamped,
                    1 if enabled else 0,
                    now,
                    tid,
                ],
            )
            return self.get_custom_tool(tid, include_raw_secrets=False) or {}

        tid = tool_id or new_id("ctool")
        clean_headers = {
            str(k).strip(): str(v)
            for k, v in (headers or {}).items()
            if str(k).strip() and v is not None
        }
        self.query(
            """INSERT INTO custom_tools (
                 id, name, description, method, url_template, headers_json,
                 body_template, parameters_schema_json, response_extract_path,
                 timeout_seconds, enabled, created_at, updated_at
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                tid,
                clean_name,
                (description or "").strip()[:1000],
                upper_method,
                url_template.strip(),
                json.dumps(clean_headers, ensure_ascii=False),
                body_template or "",
                json.dumps(schema, ensure_ascii=False),
                (response_extract_path or "").strip()[:240],
                timeout_clamped,
                1 if enabled else 0,
                now,
                now,
            ],
        )
        return self.get_custom_tool(tid, include_raw_secrets=False) or {}

    def delete_custom_tool(self, tool_id: str) -> bool:
        row = self.query_one("SELECT id FROM custom_tools WHERE id = ?", [tool_id])
        if not row:
            return False
        self.query("DELETE FROM custom_tools WHERE id = ?", [tool_id])
        return True

    # ------------------------------------------------------------------
    # Media Assets
    # ------------------------------------------------------------------
    def create_media_asset(
        self,
        *,
        media_id: str,
        modality: str,
        mime_type: str,
        filename: str,
        size_bytes: int,
        sha256: str,
        storage_backend: str,
        storage_uri: str,
        bucket_rel_path: str = "",
        conversation_id: str | None = None,
        source: str = "upload",
        summary: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        self.query(
            """INSERT INTO media_assets (
                 id, conversation_id, modality, mime_type, filename, size_bytes,
                 sha256, storage_backend, storage_uri, bucket_rel_path, source,
                 summary, metadata_json, created_at
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                media_id,
                conversation_id,
                modality,
                mime_type,
                filename[:240],
                int(size_bytes),
                sha256,
                storage_backend,
                storage_uri,
                bucket_rel_path,
                source,
                summary,
                json.dumps(metadata or {}, ensure_ascii=False),
                now,
            ],
        )
        return self.get_media_asset(media_id) or {}

    def get_media_asset(self, media_id: str) -> dict[str, Any] | None:
        row = self.query_one("SELECT * FROM media_assets WHERE id = ?", [media_id])
        return self._format_media(row) if row else None

    def get_media_asset_by_uri(self, storage_uri: str) -> dict[str, Any] | None:
        row = self.query_one("SELECT * FROM media_assets WHERE storage_uri = ? LIMIT 1", [storage_uri])
        return self._format_media(row) if row else None

    def attach_media_to_conversation(self, media_ids: list[str], conversation_id: str) -> None:
        for mid in media_ids:
            if isinstance(mid, str) and mid.strip():
                self.query(
                    "UPDATE media_assets SET conversation_id = COALESCE(conversation_id, ?) WHERE id = ?",
                    [conversation_id, mid.strip()],
                )

    def update_media_summary(self, media_id: str, summary: str) -> None:
        self.query(
            "UPDATE media_assets SET summary = ? WHERE id = ?",
            [(summary or "")[:8000], media_id],
        )

    def list_media_for_conversation(self, conv_id: str) -> list[dict[str, Any]]:
        rows = self.query(
            "SELECT * FROM media_assets WHERE conversation_id = ? ORDER BY created_at ASC",
            [conv_id],
        )
        return [self._format_media(r) for r in rows]

    def get_media_assets_by_ids(self, media_ids: list[str]) -> list[dict[str, Any]]:
        clean = [m.strip() for m in media_ids if isinstance(m, str) and m.strip()]
        if not clean:
            return []
        placeholders = ", ".join("?" for _ in clean)
        rows = self.query(f"SELECT * FROM media_assets WHERE id IN ({placeholders})", clean)
        by_id = {r["id"]: self._format_media(r) for r in rows}
        return [by_id[mid] for mid in clean if mid in by_id]

    # ------------------------------------------------------------------
    # Formatters
    # ------------------------------------------------------------------
    @staticmethod
    def _format_conversation(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": row["id"],
            "title": row["title"],
            "reasoning_mode": row.get("reasoning_mode") or "fast",
            "system_prompt": row.get("system_prompt") or "",
            "metadata": _safe_json_loads(row.get("metadata_json"), {}),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    @staticmethod
    def _format_message(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": row["id"],
            "conversation_id": row["conversation_id"],
            "seq": int(row.get("seq") or 0),
            "role": row["role"],
            "content": row.get("content") or "",
            "reasoning_mode": row.get("reasoning_mode"),
            "reasoning_trace": _safe_json_loads(row.get("reasoning_trace_json"), []),
            "tool_calls": _safe_json_loads(row.get("tool_calls_json"), []),
            "tool_call_id": row.get("tool_call_id"),
            "media_ids": _safe_json_loads(row.get("media_ids_json"), []),
            "model": row.get("model"),
            "usage": _safe_json_loads(row.get("usage_json"), {}),
            "created_at": row["created_at"],
        }

    @staticmethod
    def _format_mcp_server(row: dict[str, Any], *, include_raw_secrets: bool) -> dict[str, Any]:
        raw_headers = _safe_json_loads(row.get("headers_json"), {})
        return {
            "id": row["id"],
            "name": row["name"],
            "url": row["url"],
            "transport": row.get("transport") or "auto",
            "detected_transport": row.get("detected_transport"),
            "protocol_version": row.get("protocol_version"),
            "headers": raw_headers if include_raw_secrets else mask_headers(raw_headers),
            "authorization_configured": any(
                str(k).lower() == "authorization" and str(v).lower().startswith("bearer ")
                for k, v in raw_headers.items()
            ),
            "github_oauth_supported": (row.get("url") or "").rstrip("/").lower() == "https://api.githubcopilot.com/mcp",
            "enabled": bool(int(row.get("enabled") or 0)),
            "tools": _safe_json_loads(row.get("tools_cache_json"), []),
            "last_status": row.get("last_status") or "unknown",
            "last_error": row.get("last_error") or "",
            "last_checked_at": row.get("last_checked_at"),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    @staticmethod
    def _format_custom_tool(row: dict[str, Any], *, include_raw_secrets: bool) -> dict[str, Any]:
        raw_headers = _safe_json_loads(row.get("headers_json"), {})
        return {
            "id": row["id"],
            "name": row["name"],
            "description": row.get("description") or "",
            "method": row.get("method") or "POST",
            "url_template": row.get("url_template") or "",
            "headers": raw_headers if include_raw_secrets else mask_headers(raw_headers),
            "body_template": row.get("body_template") or "",
            "parameters_schema": _safe_json_loads(
                row.get("parameters_schema_json"),
                {"type": "object", "properties": {}, "required": []},
            ),
            "response_extract_path": row.get("response_extract_path") or "",
            "timeout_seconds": int(row.get("timeout_seconds") or 30),
            "enabled": bool(int(row.get("enabled") or 0)),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    @staticmethod
    def _format_media(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": row["id"],
            "conversation_id": row.get("conversation_id"),
            "modality": row["modality"],
            "mime_type": row["mime_type"],
            "filename": row.get("filename") or "",
            "size_bytes": int(row.get("size_bytes") or 0),
            "sha256": row.get("sha256") or "",
            "storage_backend": row["storage_backend"],
            "storage_uri": row["storage_uri"],
            "bucket_rel_path": row.get("bucket_rel_path") or "",
            "source": row.get("source") or "upload",
            "summary": row.get("summary") or "",
            "metadata": _safe_json_loads(row.get("metadata_json"), {}),
            "created_at": row["created_at"],
        }
