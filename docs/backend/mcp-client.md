# Remote MCP client

Source: backend/mcp_client.py
Purpose: connect to remote Model Context Protocol servers, negotiate HTTP transports, discover tool schemas and call tools.

## Supported transports

The client supports two remote HTTP transports:

- Streamable HTTP using protocol version 2025-03-26.
- Legacy HTTP + SSE using protocol version 2024-11-05.

It does not launch stdio MCP servers. The import parser explicitly marks configurations with a local command but no remote URL as skipped; the historical message explains that stdio runtimes were disabled for the small Render service.

## Configuration import

parse_mcp_servers_import() accepts JSON text or a Python object. It recognizes:
- The conventional mcpServers property.
- A servers wrapper.
- One direct server object containing url, serverUrl or endpoint.
- A direct mapping of server names to configuration objects.

Each accepted connection needs a name and remote URL. Transport aliases are normalized to streamable_http, sse or auto. Optional request headers are copied. A bearerToken convenience value is converted to an Authorization Bearer header when no Authorization header is supplied. enabled/disabled values determine the imported connection state. The parser returns valid server definitions and skipped entries with reasons.

## Streamable HTTP session

_StreamableHTTPSession sends JSON-RPC requests using HTTP POST. It performs the MCP initialize handshake, tracks Mcp-Session-Id when the server returns one, includes the negotiated MCP-Protocol-Version, and supports JSON or SSE-formatted POST responses. Requests are correlated by generated JSON-RPC IDs. Notifications use a separate no-ID request shape. Session close sends the MCP session-delete operation when a session identifier is available.

## Legacy SSE session

_LegacySSESession opens a long-lived GET stream and requires text/event-stream. A reader thread processes event and data fields, waits for the endpoint event and correlates JSON-RPC responses by request ID. The advertised POST endpoint is resolved relative to the original URL and must remain same-origin; cross-origin advertised endpoints are rejected. The session sends JSON-RPC requests to that endpoint and signals waiting callers when a matching response arrives.

## Negotiation and tool operations

RemoteMCPClient._connect() can be given an explicit transport. In auto mode it tries Streamable HTTP first, closes failed setup attempts, then tries legacy SSE. The default request timeout is 25 seconds.

discover_tools() connects, initializes, calls tools/list, follows pagination cursors, and normalizes each tool to name, description and input schema. call_tool() invokes tools/call, records the remote transport used and formats returned content. Inline binary/image payloads are omitted from textual output; the output string is capped at 24,000 characters.

## Security and errors

Every remote endpoint is validated with security.validate_outbound_url() and opened with open_safe_url(). The client therefore relies on scheme/hostname/DNS-address checks and redirect validation rather than plain urlopen() for arbitrary MCP destinations.

MCPClientError represents negotiation, transport, JSON-RPC, timeout and remote-response failures. SSRFBlockedError is raised when a target URL or redirect violates the outbound URL policy.

## Integration

The old server.py exposed MCP list/create/import/discovery/tool-test operations and persisted server configuration through TzoneDatabase. The transport client itself did not own persistent configuration. Both the MCP client and its route handlers are outside the preserved NVIDIA package and were removed.