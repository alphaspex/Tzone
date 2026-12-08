# Tzone backend

The backend provides three capabilities:

1. Direct API calls to the NVIDIA Nemotron 3.5 Super VL 120B and Nemotron 3 Nano Omni 30B models.
2. Full remote MCP connections: Streamable HTTP and legacy SSE negotiation, connection management, configuration import, GitHub MCP OAuth, tool discovery, and tool invocation.
3. An authenticated, one-shot Bash/Python execution endpoint for short scripts.

Conversation/message storage, agent orchestration and reasoning pipelines, custom HTTP tools, media upload/storage/inspection, and application-specific memory have been removed. MCP-returned binary payloads are omitted from the returned text; text and structured results are retained.

## API

All endpoints except health and the GitHub OAuth callback require X-Tzone-Password.

- GET /api/health
- POST /api/auth
- GET /api/status and GET /api/models
- POST /api/models/call (direct model API call)
- POST /api/chat and /api/chat/stream (compatibility aliases for direct model calls)
- POST /api/shell/execute (authenticated Bash/Python one-shot execution)
- GET /api/mcp-servers
- POST /api/mcp-servers and POST /api/mcp-servers/import
- POST /api/mcp-servers/{id}/discover and /test-tool
- POST /api/mcp-servers/{id}/oauth/start
- PUT/PATCH/DELETE /api/mcp-servers/{id}
- GET /api/oauth/github/callback

### Embedded shell

Send JSON to POST /api/shell/execute:

```json
{
  "language": "python",
  "code": "print(1 + 1)",
  "timeout": 5
}
```

Use `"language": "bash"` for Bash. The timeout is 1–10 seconds and code is limited to 32,000 characters. Responses include stdout, stderr, exit_code, duration_ms, and timeout/output-truncation flags.

Execution is deliberately ephemeral: each request gets a fresh temporary working directory that is deleted after execution. Jobs run as the dedicated unprivileged `tzone-runner` user, with a 256 MiB address-space limit, CPU/file/process/file-descriptor limits, a 1 MiB per-file write limit, a 64 KiB response-output cap, a one-job concurrency limit, and a seccomp filter that denies network and privileged syscalls. The child receives a small environment allowlist; NVIDIA, GitHub OAuth, and MCP credentials are not passed to it. The backend's SQLite database files are restricted to owner-only permissions.

This is intended for short offline scripts from trusted, authenticated operators, not a persistent interactive terminal, package installation, network-dependent work, or arbitrary untrusted multi-tenant code. It is process isolation inside the backend container, not a separate VM boundary. Use a dedicated microVM sandbox service before exposing execution to untrusted users.

## Environment variables

- NVIDIA_API_KEY
- ACCESS_PASSWORD (required on Render to protect model, MCP, and shell endpoints)
- GITHUB_OAUTH_CLIENT_ID
- GITHUB_OAUTH_CLIENT_SECRET
- GITHUB_OAUTH_REDIRECT_URI
- UI_ORIGIN and ALLOWED_ORIGINS (optional CORS settings)
- SQLITE_DB_PATH (optional; defaults to /tmp/loopiter.sqlite3)
- TZONE_SHELL_UID and TZONE_SHELL_GID (optional; default to 10001)

## Tests

Run: `python -m unittest discover -s backend/tests -p "test_*.py" -v`

Runtime dependencies are Python's standard library only.
