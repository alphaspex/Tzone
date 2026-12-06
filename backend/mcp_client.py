"""Pure-Python Remote MCP Client (Streamable HTTP `2025-03-26+` & Legacy HTTP+SSE `2024-11-05`).

Ultra-lightweight design for 512MB Render Free Docker:
- Zero stdio subprocess runtimes (no npx/uvx/node overhead).
- Supports Streamable HTTP (`2025-03-26`, `2025-11-25`, `2026-07-28`) with both `application/json`
  and `text/event-stream` POST responses and optional `Mcp-Session-Id` tracking.
- Supports Legacy HTTP+SSE (`2024-11-05`) with `GET` SSE stream, `event: endpoint` discovery,
  and JSON-RPC `POST` correlation.
- Auto-detects transport (`auto` tries Streamable HTTP first, then seamlessly falls back to SSE).
- Enforces outbound SSRF protection on every initial URL, redirect, and SSE-advertised endpoint.
- Automatically offloads any binary image/audio/video returned by MCP tools to `MediaStore`
  so large base64 blobs never bloat container RAM or LLM context.
"""
from __future__ import annotations

import json
import os
import queue
import re
import threading
import time
import uuid
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlparse
from urllib.request import Request

from media_store import MediaStore
from security import SSRFBlockedError, open_safe_url, validate_outbound_url

LATEST_STREAMABLE_PROTOCOL = "2025-03-26"
LEGACY_SSE_PROTOCOL = "2024-11-05"


_MCP_ENV_TOKEN_ALLOWLIST = {
    "VERCEL_MCP_TOKEN",
    "CLOUDFLARE_MCP_TOKEN",
    "RENDER_MCP_TOKEN",
    "HF_MCP_TOKEN",
}
_MCP_ENV_TOKEN_RE = re.compile(r"\\$\\{TZONE_ENV:([A-Z0-9_]+)\\}")


def _resolve_mcp_headers(headers: dict[str, Any]) -> dict[str, str]:
    """Expand only explicitly allowlisted Render env references; never persist secret values."""
    resolved: dict[str, str] = {}
    for raw_key, raw_value in (headers or {}).items():
        key = str(raw_key).strip()
        value = str(raw_value or "")
        missing = False

        def _replace(match: re.Match[str]) -> str:
            nonlocal missing
            env_name = match.group(1)
            if env_name not in _MCP_ENV_TOKEN_ALLOWLIST:
                missing = True
                return ""
            token = os.environ.get(env_name, "").strip()
            if not token or token == ".":
                missing = True
                return ""
            return token

        value = _MCP_ENV_TOKEN_RE.sub(_replace, value)
        if missing or not key or not value.strip() or "${TZONE_ENV:" in value:
            continue
        resolved[key] = value
    return resolved


class MCPClientError(RuntimeError):
    """Raised when an MCP transport handshake, discovery, or tool call fails."""


def _slugify(value: str, max_len: int = 24) -> str:
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", (value or "").strip()).strip("_")
    return (slug or "mcp")[:max_len]


def build_llm_mcp_tool_name(server_id: str, server_name: str, tool_name: str) -> str:
    """Create a deterministic <=64-char OpenAI-compatible function name for an MCP tool."""
    srv_slug = _slugify(server_name, 18)
    short_id = server_id.replace("mcp_", "")[:6]
    t_slug = _slugify(tool_name, 32)
    combined = f"mcp__{srv_slug}_{short_id}__{t_slug}"
    return combined[:64]


def parse_mcp_servers_import(payload: Any) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """Parse standard `mcpServers` JSON config (Claude/Cursor/MCP format) into remote server specs.

    Returns `(valid_servers, skipped_entries)`.
    """
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON in mcpServers configuration: {exc}") from exc

    if not isinstance(payload, dict):
        raise ValueError("mcpServers import payload must be a JSON object.")

    servers_map = payload.get("mcpServers")
    if not isinstance(servers_map, dict):
        # Also accept `{ "servers": { ... } }` or direct `{ "my-server": { "url": "..." } }`
        if isinstance(payload.get("servers"), dict):
            servers_map = payload["servers"]
        elif "url" in payload or "serverUrl" in payload or "endpoint" in payload:
            name = str(payload.get("name") or "imported-mcp")
            servers_map = {name: payload}
        else:
            servers_map = payload

    valid: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []

    for raw_name, cfg in servers_map.items():
        name = str(raw_name or "").strip()
        if not name or not isinstance(cfg, dict):
            continue
        url = str(cfg.get("url") or cfg.get("serverUrl") or cfg.get("endpoint") or "").strip()
        if not url:
            if cfg.get("command"):
                skipped.append(
                    {
                        "name": name,
                        "reason": "Stdio MCP servers ('command') are disabled on 512MB Render; provide a remote HTTP/SSE 'url'.",
                    }
                )
            else:
                skipped.append({"name": name, "reason": "Missing remote 'url' field."})
            continue

        raw_transport = str(cfg.get("transport") or cfg.get("type") or "auto").strip().lower().replace("-", "_")
        if raw_transport in ("streamable_http", "http", "streamablehttp"):
            transport = "streamable_http"
        elif raw_transport in ("sse", "http_sse"):
            transport = "sse"
        else:
            transport = "auto"

        headers = cfg.get("headers") if isinstance(cfg.get("headers"), dict) else {}
        if isinstance(cfg.get("bearerToken"), str) and cfg["bearerToken"].strip() and "Authorization" not in headers:
            headers = {**headers, "Authorization": f"Bearer {cfg['bearerToken'].strip()}"}

        enabled = cfg.get("disabled") is not True and cfg.get("enabled", True) is not False
        valid.append(
            {
                "name": name,
                "url": url,
                "transport": transport,
                "headers": {str(k): str(v) for k, v in headers.items() if str(k).strip() and v is not None},
                "enabled": enabled,
            }
        )

    return valid, skipped


def _read_sse_events_until_response(resp: Any, target_id: str | int, deadline: float) -> dict[str, Any]:
    """Read an SSE response stream from Streamable HTTP POST until the JSON-RPC message for `target_id` arrives."""
    event_type = "message"
    data_lines: list[str] = []

    def _check_dispatch(ev_type: str, lines: list[str]) -> dict[str, Any] | None:
        if not lines:
            return None
        joined = "\n".join(lines).strip()
        if not joined or joined == "[DONE]":
            return None
        if ev_type not in ("message", ""):
            return None
        try:
            parsed = json.loads(joined)
        except json.JSONDecodeError:
            return None
        candidates = parsed if isinstance(parsed, list) else [parsed]
        for item in candidates:
            if isinstance(item, dict) and str(item.get("id")) == str(target_id):
                return item
        return None

    while time.monotonic() < deadline:
        raw_line = resp.readline()
        if not raw_line:
            found = _check_dispatch(event_type, data_lines)
            if found is not None:
                return found
            break
        line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
        if not line:
            found = _check_dispatch(event_type, data_lines)
            event_type = "message"
            data_lines.clear()
            if found is not None:
                return found
            continue
        if line.startswith(":"):
            continue
        if line.startswith("event:"):
            event_type = line[6:].strip()
        elif line.startswith("data:"):
            data_lines.append(line[5:].lstrip())

    raise MCPClientError(f"Streamable HTTP SSE stream ended without JSON-RPC response for id={target_id}.")


class _StreamableHTTPSession:
    """MCP Streamable HTTP (`2025-03-26+`) session."""

    def __init__(
        self,
        url: str,
        headers: dict[str, str],
        *,
        timeout: float = 25.0,
        _allow_loopback_test: bool = False,
    ) -> None:
        self.url = validate_outbound_url(url, _allow_loopback_test=_allow_loopback_test)
        self.base_headers = dict(headers or {})
        self.timeout = float(timeout)
        self._allow_loopback_test = _allow_loopback_test
        self.session_id: str | None = None
        self.protocol_version: str = LATEST_STREAMABLE_PROTOCOL

    def _build_headers(self) -> dict[str, str]:
        hdrs = {
            "User-Agent": "TzoneMCPClient/2.0",
            **self.base_headers,
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": self.protocol_version,
        }
        if self.session_id:
            hdrs["Mcp-Session-Id"] = self.session_id
        return hdrs

    def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        req_id = f"req_{uuid.uuid4().hex[:10]}"
        rpc_body: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            rpc_body["params"] = params

        req = Request(
            self.url,
            data=json.dumps(rpc_body, ensure_ascii=False).encode("utf-8"),
            method="POST",
            headers=self._build_headers(),
        )
        deadline = time.monotonic() + self.timeout
        try:
            resp = open_safe_url(req, timeout=self.timeout, _allow_loopback_test=self._allow_loopback_test)
        except HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")[:500]
            raise MCPClientError(f"HTTP {exc.code} from MCP endpoint: {body}") from exc
        except URLError as exc:
            raise MCPClientError(f"Network error contacting MCP endpoint: {exc.reason}") from exc

        try:
            sid = resp.headers.get("Mcp-Session-Id") or resp.headers.get("mcp-session-id")
            if sid:
                self.session_id = sid.strip()

            ctype = (resp.headers.get_content_type() or "").lower()
            if ctype == "text/event-stream":
                msg = _read_sse_events_until_response(resp, req_id, deadline)
            else:
                raw = resp.read().decode("utf-8", errors="replace")
                try:
                    parsed = json.loads(raw) if raw.strip() else {}
                except json.JSONDecodeError as exc:
                    raise MCPClientError(f"Non-JSON response from Streamable HTTP MCP server: {raw[:240]}") from exc
                if isinstance(parsed, list):
                    matched = next((x for x in parsed if isinstance(x, dict) and str(x.get("id")) == req_id), None)
                    msg = matched or {}
                elif isinstance(parsed, dict):
                    msg = parsed
                else:
                    raise MCPClientError("Unexpected JSON-RPC response structure.")
        finally:
            resp.close()

        if "error" in msg and msg["error"] is not None:
            raise MCPClientError(f"MCP JSON-RPC error in '{method}': {msg['error']}")
        if "result" not in msg:
            raise MCPClientError(f"MCP response missing 'result' for '{method}': {str(msg)[:240]}")
        result = msg["result"]
        return result if isinstance(result, dict) else {"value": result}

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        rpc_body: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            rpc_body["params"] = params
        req = Request(
            self.url,
            data=json.dumps(rpc_body, ensure_ascii=False).encode("utf-8"),
            method="POST",
            headers=self._build_headers(),
        )
        try:
            resp = open_safe_url(req, timeout=min(10.0, self.timeout), _allow_loopback_test=self._allow_loopback_test)
            resp.close()
        except Exception:
            # Stateless 2026+ Streamable HTTP servers may ignore client notifications; safe to continue.
            pass

    def initialize(self) -> dict[str, Any]:
        init_res = self.request(
            "initialize",
            {
                "protocolVersion": LATEST_STREAMABLE_PROTOCOL,
                "capabilities": {},
                "clientInfo": {"name": "tzone-agent", "version": "2.0.0"},
            },
        )
        negotiated = init_res.get("protocolVersion")
        if isinstance(negotiated, str) and negotiated.strip():
            self.protocol_version = negotiated.strip()
        self.notify("notifications/initialized")
        return init_res

    def close(self) -> None:
        if not self.session_id:
            return
        req = Request(
            self.url,
            method="DELETE",
            headers={
                "User-Agent": "TzoneMCPClient/2.0",
                **self.base_headers,
                "Mcp-Session-Id": self.session_id,
            },
        )
        try:
            resp = open_safe_url(req, timeout=5.0, _allow_loopback_test=self._allow_loopback_test)
            resp.close()
        except Exception:
            pass


class _LegacySSESession:
    """MCP HTTP+SSE (`2024-11-05`) session."""

    def __init__(
        self,
        url: str,
        headers: dict[str, str],
        *,
        timeout: float = 25.0,
        _allow_loopback_test: bool = False,
    ) -> None:
        self.url = validate_outbound_url(url, _allow_loopback_test=_allow_loopback_test)
        self.base_headers = dict(headers or {})
        self.timeout = float(timeout)
        self._allow_loopback_test = _allow_loopback_test
        self._endpoint_q: queue.Queue[str] = queue.Queue(maxsize=2)
        self._responses: dict[str, dict[str, Any]] = {}
        self._cond = threading.Condition()
        self._closed = False
        self._sse_resp: Any = None
        self._reader_thread: threading.Thread | None = None
        self.post_url: str | None = None
        self.protocol_version: str = LEGACY_SSE_PROTOCOL

    def _start_stream(self) -> None:
        req = Request(
            self.url,
            method="GET",
            headers={
                "User-Agent": "TzoneMCPClient/2.0",
                **self.base_headers,
                "Accept": "text/event-stream",
                "Cache-Control": "no-cache",
            },
        )
        try:
            self._sse_resp = open_safe_url(
                req,
                timeout=self.timeout,
                _allow_loopback_test=self._allow_loopback_test,
            )
        except (HTTPError, URLError) as exc:
            raise MCPClientError(f"Failed to open MCP SSE stream: {exc}") from exc

        ctype = (self._sse_resp.headers.get_content_type() or "").lower()
        if ctype != "text/event-stream":
            self._sse_resp.close()
            raise MCPClientError(f"Expected text/event-stream for legacy SSE MCP, got '{ctype}'.")

        self._reader_thread = threading.Thread(target=self._read_loop, daemon=True)
        self._reader_thread.start()

        try:
            raw_ep = self._endpoint_q.get(timeout=min(12.0, self.timeout))
        except queue.Empty as exc:
            self.close()
            raise MCPClientError("Timed out waiting for 'event: endpoint' on MCP SSE stream.") from exc

        resolved_post = urljoin(self.url, raw_ep.strip())
        # Enforce same-origin + SSRF validation on server-advertised POST endpoint
        orig_parsed = urlparse(self.url)
        post_parsed = urlparse(resolved_post)
        if (orig_parsed.scheme, orig_parsed.netloc) != (post_parsed.scheme, post_parsed.netloc):
            self.close()
            raise SSRFBlockedError(
                f"MCP SSE server advertised cross-origin endpoint '{resolved_post}', blocked for security."
            )
        self.post_url = validate_outbound_url(resolved_post, _allow_loopback_test=self._allow_loopback_test)

    def _read_loop(self) -> None:
        event_type = "message"
        data_lines: list[str] = []

        def _dispatch(ev_type: str, lines: list[str]) -> None:
            if not lines:
                return
            payload = "\n".join(lines).strip()
            if ev_type == "endpoint":
                try:
                    self._endpoint_q.put_nowait(payload)
                except queue.Full:
                    pass
                return
            if ev_type in ("message", ""):
                try:
                    parsed = json.loads(payload)
                except json.JSONDecodeError:
                    return
                items = parsed if isinstance(parsed, list) else [parsed]
                with self._cond:
                    for item in items:
                        if isinstance(item, dict) and item.get("id") is not None:
                            self._responses[str(item["id"])] = item
                    self._cond.notify_all()

        try:
            while not self._closed and self._sse_resp is not None:
                raw_line = self._sse_resp.readline()
                if not raw_line:
                    _dispatch(event_type, data_lines)
                    break
                line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                if not line:
                    _dispatch(event_type, data_lines)
                    event_type = "message"
                    data_lines.clear()
                    continue
                if line.startswith(":"):
                    continue
                if line.startswith("event:"):
                    event_type = line[6:].strip()
                elif line.startswith("data:"):
                    data_lines.append(line[5:].lstrip())
        except Exception:
            pass
        finally:
            with self._cond:
                self._closed = True
                self._cond.notify_all()

    def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if not self.post_url:
            raise MCPClientError("SSE session is not connected.")
        req_id = f"sse_{uuid.uuid4().hex[:10]}"
        rpc_body: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            rpc_body["params"] = params

        req = Request(
            self.post_url,
            data=json.dumps(rpc_body, ensure_ascii=False).encode("utf-8"),
            method="POST",
            headers={
                "User-Agent": "TzoneMCPClient/2.0",
                **self.base_headers,
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )
        direct_msg: dict[str, Any] | None = None
        try:
            resp = open_safe_url(req, timeout=self.timeout, _allow_loopback_test=self._allow_loopback_test)
            try:
                raw = resp.read().decode("utf-8", errors="replace").strip()
                if raw:
                    try:
                        maybe_json = json.loads(raw)
                        if isinstance(maybe_json, dict) and str(maybe_json.get("id")) == req_id:
                            direct_msg = maybe_json
                    except json.JSONDecodeError:
                        pass
            finally:
                resp.close()
        except (HTTPError, URLError) as exc:
            raise MCPClientError(f"MCP SSE POST failed for '{method}': {exc}") from exc

        msg = direct_msg
        if msg is None:
            deadline = time.monotonic() + self.timeout
            with self._cond:
                while req_id not in self._responses and not self._closed:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    self._cond.wait(timeout=remaining)
                msg = self._responses.pop(req_id, None)

        if msg is None:
            raise MCPClientError(f"Timed out waiting for MCP SSE response to '{method}'.")
        if "error" in msg and msg["error"] is not None:
            raise MCPClientError(f"MCP JSON-RPC error in '{method}': {msg['error']}")
        result = msg.get("result")
        return result if isinstance(result, dict) else {"value": result}

    def notify(self, method: str) -> None:
        if not self.post_url:
            return
        req = Request(
            self.post_url,
            data=json.dumps({"jsonrpc": "2.0", "method": method}).encode("utf-8"),
            method="POST",
            headers={
                "User-Agent": "TzoneMCPClient/2.0",
                **self.base_headers,
                "Content-Type": "application/json",
            },
        )
        try:
            resp = open_safe_url(req, timeout=8.0, _allow_loopback_test=self._allow_loopback_test)
            resp.close()
        except Exception:
            pass

    def initialize(self) -> dict[str, Any]:
        self._start_stream()
        init_res = self.request(
            "initialize",
            {
                "protocolVersion": LEGACY_SSE_PROTOCOL,
                "capabilities": {},
                "clientInfo": {"name": "tzone-agent", "version": "2.0.0"},
            },
        )
        negotiated = init_res.get("protocolVersion")
        if isinstance(negotiated, str) and negotiated.strip():
            self.protocol_version = negotiated.strip()
        self.notify("notifications/initialized")
        return init_res

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify_all()
        if self._sse_resp is not None:
            try:
                self._sse_resp.close()
            except Exception:
                pass
            self._sse_resp = None


class RemoteMCPClient:
    """High-level stateless/per-operation remote MCP client with transport auto-detection."""

    def __init__(self, media_store: MediaStore | None = None, *, timeout: float = 25.0) -> None:
        self.media_store = media_store
        self.timeout = float(timeout)

    def _connect(
        self,
        url: str,
        headers: dict[str, str],
        transport: str = "auto",
        *,
        _allow_loopback_test: bool = False,
    ) -> tuple[_StreamableHTTPSession | _LegacySSESession, str, dict[str, Any]]:
        validate_outbound_url(url, _allow_loopback_test=_allow_loopback_test)
        norm = (transport or "auto").strip().lower().replace("-", "_")
        resolved_headers = _resolve_mcp_headers(headers or {})

        if norm == "streamable_http":
            sess = _StreamableHTTPSession(
                url, resolved_headers, timeout=self.timeout, _allow_loopback_test=_allow_loopback_test
            )
            try:
                init_res = sess.initialize()
                return sess, "streamable_http", init_res
            except Exception:
                sess.close()
                raise

        if norm == "sse":
            sess_sse = _LegacySSESession(
                url, resolved_headers, timeout=self.timeout, _allow_loopback_test=_allow_loopback_test
            )
            try:
                init_res = sess_sse.initialize()
                return sess_sse, "sse", init_res
            except Exception:
                sess_sse.close()
                raise

        # Auto-detection: try modern Streamable HTTP (2025-03-26+) first, then fallback to Legacy HTTP+SSE (2024-11-05)
        streamable_err: Exception | None = None
        sess = _StreamableHTTPSession(
            url, resolved_headers, timeout=self.timeout, _allow_loopback_test=_allow_loopback_test
        )
        try:
            init_res = sess.initialize()
            return sess, "streamable_http", init_res
        except SSRFBlockedError:
            sess.close()
            raise
        except Exception as exc:
            streamable_err = exc
            sess.close()

        sess_sse = _LegacySSESession(
            url, resolved_headers, timeout=self.timeout, _allow_loopback_test=_allow_loopback_test
        )
        try:
            init_res = sess_sse.initialize()
            return sess_sse, "sse", init_res
        except SSRFBlockedError:
            sess_sse.close()
            raise
        except Exception as sse_exc:
            sess_sse.close()
            raise MCPClientError(
                f"Auto-detection failed for '{url}'. "
                f"Streamable HTTP error: {streamable_err}; Legacy SSE error: {sse_exc}"
            ) from sse_exc

    def discover_tools(
        self,
        *,
        url: str,
        headers: dict[str, str] | None = None,
        transport: str = "auto",
        _allow_loopback_test: bool = False,
    ) -> dict[str, Any]:
        """Connect, negotiate MCP protocol, and list all tools exposed by the remote server."""
        sess, detected_transport, init_res = self._connect(
            url, headers or {}, transport, _allow_loopback_test=_allow_loopback_test
        )
        try:
            all_tools: list[dict[str, Any]] = []
            cursor: str | None = None
            for _page in range(10):
                params = {"cursor": cursor} if cursor else None
                res = sess.request("tools/list", params)
                raw_tools = res.get("tools")
                if isinstance(raw_tools, list):
                    for t in raw_tools:
                        if not isinstance(t, dict) or not t.get("name"):
                            continue
                        schema = t.get("inputSchema")
                        if not isinstance(schema, dict):
                            schema = {"type": "object", "properties": {}}
                        if "type" not in schema:
                            schema = {"type": "object", **schema}
                        if "properties" not in schema or not isinstance(schema.get("properties"), dict):
                            schema = {**schema, "properties": {}}
                        all_tools.append(
                            {
                                "name": str(t["name"]),
                                "description": str(t.get("description") or ""),
                                "inputSchema": schema,
                            }
                        )
                next_cursor = res.get("nextCursor")
                if isinstance(next_cursor, str) and next_cursor.strip():
                    cursor = next_cursor.strip()
                else:
                    break

            return {
                "detected_transport": detected_transport,
                "protocol_version": sess.protocol_version,
                "server_info": init_res.get("serverInfo") or {},
                "tools": all_tools,
            }
        finally:
            sess.close()

    def call_tool(
        self,
        *,
        url: str,
        headers: dict[str, str] | None = None,
        transport: str = "auto",
        tool_name: str,
        arguments: dict[str, Any] | None = None,
        conversation_id: str | None = None,
        _allow_loopback_test: bool = False,
    ) -> dict[str, Any]:
        """Invoke `tools/call` on a remote MCP server and offload any returned media to `MediaStore`."""
        started = time.perf_counter()
        sess, detected_transport, _init_res = self._connect(
            url, headers or {}, transport, _allow_loopback_test=_allow_loopback_test
        )
        try:
            res = sess.request(
                "tools/call",
                {
                    "name": tool_name,
                    "arguments": arguments if isinstance(arguments, dict) else {},
                },
            )
        finally:
            sess.close()

        duration_ms = round((time.perf_counter() - started) * 1000, 1)
        is_error = bool(res.get("isError"))
        content_items = res.get("content")
        normalized_parts: list[Any] = []
        created_media: list[dict[str, Any]] = []

        if isinstance(content_items, list):
            for idx, item in enumerate(content_items):
                if not isinstance(item, dict):
                    normalized_parts.append(str(item))
                    continue
                item_type = str(item.get("type") or "").lower()
                if item_type == "text":
                    normalized_parts.append(str(item.get("text") or ""))
                elif item_type in ("image", "audio") and item.get("data") and self.media_store is not None:
                    mime = str(item.get("mimeType") or ("image/png" if item_type == "image" else "audio/wav"))
                    try:
                        stored = self.media_store.store_base64(
                            str(item["data"]),
                            filename=f"mcp_{tool_name}_{idx}",
                            mime_type=mime,
                            modality=item_type,
                            conversation_id=conversation_id,
                            source="mcp",
                        )
                        created_media.append(stored)
                        normalized_parts.append(
                            json.dumps(
                                {
                                    "media_id": stored["id"],
                                    "modality": stored["modality"],
                                    "mime_type": stored["mime_type"],
                                    "storage_uri": stored["storage_uri"],
                                    "instruction": (
                                        f"Call inspect_media(media_id_or_url='{stored['id']}', "
                                        f"prompt='...', modality='{stored['modality']}') to inspect this {stored['modality']}."
                                    ),
                                }
                            )
                        )
                    except Exception as exc:
                        normalized_parts.append(f"[MCP returned {item_type} ({mime}), failed to persist: {exc}]")
                elif item_type == "resource" and isinstance(item.get("resource"), dict):
                    res_obj = item["resource"]
                    if res_obj.get("blob") and self.media_store is not None:
                        mime = str(res_obj.get("mimeType") or "")
                        uri_name = str(res_obj.get("uri") or f"mcp_{tool_name}_{idx}")
                        try:
                            stored = self.media_store.store_base64(
                                str(res_obj["blob"]),
                                filename=uri_name,
                                mime_type=mime or None,
                                conversation_id=conversation_id,
                                source="mcp",
                            )
                            created_media.append(stored)
                            normalized_parts.append(
                                json.dumps(
                                    {
                                        "media_id": stored["id"],
                                        "modality": stored["modality"],
                                        "mime_type": stored["mime_type"],
                                        "storage_uri": stored["storage_uri"],
                                        "instruction": (
                                            f"Call inspect_media(media_id_or_url='{stored['id']}', "
                                            f"prompt='...', modality='{stored['modality']}') to inspect this media."
                                        ),
                                    }
                                )
                            )
                        except Exception:
                            normalized_parts.append(f"[MCP binary resource: {uri_name} ({mime})]")
                    elif res_obj.get("text"):
                        normalized_parts.append(str(res_obj["text"]))
                    else:
                        normalized_parts.append(json.dumps(res_obj, ensure_ascii=False)[:4000])
                else:
                    # Strip any huge inline base64 data if media_store wasn't set
                    safe_copy = {k: ("<omitted_binary>" if k in ("data", "blob") else v) for k, v in item.items()}
                    normalized_parts.append(json.dumps(safe_copy, ensure_ascii=False))
        else:
            normalized_parts.append(json.dumps(res, ensure_ascii=False)[:12000])

        structured = res.get("structuredContent")
        if structured is not None and not normalized_parts:
            normalized_parts.append(json.dumps(structured, ensure_ascii=False)[:12000])

        output_text = "\n".join(p for p in normalized_parts if p).strip()
        return {
            "ok": not is_error,
            "is_error": is_error,
            "detected_transport": detected_transport,
            "duration_ms": duration_ms,
            "output": output_text[:24000] if output_text else "(empty MCP tool output)",
            "media_assets": created_media,
        }
