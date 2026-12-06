"""Loopiter Multimodal AI HTTP/SSE Server.

Designed for Render Free Docker (`tzone-web`, 512MB RAM):
- Multi-threaded `ThreadingHTTPServer` (`daemon_threads = True`, `TCP_NODELAY` SSE)
- Cloudflare D1 (`tzone-db`) via REST API or Worker Gateway + `/tmp/tzone.db` SQLite fallback
- Strict zero-native-reasoning Nemotron 3.5 Super VL 120B + Nano Omni 30B (`inspect_media`)
- `fast` (2-call), `thinking` (4-stage + max 1 REVISE), and `ultra` (placeholder) modes
- Remote MCP client (Streamable HTTP 2025-03-26+ & SSE 2024-11-05) + Custom HTTP Webhook tools
- Hugging Face Storage Bucket + `hf-mount` media storage with streaming upload/download
"""
from __future__ import annotations

from email.parser import BytesParser
from email.policy import default as email_default_policy
import base64
import hashlib
import html
import io
import json
import os
import secrets
import re
import socket
import threading
import traceback
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, unquote, urlencode, urlparse
from urllib.request import Request, urlopen

from agent_engine import REASONING_MODES, AgentEngine
from custom_tools import execute_custom_http_tool, validate_custom_tool_definition
from db import TzoneDatabase
from mcp_client import MCPClientError, RemoteMCPClient, parse_mcp_servers_import
from media_store import DEFAULT_MAX_MEDIA_BYTES, MediaStore
from nvidia_nemotron import (
    GLOBAL_NIM_PACER,
    NANO_OMNI_MODEL,
    NVIDIAAPIError,
    SUPER_VL_MAX_TOKENS_LIMIT,
    SUPER_VL_MODEL,
)
from security import (
    SSRFBlockedError,
    sign_media_access,
    validate_outbound_url,
    verify_media_access,
    open_safe_url,
)

UI_ORIGIN = os.environ.get("UI_ORIGIN", "https://tzone-ui.onrender.com").strip().rstrip("/")
EXTRA_ORIGINS = {
    o.strip().rstrip("/")
    for o in os.environ.get("ALLOWED_ORIGINS", "").split(",")
    if o.strip()
}
MODEL_NAME = SUPER_VL_MODEL
# Shared access password (defaults to "okok" for existing Loopiter compatibility, configurable via env).
ACCESS_PASSWORD = os.environ.get("ACCESS_PASSWORD", "").strip()
if not ACCESS_PASSWORD:
    if os.environ.get("RENDER") or os.environ.get("RENDER_SERVICE_ID"):
        raise RuntimeError("ACCESS_PASSWORD must be configured on Render.")
    ACCESS_PASSWORD = "okok"  # Local-development compatibility only.

MAX_JSON_BODY_BYTES = 4 * 1024 * 1024

PROVIDER_MCP_PRESETS = {
    "vercel": {
        "name": "Vercel",
        "url": "https://mcp.vercel.com",
        "env": "VERCEL_MCP_TOKEN",
        "note": "Vercel MCP primarily uses OAuth; bearer-token access depends on your Vercel MCP account/client permissions.",
    },
    "cloudflare": {
        "name": "Cloudflare",
        "url": "https://mcp.cloudflare.com/mcp",
        "env": "CLOUDFLARE_MCP_TOKEN",
        "note": "Use a Cloudflare API token with only the permissions required by the tools you want to use.",
    },
    "render": {
        "name": "Render",
        "url": "https://mcp.render.com/mcp",
        "env": "RENDER_MCP_TOKEN",
        "note": "Use a Render API key. The key is sent as a Bearer token from the backend.",
    },
    "huggingface": {
        "name": "Hugging Face",
        "url": "https://huggingface.co/mcp",
        "env": "HF_MCP_TOKEN",
        "note": "Hugging Face may use its browser sign-in flow; bearer-token support can vary by MCP auth configuration.",
    },
}


def _github_oauth_redirect_uri() -> str:
    configured = os.environ.get("GITHUB_OAUTH_REDIRECT_URI", "").strip()
    if configured:
        return configured
    public_base = (os.environ.get("RENDER_EXTERNAL_URL") or "https://tzone-web.onrender.com").strip().rstrip("/")
    return f"{public_base}/api/oauth/github/callback"


def _fetch_oauth_json(url: str, *, allow_loopback_test: bool = False) -> dict[str, Any]:
    clean_url = validate_outbound_url(url, _allow_loopback_test=allow_loopback_test)
    if urlparse(clean_url).scheme != "https":
        raise ValueError("OAuth discovery endpoints must use HTTPS.")
    request = Request(
        clean_url,
        headers={"Accept": "application/json", "User-Agent": "Loopiter-MCP-OAuth"},
    )
    with open_safe_url(request, timeout=15, _allow_loopback_test=allow_loopback_test) as response:
        payload = json.loads(response.read(131072).decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("OAuth discovery endpoint returned an invalid JSON document.")
    return payload


def _github_mcp_oauth_metadata(
    mcp_url: str, *, allow_loopback_test: bool = False
) -> dict[str, Any]:
    """Discover the authorization server advertised by GitHub's MCP 401 challenge."""
    clean_mcp_url = validate_outbound_url(mcp_url, _allow_loopback_test=allow_loopback_test)
    init_body = {
        "jsonrpc": "2.0",
        "id": "loopiter-oauth-discovery",
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "loopiter-agent", "version": "2.0.0"},
        },
    }
    request = Request(
        clean_mcp_url,
        data=json.dumps(init_body).encode("utf-8"),
        method="POST",
        headers={
            "User-Agent": "LoopiterMCPClient/2.0",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2025-03-26",
        },
    )
    try:
        with open_safe_url(request, timeout=15, _allow_loopback_test=allow_loopback_test) as response:
            raise ValueError(
                f"GitHub MCP returned HTTP {response.status} without requesting authorization."
            )
    except HTTPError as exc:
        if exc.code != 401:
            raise ValueError(f"GitHub MCP OAuth discovery expected HTTP 401, got HTTP {exc.code}.") from exc
        challenge = exc.headers.get("WWW-Authenticate", "")

    attrs: dict[str, str] = {}
    for match in re.finditer(
        r'([A-Za-z0-9_-]+)\s*=\s*(?:"([^"]*)"|([^,\s]+))',
        challenge,
    ):
        attrs[match.group(1).lower()] = match.group(2) or match.group(3)
    resource_match = re.search(
        r'resource_metadata\s*=\s*"?([^",\s]+)"?',
        challenge,
        flags=re.IGNORECASE,
    )
    if not resource_match:
        raise ValueError(
            "GitHub MCP returned 401 without a resource_metadata URL in WWW-Authenticate; "
            "Loopiter cannot safely identify the authorization server."
        )
    resource_metadata_url = resource_match.group(1)
    resource_metadata = _fetch_oauth_json(
        resource_metadata_url, allow_loopback_test=allow_loopback_test
    )
    issuers = resource_metadata.get("authorization_servers")
    if not isinstance(issuers, list) or not issuers or not isinstance(issuers[0], str):
        raise ValueError("GitHub OAuth protected-resource metadata did not list an authorization server.")

    issuer = issuers[0].rstrip("/")
    parsed_issuer = urlparse(issuer)
    if parsed_issuer.scheme != "https" or not parsed_issuer.netloc:
        raise ValueError("GitHub OAuth issuer must be an HTTPS URL.")
    issuer_origin = f"{parsed_issuer.scheme}://{parsed_issuer.netloc}"
    issuer_path = parsed_issuer.path.rstrip("/")
    metadata_urls = [
        f"{issuer_origin}/.well-known/oauth-authorization-server{issuer_path}",
        f"{issuer}/.well-known/openid-configuration",
        f"{issuer_origin}/.well-known/openid-configuration{issuer_path}",
    ]
    authorization_metadata = None
    last_error: Exception | None = None
    for metadata_url in metadata_urls:
        try:
            authorization_metadata = _fetch_oauth_json(
                metadata_url, allow_loopback_test=allow_loopback_test
            )
            break
        except Exception as exc:
            last_error = exc
    if not authorization_metadata:
        raise ValueError(
            f"Could not load GitHub authorization-server metadata: {last_error or 'no metadata endpoint found'}"
        )

    authorization_endpoint = authorization_metadata.get("authorization_endpoint")
    token_endpoint = authorization_metadata.get("token_endpoint")
    if not isinstance(authorization_endpoint, str) or not isinstance(token_endpoint, str):
        raise ValueError("GitHub OAuth metadata is missing authorization_endpoint or token_endpoint.")
    for endpoint in (authorization_endpoint, token_endpoint):
        validate_outbound_url(endpoint, _allow_loopback_test=allow_loopback_test)
        if urlparse(endpoint).scheme != "https":
            raise ValueError("GitHub OAuth endpoints must use HTTPS.")

    scopes = attrs.get("scope") or os.environ.get("GITHUB_OAUTH_SCOPES", "repo read:org read:user").strip()
    resource = resource_metadata.get("resource") or clean_mcp_url
    return {
        "issuer": issuer,
        "authorization_endpoint": authorization_endpoint,
        "token_endpoint": token_endpoint,
        "resource": resource,
        "scope": scopes,
        "token_auth_methods": authorization_metadata.get("token_endpoint_auth_methods_supported") or [],
    }


class LimitedStream(io.RawIOBase):
    """Wraps `rfile` to read exact `Content-Length` bytes without blocking on keep-alive sockets."""

    def __init__(self, raw_stream: Any, remaining: int) -> None:
        self._raw = raw_stream
        self._remaining = max(0, int(remaining))

    def readable(self) -> bool:
        return True

    def read(self, size: int = -1) -> bytes:
        if self._remaining <= 0:
            return b""
        to_read = self._remaining if (size is None or size < 0) else min(size, self._remaining)
        chunk = self._raw.read(to_read)
        if not chunk:
            self._remaining = 0
            return b""
        self._remaining -= len(chunk)
        return chunk


def _is_allowed_origin(origin: str | None) -> bool:
    if not origin:
        return False
    clean = origin.strip().rstrip("/")
    return clean == UI_ORIGIN or clean in EXTRA_ORIGINS


def create_app_services(
    *,
    db: TzoneDatabase | None = None,
    media_store: MediaStore | None = None,
    mcp_client: RemoteMCPClient | None = None,
    _allow_loopback_test: bool = False,
) -> dict[str, Any]:
    active_db = db or TzoneDatabase()
    active_db.init_schema()
    active_media = media_store or MediaStore(active_db)
    active_mcp = mcp_client or RemoteMCPClient(media_store=active_media)
    active_engine = AgentEngine(
        active_db,
        active_media,
        active_mcp,
        _allow_loopback_test=_allow_loopback_test,
    )
    return {
        "db": active_db,
        "media_store": active_media,
        "mcp_client": active_mcp,
        "agent_engine": active_engine,
        "_allow_loopback_test": _allow_loopback_test,
    }


def _decorate_media_asset(asset: dict[str, Any]) -> dict[str, Any]:
    sig, exp = sign_media_access(asset["id"], ACCESS_PASSWORD)
    return {
        **asset,
        "preview_path": f"/api/media/{asset['id']}/content?sig={sig}&exp={exp}",
    }


def _decorate_conversation(conv: dict[str, Any]) -> dict[str, Any]:
    if not conv:
        return conv
    out = dict(conv)
    if isinstance(out.get("media_assets"), list):
        out["media_assets"] = [_decorate_media_asset(m) for m in out["media_assets"]]
    return out


class TzoneHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        RequestHandlerClass: type[BaseHTTPRequestHandler],
        services: dict[str, Any] | None = None,
    ) -> None:
        self.services = services or create_app_services()
        super().__init__(server_address, RequestHandlerClass)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    @property
    def svc(self) -> dict[str, Any]:
        return getattr(self.server, "services")

    @property
    def db(self) -> TzoneDatabase:
        return self.svc["db"]

    @property
    def media_store(self) -> MediaStore:
        return self.svc["media_store"]

    @property
    def mcp_client(self) -> RemoteMCPClient:
        return self.svc["mcp_client"]

    @property
    def agent_engine(self) -> AgentEngine:
        return self.svc["agent_engine"]

    @property
    def allow_loopback_test(self) -> bool:
        return bool(self.svc.get("_allow_loopback_test", False))

    def log_message(self, fmt: str, *args: Any) -> None:
        # OAuth callback URLs contain short-lived authorization codes and state values.
        if self.path.startswith("/api/oauth/github/callback"):
            print(
                f"{self.address_string()} - - [{self.log_date_time_string()}] GitHub OAuth callback",
                flush=True,
            )
            return
        super().log_message(fmt, *args)

    def send_cors_headers(self) -> None:
        origin = self.headers.get("Origin")
        if _is_allowed_origin(origin):
            self.send_header("Access-Control-Allow-Origin", origin.strip().rstrip("/"))
            self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, PATCH, DELETE, OPTIONS")
        self.send_header(
            "Access-Control-Allow-Headers",
            "Content-Type, X-Tzone-Password, X-Filename, X-Mime-Type, X-Modality, X-Conversation-Id",
        )

    def send_json(self, status: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_cors_headers()
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()

    def send_html(self, status: int, html: str) -> None:
        body = html.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_cors_headers()
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()

    def read_payload(self, max_bytes: int = MAX_JSON_BODY_BYTES) -> dict[str, Any] | None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.send_json(400, {"error": "Invalid Content-Length header."})
            return None
        if length < 1 or length > max_bytes:
            self.send_json(400, {"error": "Request body is missing or too large."})
            return None
        try:
            raw = self.rfile.read(length)
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self.send_json(400, {"error": "Request body must be valid UTF-8 JSON."})
            return None
        if not isinstance(payload, dict):
            self.send_json(400, {"error": "Request body must be a JSON object."})
            return None
        return payload

    def authorized(self, payload: dict[str, Any] | None = None) -> bool:
        supplied = self.headers.get("X-Tzone-Password", "")
        if payload is not None and "password" in payload:
            supplied = payload.get("password", supplied)
        return isinstance(supplied, str) and supplied == ACCESS_PASSWORD

    def require_auth(self) -> bool:
        if not self.authorized():
            self.send_json(401, {"error": "Access denied. Enter the correct password."})
            return False
        return True

    def _status_payload(self) -> dict[str, Any]:
        return {
            "status": "ok",
            "service": "tzone-backend",
            "db": self.db.status_info(),
            "media": self.media_store.status_info(),
            "models": {
                "main": {
                    "id": SUPER_VL_MODEL,
                    "reasoning_effort": "none",
                    "enable_thinking": False,
                    "max_tokens_limit": SUPER_VL_MAX_TOKENS_LIMIT,
                    "tool_choice": "auto",
                },
                "perception": {
                    "id": NANO_OMNI_MODEL,
                    "reasoning_budget": -1,
                    "enable_thinking": False,
                    "exposed_as_tool": "inspect_media",
                },
                "nvidia_api_key_configured": bool(os.environ.get("NVIDIA_API_KEY")),
                "rpm_limit": GLOBAL_NIM_PACER.max_requests,
                "rpm_window_used": GLOBAL_NIM_PACER.current_window_count(),
            },
            "reasoning_modes": list(REASONING_MODES),
            "github_oauth_configured": bool(os.environ.get("GITHUB_OAUTH_CLIENT_ID") and os.environ.get("GITHUB_OAUTH_CLIENT_SECRET")),
            "github_oauth_redirect_uri": _github_oauth_redirect_uri(),
        }

    # ------------------------------------------------------------------
    # HTTP Verbs
    # ------------------------------------------------------------------
    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self.send_cors_headers()
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = parse_qs(parsed.query)

        if path == "/":
            index_file = os.path.join(os.path.dirname(__file__), "index.html")
            if os.path.isfile(index_file):
                with open(index_file, "r", encoding="utf-8") as f:
                    self.send_html(200, f.read())
            else:
                self.send_html(200, "<h1>Loopiter Backend Running</h1>")
            return

        if path == "/api/oauth/github/callback":
            self._handle_github_oauth_callback(query)
            return

        if path == "/api/health":
            self.send_json(
                200,
                {
                    "status": "ok",
                    "service": "tzone-backend",
                    "db_mode": self.db.active_mode,
                    "media_mode": self.media_store.status_info()["active_mode"],
                },
            )
            return

        # Media binary streaming supports either X-Tzone-Password OR short-lived HMAC query params
        if path.startswith("/api/media/") and path.endswith("/content"):
            parts = path.split("/")
            if len(parts) == 5:
                media_id = parts[3]
                sig = (query.get("sig") or [""])[0]
                exp = (query.get("exp") or [""])[0]
                if not (self.authorized() or verify_media_access(media_id, sig, exp, ACCESS_PASSWORD)):
                    self.send_json(401, {"error": "Unauthorized media access."})
                    return
                self._handle_stream_media_content(media_id)
                return

        if not self.require_auth():
            return

        if path == "/api/status":
            self.send_json(200, self._status_payload())
            return

        if path == "/api/conversations":
            convs = self.db.list_conversations()
            self.send_json(200, {"conversations": convs})
            return

        if path.startswith("/api/conversations/"):
            conv_id = path.split("/", 3)[3]
            conv = self.db.get_conversation(conv_id)
            if not conv:
                self.send_json(404, {"error": "Conversation not found."})
                return
            self.send_json(200, {"conversation": _decorate_conversation(conv)})
            return

        if path.startswith("/api/media/"):
            media_id = path.split("/", 3)[3]
            asset = self.db.get_media_asset(media_id)
            if not asset:
                self.send_json(404, {"error": "Media asset not found."})
                return
            self.send_json(200, {"media": _decorate_media_asset(asset)})
            return

        if path == "/api/mcp-servers":
            servers = self.db.list_mcp_servers(include_raw_secrets=False)
            self.send_json(200, {"mcp_servers": servers})
            return

        if path == "/api/custom-tools":
            tools = self.db.list_custom_tools(include_raw_secrets=False)
            self.send_json(200, {"custom_tools": tools})
            return

        self.send_json(404, {"error": "Not found"})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"

        if path == "/api/auth":
            payload = self.read_payload()
            if payload is None:
                return
            if self.authorized(payload):
                self.send_json(200, {"authorized": True, "status": self._status_payload()})
            else:
                self.send_json(401, {"error": "Incorrect password."})
            return

        if not self.require_auth():
            return

        if path.startswith("/api/mcp-servers/") and path.endswith("/oauth/start"):
            parts = path.split("/")
            if len(parts) == 6:
                payload = self.read_payload()
                if payload is None:
                    return
                self._handle_start_github_oauth(unquote(parts[3]))
                return

        if path == "/api/media/upload":
            self._handle_media_upload()
            return

        if path == "/api/chat/stream":
            payload = self.read_payload()
            if payload is None:
                return
            self._handle_chat_stream(payload)
            return

        if path == "/api/chat":
            payload = self.read_payload()
            if payload is None:
                return
            self._handle_chat_sync(payload)
            return

        if path == "/api/conversations":
            payload = self.read_payload()
            if payload is None:
                return
            conv = self.db.create_conversation(
                title=str(payload.get("title") or "New Conversation"),
                reasoning_mode=str(payload.get("reasoning_mode") or "fast"),
                system_prompt=str(payload.get("system_prompt") or ""),
                metadata=payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {},
            )
            self.send_json(201, {"conversation": conv})
            return

        if path == "/api/mcp-servers/providers":
            payload = self.read_payload()
            if payload is None:
                return
            self._handle_setup_provider_mcp(payload)
            return

        if path == "/api/mcp-servers":
            payload = self.read_payload()
            if payload is None:
                return
            self._handle_upsert_mcp_server(payload)
            return

        if path == "/api/mcp-servers/import":
            payload = self.read_payload()
            if payload is None:
                return
            self._handle_import_mcp_servers(payload)
            return

        if path.startswith("/api/mcp-servers/") and path.endswith("/discover"):
            parts = path.split("/")
            if len(parts) == 5:
                self._handle_discover_mcp_server(parts[3])
                return

        if path.startswith("/api/mcp-servers/") and path.endswith("/test-tool"):
            parts = path.split("/")
            if len(parts) == 5:
                payload = self.read_payload()
                if payload is None:
                    return
                self._handle_test_mcp_tool(parts[3], payload)
                return

        if path == "/api/custom-tools":
            payload = self.read_payload()
            if payload is None:
                return
            self._handle_upsert_custom_tool(payload)
            return

        if path == "/api/custom-tools/preview-test":
            payload = self.read_payload()
            if payload is None:
                return
            self._handle_preview_test_custom_tool(payload)
            return

        if path.startswith("/api/custom-tools/") and path.endswith("/test"):
            parts = path.split("/")
            if len(parts) == 5:
                payload = self.read_payload()
                if payload is None:
                    return
                self._handle_test_saved_custom_tool(parts[3], payload)
                return

        self.send_json(404, {"error": "Not found"})

    def do_PATCH(self) -> None:
        self._handle_modify()

    def do_PUT(self) -> None:
        self._handle_modify()

    def _handle_modify(self) -> None:
        if not self.require_auth():
            return
        path = urlparse(self.path).path.rstrip("/")
        payload = self.read_payload()
        if payload is None:
            return

        if path.startswith("/api/messages/"):
            message_id = unquote(path.split("/", 3)[3])
            content = payload.get("content")
            if not isinstance(content, str):
                self.send_json(400, {"error": "Message content must be text."})
                return
            try:
                conv = self.db.edit_user_message_and_truncate(message_id, content)
            except ValueError as exc:
                self.send_json(400, {"error": str(exc)})
                return
            if not conv:
                self.send_json(404, {"error": "Message not found."})
                return
            self.send_json(200, {"conversation": _decorate_conversation(conv)})
            return

        if path.startswith("/api/conversations/"):
            conv_id = path.split("/", 3)[3]
            updated = self.db.update_conversation(
                conv_id,
                title=payload.get("title"),
                reasoning_mode=payload.get("reasoning_mode"),
                system_prompt=payload.get("system_prompt"),
                metadata=payload.get("metadata") if isinstance(payload.get("metadata"), dict) else None,
            )
            if not updated:
                self.send_json(404, {"error": "Conversation not found."})
                return
            self.send_json(200, {"conversation": _decorate_conversation(updated)})
            return

        if path.startswith("/api/mcp-servers/"):
            server_id = path.split("/", 3)[3]
            existing = self.db.get_mcp_server(server_id, include_raw_secrets=True)
            if not existing:
                self.send_json(404, {"error": "MCP server not found."})
                return
            merged_payload = {
                "id": server_id,
                "name": payload.get("name", existing["name"]),
                "url": payload.get("url", existing["url"]),
                "transport": payload.get("transport", existing["transport"]),
                "headers": payload.get("headers", existing["headers"]),
                "enabled": payload.get("enabled", existing["enabled"]),
                "discover": payload.get("discover", False),
            }
            self._handle_upsert_mcp_server(merged_payload)
            return

        if path.startswith("/api/custom-tools/"):
            tool_id = path.split("/", 3)[3]
            existing = self.db.get_custom_tool(tool_id, include_raw_secrets=True)
            if not existing:
                self.send_json(404, {"error": "Custom tool not found."})
                return
            merged_payload = {
                "id": tool_id,
                "name": payload.get("name", existing["name"]),
                "description": payload.get("description", existing["description"]),
                "method": payload.get("method", existing["method"]),
                "url_template": payload.get("url_template", existing["url_template"]),
                "headers": payload.get("headers", existing["headers"]),
                "body_template": payload.get("body_template", existing["body_template"]),
                "parameters_schema": payload.get("parameters_schema", existing["parameters_schema"]),
                "response_extract_path": payload.get("response_extract_path", existing["response_extract_path"]),
                "timeout_seconds": payload.get("timeout_seconds", existing["timeout_seconds"]),
                "enabled": payload.get("enabled", existing["enabled"]),
            }
            self._handle_upsert_custom_tool(merged_payload)
            return

        self.send_json(404, {"error": "Not found"})

    def do_DELETE(self) -> None:
        if not self.require_auth():
            return
        path = urlparse(self.path).path.rstrip("/")

        if path.startswith("/api/conversations/"):
            conv_id = path.split("/", 3)[3]
            if self.db.delete_conversation(conv_id):
                self.send_json(200, {"deleted": True, "id": conv_id})
            else:
                self.send_json(404, {"error": "Conversation not found."})
            return

        if path.startswith("/api/mcp-servers/"):
            server_id = path.split("/", 3)[3]
            if self.db.delete_mcp_server(server_id):
                self.send_json(200, {"deleted": True, "id": server_id})
            else:
                self.send_json(404, {"error": "MCP server not found."})
            return

        if path.startswith("/api/custom-tools/"):
            tool_id = path.split("/", 3)[3]
            if self.db.delete_custom_tool(tool_id):
                self.send_json(200, {"deleted": True, "id": tool_id})
            else:
                self.send_json(404, {"error": "Custom tool not found."})
            return

        self.send_json(404, {"error": "Not found"})

    # ------------------------------------------------------------------
    # Media Handlers
    # ------------------------------------------------------------------
    def _handle_media_upload(self) -> None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.send_json(400, {"error": "Invalid Content-Length."})
            return

        max_upload = self.media_store.max_media_bytes + (2 * 1024 * 1024)
        if length < 1 or length > max_upload:
            self.send_json(
                413,
                {
                    "error": f"Upload missing or exceeds {self.media_store.max_media_bytes // (1024 * 1024)} MB limit."
                },
            )
            return

        ctype_full = self.headers.get("Content-Type", "application/octet-stream")
        ctype = ctype_full.split(";", 1)[0].strip().lower()
        conv_id = (self.headers.get("X-Conversation-Id") or "").strip() or None

        try:
            if ctype == "application/json":
                raw = self.rfile.read(length)
                data = json.loads(raw.decode("utf-8"))
                b64 = str(data.get("data_base64") or data.get("data") or "")
                if not b64:
                    self.send_json(400, {"error": "Missing 'data_base64' in JSON upload."})
                    return
                asset = self.media_store.store_base64(
                    b64,
                    filename=str(data.get("filename") or "upload"),
                    mime_type=str(data.get("mime_type") or "") or None,
                    modality=str(data.get("modality") or "") or None,
                    conversation_id=str(data.get("conversation_id") or conv_id or "") or None,
                    source="upload",
                )
                self.send_json(201, {"media": _decorate_media_asset(asset)})
                return

            if ctype == "multipart/form-data":
                raw_body = self.rfile.read(length)
                header_bytes = f"Content-Type: {ctype_full}\r\nMIME-Version: 1.0\r\n\r\n".encode("utf-8")
                msg = BytesParser(policy=email_default_policy).parsebytes(header_bytes + raw_body)
                del raw_body
                file_bytes: bytes | None = None
                fname = "upload"
                part_mime = None
                form_conv = conv_id
                for part in msg.iter_parts():
                    disp_params = dict(part.get_params(header="content-disposition") or [])
                    field_name = disp_params.get("name", "")
                    part_filename = part.get_filename()
                    if part_filename or field_name == "file":
                        fname = part_filename or fname
                        part_mime = part.get_content_type()
                        file_bytes = part.get_payload(decode=True)
                    elif field_name == "conversation_id":
                        val = part.get_payload(decode=True)
                        if val:
                            form_conv = val.decode("utf-8", errors="ignore").strip() or form_conv
                if not file_bytes:
                    self.send_json(400, {"error": "Multipart upload missing 'file' field."})
                    return
                asset = self.media_store.store_bytes(
                    file_bytes,
                    filename=fname,
                    mime_type=part_mime,
                    conversation_id=form_conv,
                    source="upload",
                )
                del file_bytes
                self.send_json(201, {"media": _decorate_media_asset(asset)})
                return

            # Preferred zero-RAM path: direct binary stream body (`fetch(url, { body: file })`)
            raw_fname = unquote(self.headers.get("X-Filename", "upload"))
            override_mime = (self.headers.get("X-Mime-Type") or "").strip() or ctype
            modality = (self.headers.get("X-Modality") or "").strip() or None
            limited = LimitedStream(self.rfile, length)
            asset = self.media_store.store_stream(
                limited,  # type: ignore[arg-type]
                filename=raw_fname,
                mime_type=override_mime,
                modality=modality,
                conversation_id=conv_id,
                source="upload",
            )
            # Drain any residual bytes if early stop
            while limited.read(65536):
                pass
            self.send_json(201, {"media": _decorate_media_asset(asset)})
        except ValueError as exc:
            self.send_json(400, {"error": str(exc)})
        except Exception as exc:
            print(f"[MediaUpload] Failed: {exc}", flush=True)
            self.send_json(500, {"error": f"Media upload failed: {exc}"})

    def _handle_stream_media_content(self, media_id: str) -> None:
        try:
            asset, chunk_iter = self.media_store.iter_media_chunks(media_id)
        except FileNotFoundError:
            self.send_json(404, {"error": "Media file not found."})
            return
        except Exception as exc:
            self.send_json(500, {"error": f"Failed to retrieve media: {exc}"})
            return

        size = int(asset.get("size_bytes") or 0)
        self.send_response(200)
        self.send_header("Content-Type", asset.get("mime_type") or "application/octet-stream")
        if size > 0:
            self.send_header("Content-Length", str(size))
        self.send_header("Accept-Ranges", "none")
        self.send_header("Cache-Control", "private, max-age=3600")
        self.send_cors_headers()
        self.end_headers()
        try:
            for chunk in chunk_iter:
                self.wfile.write(chunk)
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass

    # ------------------------------------------------------------------
    # MCP & Custom Tool Handlers
    # ------------------------------------------------------------------
    def _github_oauth_result_page(
        self, *, success: bool, message: str, login: str = "", status: int = 200
    ) -> None:
        payload = json.dumps(
            {
                "type": "tzone-github-oauth",
                "success": success,
                "login": login,
                "message": message,
            },
            ensure_ascii=False,
        ).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
        target_origin = json.dumps(UI_ORIGIN)
        title = "GitHub connected" if success else "GitHub connection not completed"
        page = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title} · Loopiter</title>
<style>body{{margin:0;min-height:100vh;display:grid;place-items:center;background:#0b1118;color:#e5edf5;font:15px system-ui,sans-serif}}
main{{max-width:460px;margin:24px;padding:28px;border:1px solid #273443;border-radius:16px;background:#111b26}}
h1{{font-size:22px;margin:0 0 10px}}p{{color:#b4c1ce;line-height:1.55}}a{{color:#5eead4}}</style></head>
<body><main><h1>{title}</h1><p>{html.escape(message)}</p><p>You can close this window and return to Loopiter.</p>
<a href="{html.escape(UI_ORIGIN, quote=True)}" target="_blank" rel="noopener noreferrer">Return to Loopiter</a></main>
<script>
try {{
  if (window.opener) {{
    window.opener.postMessage({payload}, {target_origin});
    window.close();
  }}
}} catch (_e) {{}}
</script></body></html>"""
        self.send_html(status, page)

    def _handle_start_github_oauth(self, server_id: str) -> None:
        client_id = os.environ.get("GITHUB_OAUTH_CLIENT_ID", "").strip()
        client_secret = os.environ.get("GITHUB_OAUTH_CLIENT_SECRET", "").strip()
        if not client_id or not client_secret:
            self.send_json(
                503,
                {
                    "error": (
                        "GitHub OAuth is not configured yet. Add GITHUB_OAUTH_CLIENT_ID and "
                        "GITHUB_OAUTH_CLIENT_SECRET to the Loopiter backend Render service."
                    ),
                    "callback_url": _github_oauth_redirect_uri(),
                },
            )
            return

        server = self.db.get_mcp_server(server_id, include_raw_secrets=True)
        if not server:
            self.send_json(404, {"error": "MCP server not found."})
            return
        parsed = urlparse(server.get("url") or "")
        if (
            parsed.scheme != "https"
            or parsed.hostname != "api.githubcopilot.com"
            or parsed.path.rstrip("/") != "/mcp"
        ):
            self.send_json(400, {"error": "GitHub OAuth is only enabled for https://api.githubcopilot.com/mcp/."})
            return

        try:
            oauth_metadata = _github_mcp_oauth_metadata(
                server["url"], allow_loopback_test=self.allow_loopback_test
            )
        except (HTTPError, URLError, TimeoutError, ValueError, SSRFBlockedError) as exc:
            self.send_json(502, {"error": f"Could not discover GitHub OAuth endpoints: {exc}"})
            return

        state = secrets.token_urlsafe(32)
        code_verifier = secrets.token_urlsafe(64)
        code_challenge = base64.urlsafe_b64encode(
            hashlib.sha256(code_verifier.encode("ascii")).digest()
        ).rstrip(b"=").decode("ascii")
        expires_at = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat().replace("+00:00", "Z")
        self.db.create_github_oauth_state(state, server_id, code_verifier, expires_at)

        redirect_uri = _github_oauth_redirect_uri()
        params = {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "scope": oauth_metadata["scope"],
            "state": state,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            "resource": oauth_metadata["resource"],
        }
        authorization_url = oauth_metadata["authorization_endpoint"] + "?" + urlencode(params)
        self.send_json(200, {"authorization_url": authorization_url})

    def _handle_github_oauth_callback(self, query: dict[str, list[str]]) -> None:
        state = (query.get("state") or [""])[0]
        code = (query.get("code") or [""])[0]
        oauth_error = (query.get("error") or [""])[0]
        if not state or len(state) > 256:
            self._github_oauth_result_page(
                success=False, status=400, message="The authorization state is missing or invalid. Start again from Loopiter."
            )
            return

        saved_state = self.db.consume_github_oauth_state(state)
        if not saved_state:
            self._github_oauth_result_page(
                success=False, status=400, message="This sign-in request has expired or was already used. Start again from Loopiter."
            )
            return
        if oauth_error:
            self._github_oauth_result_page(
                success=False, status=400, message="GitHub authorization was cancelled or denied."
            )
            return
        if not code or len(code) > 2048:
            self._github_oauth_result_page(
                success=False, status=400, message="GitHub did not return a valid authorization code. Start again from Loopiter."
            )
            return

        client_id = os.environ.get("GITHUB_OAUTH_CLIENT_ID", "").strip()
        client_secret = os.environ.get("GITHUB_OAUTH_CLIENT_SECRET", "").strip()
        if not client_id or not client_secret:
            self._github_oauth_result_page(
                success=False, status=503, message="GitHub OAuth is not configured on the Loopiter backend."
            )
            return

        server = self.db.get_mcp_server(saved_state["server_id"], include_raw_secrets=True)
        if not server or (server.get("url") or "").rstrip("/") != "https://api.githubcopilot.com/mcp":
            self._github_oauth_result_page(
                success=False, status=404, message="The GitHub MCP server was removed or changed. Re-add it in Loopiter and connect again."
            )
            return

        try:
            oauth_metadata = _github_mcp_oauth_metadata(
                server["url"], allow_loopback_test=self.allow_loopback_test
            )
        except (HTTPError, URLError, TimeoutError, ValueError, SSRFBlockedError):
            self._github_oauth_result_page(
                success=False, status=502, message="Loopiter could not rediscover GitHub's OAuth token endpoint. Start the connection again."
            )
            return

        redirect_uri = _github_oauth_redirect_uri()
        token_params = {
            "client_id": client_id,
            "client_secret": client_secret,
            "code": code,
            "redirect_uri": redirect_uri,
            "code_verifier": saved_state["code_verifier"],
            "resource": oauth_metadata["resource"],
        }
        token_request = Request(
            oauth_metadata["token_endpoint"],
            data=urlencode(token_params).encode("utf-8"),
            headers={
                "Accept": "application/json",
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": "Loopiter-MCP-OAuth",
            },
            method="POST",
        )
        try:
            with open_safe_url(token_request, timeout=20, _allow_loopback_test=self.allow_loopback_test) as response:
                token_payload = json.loads(response.read(65536).decode("utf-8"))
        except (HTTPError, URLError, TimeoutError, ValueError, json.JSONDecodeError):
            self._github_oauth_result_page(
                success=False, status=502, message="GitHub token exchange failed. Check the OAuth App credentials and callback URL, then try again."
            )
            return

        access_token = token_payload.get("access_token") if isinstance(token_payload, dict) else None
        if not isinstance(access_token, str) or not access_token.strip():
            self._github_oauth_result_page(
                success=False, status=502, message="GitHub did not issue an access token. Check the OAuth App settings and try again."
            )
            return

        user_request = Request(
            "https://api.github.com/user",
            headers={
                "Authorization": f"Bearer {access_token}",
                "Accept": "application/vnd.github+json",
                "User-Agent": "Loopiter-MCP-OAuth",
            },
        )
        try:
            with urlopen(user_request, timeout=20) as response:
                github_user = json.loads(response.read(65536).decode("utf-8"))
        except (HTTPError, URLError, TimeoutError, ValueError, json.JSONDecodeError):
            self._github_oauth_result_page(
                success=False, status=502, message="GitHub issued a token, but Loopiter could not verify the GitHub account."
            )
            return

        login = str(github_user.get("login") or "").strip()[:80]
        headers = dict(server.get("headers") or {})
        headers["Authorization"] = f"Bearer {access_token.strip()}"
        self.db.upsert_mcp_server(
            server_id=server["id"],
            name=server["name"],
            url=server["url"],
            transport=server.get("transport") or "auto",
            headers=headers,
            enabled=bool(server.get("enabled", True)),
        )

        discovery_message = "GitHub authorization was saved. Refresh tools in Loopiter if they are not listed yet."
        try:
            disc = self.mcp_client.discover_tools(
                url=server["url"],
                headers=headers,
                transport=server.get("transport") or "auto",
                _allow_loopback_test=self.allow_loopback_test,
            )
            self.db.update_mcp_discovery(
                server["id"],
                detected_transport=disc.get("detected_transport"),
                protocol_version=disc.get("protocol_version"),
                tools=disc.get("tools") or [],
                status="ok",
            )
            discovery_message = f"Connected as @{login}. GitHub tools have been discovered."
        except (MCPClientError, SSRFBlockedError, ValueError) as exc:
            self.db.update_mcp_discovery(
                server["id"],
                detected_transport=server.get("detected_transport"),
                protocol_version=server.get("protocol_version"),
                tools=None,
                status="error",
                error=str(exc),
            )

        self._github_oauth_result_page(
            success=True,
            login=login,
            message=discovery_message,
        )

    def _handle_setup_provider_mcp(self, payload: dict[str, Any]) -> None:
        provider = str(payload.get("provider") or "").strip().lower()
        preset = PROVIDER_MCP_PRESETS.get(provider)
        if not preset:
            self.send_json(400, {"error": "Choose Vercel, Cloudflare, Render, or Hugging Face."})
            return

        env_name = preset["env"]
        token = os.environ.get(env_name, "").strip()
        configured = bool(token and token != ".")
        secret_ref = "${TZONE_ENV:" + env_name + "}"
        try:
            saved = self.db.upsert_mcp_server(
                name=preset["name"],
                url=preset["url"],
                transport="streamable_http",
                headers={"Authorization": "Bearer " + secret_ref},
                enabled=configured,
            )
            if configured:
                try:
                    discovery = self.mcp_client.discover_tools(
                        url=preset["url"],
                        headers={"Authorization": "Bearer " + secret_ref},
                        transport="streamable_http",
                        _allow_loopback_test=self.allow_loopback_test,
                    )
                    saved = self.db.update_mcp_discovery(
                        saved["id"],
                        detected_transport=discovery.get("detected_transport"),
                        protocol_version=discovery.get("protocol_version"),
                        tools=discovery.get("tools") or [],
                        status="ok",
                    ) or saved
                    message = f"{preset['name']} credential found and MCP discovery succeeded."
                except Exception as exc:
                    saved = self.db.update_mcp_discovery(
                        saved["id"],
                        detected_transport=None,
                        protocol_version=None,
                        tools=None,
                        status="error",
                        error=str(exc),
                    ) or saved
                    message = f"Credential found, but {preset['name']} MCP discovery failed: {exc}"
            else:
                saved = self.db.update_mcp_discovery(
                    saved["id"],
                    detected_transport=None,
                    protocol_version=None,
                    tools=None,
                    status="unknown",
                    error=f"Add {env_name} in Render, then run setup again.",
                ) or saved
                message = f"Added {preset['name']}. Paste a credential into Render variable {env_name}, then run setup again."
            self.send_json(
                200,
                {
                    "provider": provider,
                    "mcp_server": saved,
                    "configured": configured,
                    "env_variable": env_name,
                    "note": preset["note"],
                    "message": message,
                },
            )
        except (ValueError, SSRFBlockedError) as exc:
            self.send_json(400, {"error": str(exc)})

    def _handle_upsert_mcp_server(self, payload: dict[str, Any]) -> None:
        try:
            name = str(payload.get("name") or "").strip()
            url = str(payload.get("url") or "").strip()
            if not name or not url:
                self.send_json(400, {"error": "Both 'name' and remote 'url' are required."})
                return
            validate_outbound_url(url, _allow_loopback_test=self.allow_loopback_test)
            saved = self.db.upsert_mcp_server(
                server_id=str(payload["id"]) if payload.get("id") else None,
                name=name,
                url=url,
                transport=str(payload.get("transport") or "auto"),
                headers=payload.get("headers") if isinstance(payload.get("headers"), dict) else None,
                enabled=bool(payload.get("enabled", True)),
            )
            if payload.get("discover", True):
                raw_srv = self.db.get_mcp_server(saved["id"], include_raw_secrets=True)
                if raw_srv:
                    try:
                        disc = self.mcp_client.discover_tools(
                            url=raw_srv["url"],
                            headers=raw_srv.get("headers") or {},
                            transport=raw_srv.get("transport") or "auto",
                            _allow_loopback_test=self.allow_loopback_test,
                        )
                        saved = (
                            self.db.update_mcp_discovery(
                                saved["id"],
                                detected_transport=disc.get("detected_transport"),
                                protocol_version=disc.get("protocol_version"),
                                tools=disc.get("tools") or [],
                                status="ok",
                            )
                            or saved
                        )
                    except Exception as disc_exc:
                        saved = (
                            self.db.update_mcp_discovery(
                                saved["id"],
                                detected_transport=raw_srv.get("detected_transport"),
                                protocol_version=raw_srv.get("protocol_version"),
                                tools=None,
                                status="error",
                                error=str(disc_exc),
                            )
                            or saved
                        )
            self.send_json(200, {"mcp_server": saved})
        except SSRFBlockedError as exc:
            self.send_json(400, {"error": str(exc)})
        except ValueError as exc:
            self.send_json(400, {"error": str(exc)})

    def _handle_import_mcp_servers(self, payload: dict[str, Any]) -> None:
        raw_cfg = payload.get("config", payload)
        discover = bool(payload.get("discover", True))
        try:
            valid_entries, skipped = parse_mcp_servers_import(raw_cfg)
        except ValueError as exc:
            self.send_json(400, {"error": str(exc)})
            return

        imported: list[dict[str, Any]] = []
        for entry in valid_entries:
            try:
                validate_outbound_url(entry["url"], _allow_loopback_test=self.allow_loopback_test)
                saved = self.db.upsert_mcp_server(
                    name=entry["name"],
                    url=entry["url"],
                    transport=entry["transport"],
                    headers=entry["headers"],
                    enabled=entry["enabled"],
                )
                if discover and entry["enabled"]:
                    raw_srv = self.db.get_mcp_server(saved["id"], include_raw_secrets=True)
                    if raw_srv:
                        try:
                            disc = self.mcp_client.discover_tools(
                                url=raw_srv["url"],
                                headers=raw_srv.get("headers") or {},
                                transport=raw_srv.get("transport") or "auto",
                                _allow_loopback_test=self.allow_loopback_test,
                            )
                            saved = (
                                self.db.update_mcp_discovery(
                                    saved["id"],
                                    detected_transport=disc.get("detected_transport"),
                                    protocol_version=disc.get("protocol_version"),
                                    tools=disc.get("tools") or [],
                                    status="ok",
                                )
                                or saved
                            )
                        except Exception as exc:
                            saved = (
                                self.db.update_mcp_discovery(
                                    saved["id"],
                                    detected_transport=None,
                                    protocol_version=None,
                                    tools=None,
                                    status="error",
                                    error=str(exc),
                                )
                                or saved
                            )
                imported.append(saved)
            except Exception as exc:
                skipped.append({"name": entry["name"], "reason": str(exc)})

        self.send_json(200, {"imported": imported, "skipped": skipped})

    def _handle_discover_mcp_server(self, server_id: str) -> None:
        raw_srv = self.db.get_mcp_server(server_id, include_raw_secrets=True)
        if not raw_srv:
            self.send_json(404, {"error": "MCP server not found."})
            return
        try:
            disc = self.mcp_client.discover_tools(
                url=raw_srv["url"],
                headers=raw_srv.get("headers") or {},
                transport=raw_srv.get("transport") or "auto",
                _allow_loopback_test=self.allow_loopback_test,
            )
            updated = self.db.update_mcp_discovery(
                server_id,
                detected_transport=disc.get("detected_transport"),
                protocol_version=disc.get("protocol_version"),
                tools=disc.get("tools") or [],
                status="ok",
            )
            self.send_json(
                200,
                {
                    "mcp_server": updated,
                    "server_info": disc.get("server_info") or {},
                },
            )
        except (MCPClientError, SSRFBlockedError, ValueError) as exc:
            updated = self.db.update_mcp_discovery(
                server_id,
                detected_transport=raw_srv.get("detected_transport"),
                protocol_version=raw_srv.get("protocol_version"),
                tools=None,
                status="error",
                error=str(exc),
            )
            self.send_json(502, {"error": str(exc), "mcp_server": updated})

    def _handle_test_mcp_tool(self, server_id: str, payload: dict[str, Any]) -> None:
        raw_srv = self.db.get_mcp_server(server_id, include_raw_secrets=True)
        if not raw_srv:
            self.send_json(404, {"error": "MCP server not found."})
            return
        tool_name = str(payload.get("tool_name") or "").strip()
        if not tool_name:
            self.send_json(400, {"error": "'tool_name' is required."})
            return
        args = payload.get("arguments") if isinstance(payload.get("arguments"), dict) else {}
        transport = raw_srv.get("transport") or "auto"
        if transport == "auto" and raw_srv.get("detected_transport") in ("streamable_http", "sse"):
            transport = raw_srv["detected_transport"]
        try:
            res = self.mcp_client.call_tool(
                url=raw_srv["url"],
                headers=raw_srv.get("headers") or {},
                transport=transport,
                tool_name=tool_name,
                arguments=args,
                _allow_loopback_test=self.allow_loopback_test,
            )
            res["media_assets"] = [_decorate_media_asset(m) for m in (res.get("media_assets") or [])]
            self.send_json(200, {"result": res})
        except (MCPClientError, SSRFBlockedError, ValueError) as exc:
            self.send_json(502, {"error": str(exc)})

    def _handle_upsert_custom_tool(self, payload: dict[str, Any]) -> None:
        try:
            schema = payload.get("parameters_schema")
            if isinstance(schema, str) and schema.strip():
                schema = json.loads(schema)
            if schema is None:
                schema = {"type": "object", "properties": {}, "required": []}

            validate_custom_tool_definition(
                name=str(payload.get("name") or ""),
                method=str(payload.get("method") or "POST"),
                url_template=str(payload.get("url_template") or ""),
                parameters_schema=schema,
                _allow_loopback_test=self.allow_loopback_test,
            )
            saved = self.db.upsert_custom_tool(
                tool_id=str(payload["id"]) if payload.get("id") else None,
                name=str(payload.get("name") or "").strip(),
                description=str(payload.get("description") or ""),
                method=str(payload.get("method") or "POST"),
                url_template=str(payload.get("url_template") or ""),
                headers=payload.get("headers") if isinstance(payload.get("headers"), dict) else None,
                body_template=str(payload.get("body_template") or ""),
                parameters_schema=schema,
                response_extract_path=str(payload.get("response_extract_path") or ""),
                timeout_seconds=int(payload.get("timeout_seconds") or 30),
                enabled=bool(payload.get("enabled", True)),
            )
            self.send_json(200, {"custom_tool": saved})
        except (SSRFBlockedError, ValueError, json.JSONDecodeError) as exc:
            self.send_json(400, {"error": str(exc)})

    def _handle_test_saved_custom_tool(self, tool_id: str, payload: dict[str, Any]) -> None:
        raw_tool = self.db.get_custom_tool(tool_id, include_raw_secrets=True)
        if not raw_tool:
            self.send_json(404, {"error": "Custom tool not found."})
            return
        args = payload.get("arguments") if isinstance(payload.get("arguments"), dict) else {}
        try:
            res = execute_custom_http_tool(
                raw_tool,
                args,
                media_store=self.media_store,
                _allow_loopback_test=self.allow_loopback_test,
            )
            res["media_assets"] = [_decorate_media_asset(m) for m in (res.get("media_assets") or [])]
            self.send_json(200, {"result": res})
        except (SSRFBlockedError, ValueError) as exc:
            self.send_json(400, {"error": str(exc)})

    def _handle_preview_test_custom_tool(self, payload: dict[str, Any]) -> None:
        tool_def = payload.get("tool") if isinstance(payload.get("tool"), dict) else payload
        args = payload.get("arguments") if isinstance(payload.get("arguments"), dict) else {}
        try:
            validate_custom_tool_definition(
                name=str(tool_def.get("name") or "preview_tool"),
                method=str(tool_def.get("method") or "GET"),
                url_template=str(tool_def.get("url_template") or ""),
                parameters_schema=tool_def.get("parameters_schema") or {"type": "object", "properties": {}},
                _allow_loopback_test=self.allow_loopback_test,
            )
            # If editing an existing tool and headers contain mask tokens, merge stored secrets
            headers = tool_def.get("headers") if isinstance(tool_def.get("headers"), dict) else {}
            if tool_def.get("id"):
                existing = self.db.get_custom_tool(str(tool_def["id"]), include_raw_secrets=True)
                if existing:
                    from security import merge_masked_headers

                    headers = merge_masked_headers(existing.get("headers"), headers)
            exec_spec = {**tool_def, "headers": headers}
            res = execute_custom_http_tool(
                exec_spec,
                args,
                media_store=self.media_store,
                _allow_loopback_test=self.allow_loopback_test,
            )
            res["media_assets"] = [_decorate_media_asset(m) for m in (res.get("media_assets") or [])]
            self.send_json(200, {"result": res})
        except (SSRFBlockedError, ValueError) as exc:
            self.send_json(400, {"error": str(exc)})

    # ------------------------------------------------------------------
    # Chat Handlers (Live SSE Stream & Sync Compatibility)
    # ------------------------------------------------------------------
    def _prepare_chat_turn(
        self, payload: dict[str, Any]
    ) -> tuple[dict[str, Any], list[dict[str, Any]], str, int, float, str, dict[str, Any] | None] | None:
        mode = str(payload.get("mode") or payload.get("reasoning_mode") or "fast").strip().lower()
        if mode not in REASONING_MODES:
            mode = "fast"

        if mode != "ultra" and not os.environ.get("NVIDIA_API_KEY"):
            self.send_json(503, {"error": "The backend NVIDIA_API_KEY is not configured."})
            return None

        try:
            max_tokens = int(payload.get("max_tokens") or 16384)
        except (TypeError, ValueError):
            max_tokens = 16384
        max_tokens = max(256, min(max_tokens, SUPER_VL_MAX_TOKENS_LIMIT))

        try:
            temperature = float(payload.get("temperature") if payload.get("temperature") is not None else 0.6)
        except (TypeError, ValueError):
            temperature = 0.6
        temperature = max(0.0, min(temperature, 2.0))

        conv_id = str(payload.get("conversation_id") or "").strip()
        prompt_text = str(payload.get("prompt") or "").strip()
        raw_media_ids = payload.get("media_ids") if isinstance(payload.get("media_ids"), list) else []
        media_ids = [str(m).strip() for m in raw_media_ids if isinstance(m, str) and str(m).strip()]
        reuse_user_message_id = str(payload.get("reuse_user_message_id") or "").strip()

        # Support legacy `messages: [...]` array if `prompt` was not passed
        legacy_messages = payload.get("messages")
        if not prompt_text and not media_ids and not reuse_user_message_id:
            if not isinstance(legacy_messages, list) or not legacy_messages or len(legacy_messages) > 60:
                self.send_json(400, {"error": "Provide a non-empty 'prompt' (or 1–60 'messages')."})
                return None
            for m in legacy_messages:
                if not isinstance(m, dict) or m.get("role") not in ("system", "user", "assistant") or not isinstance(m.get("content"), str):
                    self.send_json(400, {"error": "Messages need a valid role and text content."})
                    return None

        conv = self.db.get_conversation(conv_id) if conv_id else None
        if reuse_user_message_id and conv is None:
            self.send_json(404, {"error": "Conversation not found for the edited message."})
            return None
        if conv is None:
            seed_title = (
                prompt_text[:68]
                if prompt_text
                else (
                    str(legacy_messages[-1].get("content", ""))[:68]
                    if isinstance(legacy_messages, list) and legacy_messages
                    else "Media Analysis"
                )
            )
            conv = self.db.create_conversation(
                conv_id=conv_id or None,
                title=seed_title or "New Conversation",
                reasoning_mode=mode,
                system_prompt=str(payload.get("system_prompt") or ""),
            )
            conv["messages"] = []
        elif mode != conv.get("reasoning_mode") or "system_prompt" in payload:
            conv = (
                self.db.update_conversation(
                    conv["id"],
                    reasoning_mode=mode,
                    system_prompt=payload.get("system_prompt") if "system_prompt" in payload else None,
                )
                or conv
            )

        user_msg_record: dict[str, Any] | None = None
        if reuse_user_message_id:
            edited_user_msg = self.db.get_message(reuse_user_message_id)
            history = self.db.list_messages(conv["id"])
            if (
                not edited_user_msg
                or edited_user_msg.get("conversation_id") != conv["id"]
                or edited_user_msg.get("role") != "user"
            ):
                self.send_json(404, {"error": "Edited user message was not found in this conversation."})
                return None
            if not history or history[-1].get("id") != reuse_user_message_id:
                self.send_json(409, {"error": "The edited message is not the conversation tail. Edit it again before continuing."})
                return None
            user_msg_record = edited_user_msg
        elif prompt_text or media_ids:
            if media_ids:
                self.db.attach_media_to_conversation(media_ids, conv["id"])
            user_msg_record = self.db.add_message(
                conversation_id=conv["id"],
                role="user",
                content=prompt_text[:32000],
                media_ids=media_ids,
            )
            if prompt_text:
                self.db.touch_conversation(conv["id"], title_if_default=prompt_text)
            history = self.db.list_messages(conv["id"])
        else:
            # Ephemeral/legacy `messages` array call: persist latest user turn as well
            last_user = str(legacy_messages[-1]["content"])[:32000]
            user_msg_record = self.db.add_message(
                conversation_id=conv["id"],
                role="user",
                content=last_user,
            )
            history = [
                {"role": m["role"], "content": str(m["content"])[:20000], "media_ids": []}
                for m in legacy_messages
            ]

        sys_prompt = str(payload.get("system_prompt") if "system_prompt" in payload else (conv.get("system_prompt") or ""))
        return conv, history, mode, max_tokens, temperature, sys_prompt, user_msg_record

    def _handle_chat_stream(self, payload: dict[str, Any]) -> None:
        prepared = self._prepare_chat_turn(payload)
        if prepared is None:
            return
        conv, history, mode, max_tokens, temperature, sys_prompt, user_msg = prepared

        # Disable Nagle's algorithm so 100+ TPS SSE deltas flush immediately
        try:
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.send_cors_headers()
        self.end_headers()
        self.close_connection = True

        write_lock = threading.Lock()
        client_disconnected = False

        def emit_sse(event_name: str, data: dict[str, Any]) -> None:
            nonlocal client_disconnected
            if client_disconnected:
                return
            frame = f"event: {event_name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode("utf-8")
            with write_lock:
                try:
                    self.wfile.write(frame)
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    client_disconnected = True

        emit_sse(
            "session",
            {
                "conversation_id": conv["id"],
                "conversation_title": conv.get("title") or "New Conversation",
                "user_message": user_msg,
                "mode": mode,
                "model": MODEL_NAME,
            },
        )

        try:
            result = self.agent_engine.run_turn(
                conversation_id=conv["id"],
                history_messages=history,
                mode=mode,
                max_tokens=max_tokens,
                temperature=temperature,
                system_prompt=sys_prompt,
                emit=emit_sse,
            )
            assistant_msg = self.db.add_message(
                conversation_id=conv["id"],
                role="assistant",
                content=result["reply"],
                reasoning_mode=mode,
                reasoning_trace=result["reasoning_trace"],
                tool_calls=result["tool_calls_log"],
                media_ids=result["created_media_ids"],
                model=MODEL_NAME,
                usage=result["usage"],
            )
            latest_conv = self.db.get_conversation(conv["id"]) or conv
            created_media_objs = [
                _decorate_media_asset(m)
                for m in self.db.get_media_assets_by_ids(result["created_media_ids"])
            ]
            emit_sse(
                "done",
                {
                    "conversation_id": conv["id"],
                    "conversation_title": latest_conv.get("title") or conv.get("title"),
                    "message": assistant_msg,
                    "reply": result["reply"],
                    "mode": mode,
                    "model": MODEL_NAME,
                    "reasoning_trace": result["reasoning_trace"],
                    "tool_calls": result["tool_calls_log"],
                    "created_media": created_media_objs,
                    "usage": result["usage"],
                },
            )
        except NVIDIAAPIError as exc:
            print(f"[ChatStream] NVIDIA API error: {exc}", flush=True)
            emit_sse(
                "error",
                {
                    "error": f"NVIDIA NIM error (HTTP {exc.status_code}). Please retry shortly.",
                    "status_code": exc.status_code,
                },
            )
        except Exception as exc:
            traceback.print_exc()
            emit_sse("error", {"error": f"Agent execution failed: {exc}"})

    def _handle_chat_sync(self, payload: dict[str, Any]) -> None:
        prepared = self._prepare_chat_turn(payload)
        if prepared is None:
            return
        conv, history, mode, max_tokens, temperature, sys_prompt, _user_msg = prepared
        try:
            result = self.agent_engine.run_turn(
                conversation_id=conv["id"],
                history_messages=history,
                mode=mode,
                max_tokens=max_tokens,
                temperature=temperature,
                system_prompt=sys_prompt,
            )
            assistant_msg = self.db.add_message(
                conversation_id=conv["id"],
                role="assistant",
                content=result["reply"],
                reasoning_mode=mode,
                reasoning_trace=result["reasoning_trace"],
                tool_calls=result["tool_calls_log"],
                media_ids=result["created_media_ids"],
                model=MODEL_NAME,
                usage=result["usage"],
            )
            self.send_json(
                200,
                {
                    "conversation_id": conv["id"],
                    "message": assistant_msg,
                    "reply": result["reply"],
                    "mode": mode,
                    "model": MODEL_NAME,
                    "reasoning_trace": result["reasoning_trace"],
                    "tool_calls": result["tool_calls_log"],
                    "usage": result["usage"],
                },
            )
        except Exception as exc:
            print(f"[ChatSync] Failed: {exc}", flush=True)
            self.send_json(
                502,
                {"error": f"The AI request failed: {exc}"},
            )

    def log_message(self, fmt: str, *args: Any) -> None:
        print(f"{self.address_string()} - {fmt % args}", flush=True)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "10000"))
    srv = TzoneHTTPServer(("0.0.0.0", port), Handler)
    print(
        f"Loopiter Multimodal AI listening on port {port} "
        f"(DB: {srv.services['db'].active_mode}, Media: {srv.services['media_store'].status_info()['active_mode']})",
        flush=True,
    )
    srv.serve_forever()
