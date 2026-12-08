# HTTP API server

Source: backend/server.py (959 lines at the inspected revision).
Role: main HTTP server, request dispatch, browser login/session handling, NVIDIA model calls, MCP management and GitHub OAuth callback handling.

## Runtime layout

The server used Python's standard-library http.server implementation.

- TzoneHTTPServer extends ThreadingHTTPServer, enables daemon request threads and address reuse, and attaches an application-services dictionary.
- Handler extends BaseHTTPRequestHandler using HTTP/1.1.
- create_app_services() initializes TzoneDatabase and RemoteMCPClient, and enables the loopback-test flag only when explicitly supplied.
- main() listens on HOST (default 0.0.0.0) and PORT (default 10000).

The production Docker entry point was shell_bootstrap.py, which imported the server, installed shell_extension and then called server.main(). Running server.py directly did not install that WebSocket extension.

## Imports and subsystem dependencies

| Import | Responsibility |
|---|---|
| nvidia_nemotron | Model IDs, NVIDIA errors, shared rate limiter, model functions and stream normalization |
| db.TzoneDatabase | MCP connection metadata and GitHub OAuth state |
| bucket_store | Browser SQLite snapshot reads/writes in a Hugging Face Bucket |
| mcp_client | Remote MCP transport, configuration parsing and tool calls |
| security | URL validation and safe outbound HTTP for OAuth metadata |

This coupling meant the model endpoint and MCP/storage services shared one process and common authentication.

## Environment and request controls

- ACCESS_PASSWORD was mandatory on Render. Local development fell back to a hard-coded development password if unset.
- JWT_SECRET was mandatory on Render; local mode derived a fallback secret from the local password.
- UI_ORIGIN defaulted to the Render static UI hostname.
- ALLOWED_ORIGINS provided comma-separated additional browser origins.
- JSON request bodies were capped at 4 MiB.
- The UI session cookie was signed with HMAC-SHA256 and expired after 30 days.
- Successful login set a Secure, HttpOnly, SameSite=None cookie named tzone_session.

authorized() accepted X-Tzone-Password or a password field in the JSON body. require_ui_cookie() validated the signed browser session and rejected unapproved Origin values when one was supplied.

## HTTP route map

### Public and session routes

| Method | Path | Purpose |
|---|---|---|
| GET | / | Health-style response (status: ok) |
| GET | /api/health | Health-check response |
| GET | /api/session | Report whether the tzone_session cookie is valid |
| POST | /api/login | Validate password and issue browser session cookie |
| POST | /api/auth | Alias for login |
| GET/POST | /api/oauth/github/callback | OAuth callback handling |

The OAuth callback is public because the external provider redirects the user's browser to it. It validates stored state and completes the GitHub authorization flow.

### Password-protected routes

| Method | Path | Purpose |
|---|---|---|
| GET | /api, /api/status | Status and model metadata |
| GET | /api/models | List the two model IDs |
| POST | /api/models/call | Call the selected NVIDIA model |
| POST | /api/chat | Compatibility alias for a model call |
| POST | /api/chat/stream | Compatibility alias forcing SSE streaming |
| GET | /api/mcp-servers | List configured remote MCP servers |
| GET | /api/mcp-servers/{id} | Get one MCP server record |
| POST | /api/mcp-servers | Create/update an MCP server |
| POST | /api/mcp-servers/import | Import server configuration |
| POST | /api/mcp-servers/{id}/discover | Discover remote tools |
| POST | /api/mcp-servers/{id}/test-tool | Invoke a remote tool |
| POST | /api/mcp-servers/{id}/oauth/start | Begin GitHub MCP OAuth |

### Cookie-protected browser database routes

| Method | Path | Purpose |
|---|---|---|
| GET | /api/db | Download browser SQLite database snapshot |
| PUT | /api/db | Validate and upload browser SQLite database snapshot |

PATCH /api/mcp-servers/{id} and DELETE /api/mcp-servers/{id} updated or removed a connection.

## NVIDIA request path

_handle_model_call() performed the integration between HTTP and the preserved model package:

1. Read model (defaulting to Super VL) and require a non-empty list of message objects.
2. Require a non-empty NVIDIA_API_KEY.
3. Select one of the two known model IDs and its matching wrapper.
4. Filter parameters against a model-specific allowlist. A nested parameters object took precedence; otherwise allowed top-level fields were collected.
5. Force streaming for /api/chat/stream; otherwise respect the stream parameter.
6. Call the model wrapper with GLOBAL_NIM_PACER.
7. Normalize content and tool calls with consume_nemotron_stream().

For streaming responses, the handler wrote server-sent events with delta events, a final done result and [DONE]. For non-streaming requests it returned one JSON object. Type/value errors became HTTP 400, NVIDIA upstream errors became HTTP 502 with the upstream status, and other request failures became HTTP 502.

Super VL allowed temperature, top_p, max_tokens, reasoning_effort, seed, stream, stop, tools, tool_choice, parallel_tool_calls, response_format, stream_options and chat_template_kwargs. Nano Omni had a smaller allowlist.

## OAuth and MCP logic

The server contained GitHub OAuth metadata discovery, PKCE state creation/consumption, callback processing, token exchange and GitHub MCP connection updates. MCP routes delegated transport and tool operations to RemoteMCPClient; connection records and OAuth state lived in SQLite.

## Removal impact

This file was the only HTTP API host for the model library. The Python package's direct model functions remain, but the former HTTP routes are no longer served.