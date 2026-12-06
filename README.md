# Tzone backend

The backend is limited to two capabilities:

1. Direct API calls to the NVIDIA Nemotron 3.5 Super VL 120B and Nemotron 3 Nano Omni 30B models.
2. Full remote MCP connections: Streamable HTTP and legacy SSE negotiation, connection management, configuration import, GitHub MCP OAuth, tool discovery, and tool invocation.

Conversation/message storage, agent orchestration and reasoning pipelines, custom HTTP tools, media upload/storage/inspection, and application-specific memory have been removed. MCP-returned binary payloads are omitted from the returned text; text and structured results are retained.

## API

All endpoints except health and the GitHub OAuth callback require X-Tzone-Password.

- GET /api/health
- POST /api/auth
- GET /api/status and GET /api/models
- POST /api/models/call (direct model API call)
- POST /api/chat and POST /api/chat/stream (compatibility aliases for direct model calls)
- GET /api/mcp-servers
- POST /api/mcp-servers and POST /api/mcp-servers/import
- POST /api/mcp-servers/{id}/discover and /test-tool
- POST /api/mcp-servers/{id}/oauth/start
- PUT/PATCH/DELETE /api/mcp-servers/{id}
- GET /api/oauth/github/callback

## Environment variables

- NVIDIA_API_KEY
- ACCESS_PASSWORD (required on Render to protect model and MCP endpoints)
- GITHUB_OAUTH_CLIENT_ID
- GITHUB_OAUTH_CLIENT_SECRET
- GITHUB_OAUTH_REDIRECT_URI
- UI_ORIGIN and ALLOWED_ORIGINS (optional CORS settings)
- SQLITE_DB_PATH (optional; defaults to /tmp/loopiter.sqlite3)

## Tests

Run: python -m unittest discover -s backend/tests -p "test_*.py" -v

Runtime dependencies are Python's standard library only.
