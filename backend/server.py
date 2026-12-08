"""Minimal API exposing direct NVIDIA Nemotron calls and full remote MCP connections."""
from __future__ import annotations
import base64, hashlib, hmac, html, json, os, re, secrets
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, unquote, urlencode, urlparse
from urllib.request import Request, urlopen

from db import TzoneDatabase
from bucket_store import BucketStoreError, read_database, write_database
from mcp_client import MCPClientError, RemoteMCPClient, parse_mcp_servers_import
from nvidia_nemotron import (
    GLOBAL_NIM_PACER, NANO_OMNI_MODEL, NVIDIAAPIError, SUPER_VL_MAX_TOKENS_LIMIT,
    SUPER_VL_MODEL, call_nemotron_35_super_vl_120b_a12b,
    call_nemotron_3_nano_omni_30b_a3b_reasoning, consume_nemotron_stream,
)
from security import SSRFBlockedError, open_safe_url, validate_outbound_url

UI_ORIGIN = os.environ.get("UI_ORIGIN", "https://tzone-ui.onrender.com").strip().rstrip("/")
EXTRA_ORIGINS = {o.strip().rstrip("/") for o in os.environ.get("ALLOWED_ORIGINS", "").split(",") if o.strip()}
ACCESS_PASSWORD = os.environ.get("ACCESS_PASSWORD", "").strip()
if not ACCESS_PASSWORD:
    if os.environ.get("RENDER") or os.environ.get("RENDER_SERVICE_ID"):
        raise RuntimeError("ACCESS_PASSWORD must be configured on Render.")
    ACCESS_PASSWORD = "okok"
MAX_JSON_BODY_BYTES = 4 * 1024 * 1024
JWT_SECRET = os.environ.get("JWT_SECRET", "").strip()
if not JWT_SECRET:
    if os.environ.get("RENDER") or os.environ.get("RENDER_SERVICE_ID"):
        raise RuntimeError("JWT_SECRET must be configured on Render.")
    JWT_SECRET = hashlib.sha256(("tzone-local-jwt:" + ACCESS_PASSWORD).encode()).hexdigest()

def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")

def _issue_ui_session() -> str:
    header = _b64url(json.dumps({"alg":"HS256","typ":"JWT"},separators=(",",":")).encode())
    claims = _b64url(json.dumps({"iss":"tzone","sub":"ui-shell","iat":int(datetime.now(timezone.utc).timestamp()),"exp":int((datetime.now(timezone.utc)+timedelta(days=30)).timestamp()),"jti":secrets.token_urlsafe(18)},separators=(",",":")).encode())
    signing = (header + "." + claims).encode("ascii")
    sig = _b64url(hmac.new(JWT_SECRET.encode(),signing,hashlib.sha256).digest())
    return header + "." + claims + "." + sig

def _valid_ui_session(token: str) -> bool:
    try:
        header, claims, signature = token.split(".")
        signing = (header + "." + claims).encode("ascii")
        expected = _b64url(hmac.new(JWT_SECRET.encode(),signing,hashlib.sha256).digest())
        if not secrets.compare_digest(signature,expected): return False
        dec = lambda part: json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part)%4)))
        h, c = dec(header), dec(claims)
        return h.get("alg") == "HS256" and c.get("iss") == "tzone" and c.get("sub") == "ui-shell" and isinstance(c.get("iat"),int) and isinstance(c.get("exp"),int) and c["exp"] > int(datetime.now(timezone.utc).timestamp())
    except (ValueError,TypeError,AttributeError,json.JSONDecodeError,UnicodeDecodeError):
        return False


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



def _is_allowed_origin(origin: str | None) -> bool:
    if not origin:
        return False
    clean = origin.strip().rstrip("/")
    return clean == UI_ORIGIN or clean in EXTRA_ORIGINS


def create_app_services(*, db: TzoneDatabase | None = None, mcp_client: RemoteMCPClient | None = None,
                        _allow_loopback_test: bool = False) -> dict[str, Any]:
    active_db = db or TzoneDatabase()
    active_db.init_schema()
    return {"db": active_db, "mcp_client": mcp_client or RemoteMCPClient(),
            "_allow_loopback_test": _allow_loopback_test}


class TzoneHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    def __init__(self, server_address, RequestHandlerClass, services: dict[str, Any] | None = None):
        self.services = services or create_app_services()
        super().__init__(server_address, RequestHandlerClass)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    @property
    def svc(self): return self.server.services
    @property
    def db(self) -> TzoneDatabase: return self.svc["db"]
    @property
    def mcp_client(self) -> RemoteMCPClient: return self.svc["mcp_client"]
    @property
    def allow_loopback_test(self) -> bool: return bool(self.svc.get("_allow_loopback_test", False))

    def send_cors_headers(self):
        origin = self.headers.get("Origin")
        if _is_allowed_origin(origin):
            self.send_header("Access-Control-Allow-Origin", origin.strip().rstrip("/"))
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Credentials", "true")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, PATCH, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, X-Tzone-Password")

    def send_json(self, status: int, payload: Any):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_cors_headers()
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()

    def send_html(self, status: int, body_html: str):
        body = body_html.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_cors_headers()
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()

    def read_payload(self) -> dict[str, Any] | None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.send_json(400, {"error": "Invalid Content-Length header."})
            return None
        if length < 1 or length > MAX_JSON_BODY_BYTES:
            self.send_json(400, {"error": "Request body is missing or too large."})
            return None
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self.send_json(400, {"error": "Request body must be valid UTF-8 JSON."})
            return None
        if not isinstance(payload, dict):
            self.send_json(400, {"error": "Request body must be a JSON object."})
            return None
        return payload

    def authorized(self, payload: dict[str, Any] | None = None) -> bool:
        supplied = self.headers.get("X-Tzone-Password", "")
        if payload is not None and isinstance(payload.get("password"), str):
            supplied = payload["password"]
        return isinstance(supplied, str) and secrets.compare_digest(supplied, ACCESS_PASSWORD)

    def require_auth(self, payload: dict[str, Any] | None = None) -> bool:
        if not self.authorized(payload):
            self.send_json(401, {"error": "Access denied. Enter the correct password."})
            return False
        return True

    def require_ui_cookie(self) -> bool:
        origin = self.headers.get("Origin")
        if origin and not _is_allowed_origin(origin):
            self.send_json(403, {"error": "Origin not allowed."})
            return False
        cookie = self.headers.get("Cookie", "")
        token = next((part.strip().split("=", 1)[1] for part in cookie.split(";") if part.strip().startswith("tzone_session=")), "")
        if not token or not _valid_ui_session(token):
            self.send_json(401, {"error": "A valid Tzone login session is required."})
            return False
        return True

    def _handle_db_download(self) -> None:
        if not self.require_ui_cookie():
            return
        try:
            data = read_database()
        except FileNotFoundError:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-store")
            self.send_cors_headers()
            self.end_headers()
            return
        except BucketStoreError as exc:
            self.send_json(503, {"error": str(exc)})
            return
        except Exception:
            self.send_json(502, {"error": "Could not load the Tzone database."})
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/vnd.sqlite3")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("ETag", '"' + hashlib.sha256(data).hexdigest() + '"')
        self.send_cors_headers()
        self.end_headers()
        self.wfile.write(data)
        self.wfile.flush()

    def _handle_db_upload(self) -> None:
        if not self.require_ui_cookie():
            return
        if self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != "application/octet-stream":
            self.send_json(415, {"error": "Content-Type must be application/octet-stream."})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.send_json(400, {"error": "Invalid Content-Length."})
            return
        if length < 16 or length > 32 * 1024 * 1024:
            self.send_json(413, {"error": "Database must be between 16 bytes and 32 MB."})
            return
        data = self.rfile.read(length)
        if len(data) != length:
            self.send_json(400, {"error": "Incomplete database upload."})
            return
        try:
            write_database(data)
        except ValueError as exc:
            self.send_json(400, {"error": str(exc)})
            return
        except BucketStoreError as exc:
            self.send_json(503, {"error": str(exc)})
            return
        except Exception:
            self.send_json(502, {"error": "Could not save the Tzone database."})
            return
        self.send_json(200, {"saved": True, "bytes": len(data)})

    def _status_payload(self):
        return {
            "status": "ok",
            "service": "tzone-backend",
            "models": [
                {"id": SUPER_VL_MODEL, "role": "general_and_multimodal", "max_tokens": SUPER_VL_MAX_TOKENS_LIMIT},
                {"id": NANO_OMNI_MODEL, "role": "multimodal"},
            ],
            "nvidia_api_key_configured": bool(os.environ.get("NVIDIA_API_KEY", "").strip()),
            "mcp_servers": len(self.db.list_mcp_servers()),
        }

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self.send_cors_headers()
        self.end_headers()

    def do_GET(self):
        parsed = urlparse(self.path)
        path, query = parsed.path.rstrip("/") or "/", parse_qs(parsed.query)
        if path == "/api/oauth/github/callback":
            self._handle_github_oauth_callback(query)
            return
        if path in {"/", "/api/health"}:
            self.send_json(200, {"status": "ok", "service": "tzone-backend"})
            return
        if path == "/api/session":
            cookie = self.headers.get("Cookie", "")
            match = re.search(r"(?:^|;\s*)tzone_session=([^;]+)", cookie)
            authorized = bool(match and _valid_ui_session(match.group(1)))
            self.send_json(200, {"authorized": authorized})
            return
        if path == "/api/db":
            self._handle_db_download()
            return
        if not self.require_auth():
            return
        if path in {"/api", "/api/status"}:
            self.send_json(200, self._status_payload()); return
        if path == "/api/models":
            self.send_json(200, {"models": self._status_payload()["models"]}); return
        if path == "/api/mcp-servers":
            self.send_json(200, {"mcp_servers": self.db.list_mcp_servers()}); return
        if path.startswith("/api/mcp-servers/"):
            server_id = unquote(path.split("/", 3)[3])
            server = self.db.get_mcp_server(server_id)
            if server: self.send_json(200, {"mcp_server": server})
            else: self.send_json(404, {"error": "MCP server not found."})
            return
        self.send_json(404, {"error": "Not found"})

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        if path in {"/api/login", "/api/auth"}:
            payload = self.read_payload()
            if payload is None: return
            if self.authorized(payload):
                token = _issue_ui_session()
                body = json.dumps({"authorized": True, "status": self._status_payload()}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Set-Cookie", "tzone_session=" + token + "; Path=/; Max-Age=2592000; HttpOnly; Secure; SameSite=None")
                self.send_cors_headers()
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_json(401, {"error": "Incorrect password."})
            return
        if path == "/api/oauth/github/callback":
            self._handle_github_oauth_callback(parse_qs(parsed.query)); return
        payload = self.read_payload()
        if payload is None: return
        if not self.require_auth(payload): return
        if path in {"/api/models/call", "/api/chat", "/api/chat/stream"}:
            self._handle_model_call(payload, force_stream=(path == "/api/chat/stream")); return
        if path == "/api/mcp-servers":
            self._handle_upsert_mcp_server(payload); return
        if path == "/api/mcp-servers/import":
            self._handle_import_mcp_servers(payload); return
        parts = [unquote(part) for part in path.split("/") if part]
        if len(parts) == 4 and parts[:2] == ["api", "mcp-servers"] and parts[3] == "discover":
            self._handle_discover_mcp_server(parts[2]); return
        if len(parts) == 4 and parts[:2] == ["api", "mcp-servers"] and parts[3] == "test-tool":
            self._handle_test_mcp_tool(parts[2], payload); return
        if len(parts) == 5 and parts[:2] == ["api", "mcp-servers"] and parts[3:] == ["oauth", "start"]:
            self._handle_start_github_oauth(parts[2]); return
        self.send_json(404, {"error": "Not found"})

    def _handle_model_call(self, payload: dict[str, Any], *, force_stream: bool = False):
        model = str(payload.get("model") or SUPER_VL_MODEL).strip()
        messages = payload.get("messages")
        if not isinstance(messages, list) or not messages or not all(isinstance(m, dict) for m in messages):
            self.send_json(400, {"error": "'messages' must be a non-empty list of message objects."}); return
        api_key = os.environ.get("NVIDIA_API_KEY", "").strip()
        if not api_key or api_key == ".":
            self.send_json(503, {"error": "NVIDIA_API_KEY is not configured."}); return
        if model == SUPER_VL_MODEL:
            allowed = {"temperature","top_p","max_tokens","reasoning_effort","seed","stream","stop","tools","tool_choice","parallel_tool_calls","response_format","stream_options","chat_template_kwargs"}
            caller = call_nemotron_35_super_vl_120b_a12b
        elif model == NANO_OMNI_MODEL:
            allowed = {"max_tokens","reasoning_budget","seed","stream","temperature","top_p","chat_template_kwargs"}
            caller = call_nemotron_3_nano_omni_30b_a3b_reasoning
        else:
            self.send_json(400, {"error": "Unsupported model. Use one of the IDs returned by GET /api/models."}); return
        supplied = payload.get("parameters")
        params = ({k:v for k,v in supplied.items() if k in allowed} if isinstance(supplied, dict)
                  else {k:v for k,v in payload.items() if k in allowed})
        params["stream"] = bool(force_stream or params.get("stream", False))
        try:
            result = caller(messages=messages, api_key=api_key, pacer=GLOBAL_NIM_PACER, **params)
            if params["stream"]:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache, no-transform")
                self.send_header("Connection", "close")
                self.send_cors_headers()
                self.end_headers()
                self.close_connection = True
                def emit_delta(delta: str):
                    event = json.dumps({"type":"delta","content":delta}, ensure_ascii=False)
                    self.wfile.write(("data: "+event+"\n\n").encode("utf-8")); self.wfile.flush()
                normalized = consume_nemotron_stream(result, tools=params.get("tools"), on_content_delta=emit_delta)
                final = json.dumps({"type":"done","result":{**normalized,"model":model}}, ensure_ascii=False)
                self.wfile.write(("data: "+final+"\n\n").encode("utf-8"))
                self.wfile.write(b"data: [DONE]\n\n"); self.wfile.flush()
            else:
                normalized = consume_nemotron_stream(result, tools=params.get("tools"))
                normalized["model"] = model
                self.send_json(200, normalized)
        except (TypeError, ValueError) as exc:
            self.send_json(400, {"error": str(exc)})
        except NVIDIAAPIError as exc:
            self.send_json(502, {"error": str(exc), "upstream_status": exc.status_code})
        except Exception as exc:
            self.send_json(502, {"error": f"Model request failed: {exc}"})

    def do_PUT(self):
        if urlparse(self.path).path.rstrip("/") == "/api/db":
            self._handle_db_upload()
        else:
            self._modify_mcp_server()
    def do_PATCH(self): self._modify_mcp_server()

    def _modify_mcp_server(self):
        if not self.require_auth(): return
        path = urlparse(self.path).path.rstrip("/")
        if not path.startswith("/api/mcp-servers/"):
            self.send_json(404, {"error":"Not found"}); return
        server_id = unquote(path.split("/",3)[3])
        payload = self.read_payload()
        if payload is None: return
        existing = self.db.get_mcp_server(server_id, include_raw_secrets=True)
        if not existing:
            self.send_json(404, {"error":"MCP server not found."}); return
        merged = {
            "id":server_id, "name":payload.get("name",existing["name"]),
            "url":payload.get("url",existing["url"]), "transport":payload.get("transport",existing["transport"]),
            "headers":payload.get("headers",existing["headers"]), "enabled":payload.get("enabled",existing["enabled"]),
            "discover":payload.get("discover",False),
        }
        self._handle_upsert_mcp_server(merged)

    def do_DELETE(self):
        if not self.require_auth(): return
        path = urlparse(self.path).path.rstrip("/")
        if path.startswith("/api/mcp-servers/"):
            sid = unquote(path.split("/",3)[3])
            if self.db.delete_mcp_server(sid): self.send_json(200, {"deleted":True,"id":sid})
            else: self.send_json(404, {"error":"MCP server not found."})
            return
        self.send_json(404, {"error":"Not found"})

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
            self.send_json(200, {"result": res})
        except (MCPClientError, SSRFBlockedError, ValueError) as exc:
            self.send_json(502, {"error": str(exc)})


def main():
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "10000"))
    httpd = TzoneHTTPServer((host, port), Handler)
    print(f"Tzone minimal model/MCP API listening on {host}:{port}", flush=True)
    try:
        httpd.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()

if __name__ == "__main__":
    main()
