# Security and authentication

This document covers security.py and the authentication/session logic formerly embedded in server.py.

## Password authentication

The old API accepted the shared application password through either:
- X-Tzone-Password request header.
- A JSON password property for login/authentication requests.

Comparisons used secrets.compare_digest() rather than ordinary string equality. On Render, ACCESS_PASSWORD was mandatory. The old local-development fallback was not suitable for production.

## Browser session

Successful /api/login or /api/auth created a signed session token:
- HMAC-SHA256 signature using JWT_SECRET.
- JWT-shaped header declaring HS256.
- Claims included issuer tzone, subject ui-shell, issued-at, expiry and a random token ID.
- Expiration was 30 days after issue.
- Browser cookie name: tzone_session.
- Cookie attributes: Path=/, Max-Age=2592000, HttpOnly, Secure, SameSite=None.

Render required JWT_SECRET; local mode derived a fallback from the local password. /api/session returned cookie validity without returning the token itself.

## CORS and origin controls

UI_ORIGIN was the primary allowed browser origin; ALLOWED_ORIGINS added comma-separated origins. CORS responses echoed an allowed origin, set Vary: Origin and allowed credentials. Preflight responses listed GET/POST/PUT/PATCH/DELETE/OPTIONS and Content-Type, Authorization and X-Tzone-Password headers.

Cookie-protected requests also checked the Origin header when supplied. The shell WebSocket extension applied the same origin allowlist before upgrading the connection.

## SSRF protection for outbound URLs

validate_outbound_url() was built for user-configured MCP URLs and OAuth discovery/metadata URLs. It:
1. Allows only HTTP and HTTPS.
2. Rejects username/password credentials embedded in URLs.
3. Rejects known metadata, localhost and internal hostnames, including .localhost, .local, .internal and .lan suffixes.
4. Resolves DNS and checks every returned IPv4/IPv6 address.
5. Rejects loopback, private, link-local, multicast, unspecified, reserved and non-global addresses, plus explicit carrier-grade NAT ranges.
6. Validates direct IP literals and IPv4-mapped IPv6 addresses.

SafeSSRFRedirectHandler validates every redirect destination before following it. open_safe_url() validates the starting URL and uses the safe opener. A loopback exception existed only as an explicitly named test hook.

## Header-secret masking

MCP connection headers were returned to the UI in masked form. A small allowlist of benign headers remained visible (for example Accept, Content-Type and MCP-Protocol-Version); unknown/custom headers defaulted to secret. Masking handled Bearer values specially and retained only a short suffix for longer secret values.

merge_masked_headers() prevented a UI round trip of the mask placeholder from overwriting a real stored secret with the placeholder text.

## Limits and boundaries

These controls protected the former Tzone backend's shared-password UI and outbound MCP integrations. They are not part of the NVIDIA model package. The NVIDIA package separately requires NVIDIA_API_KEY and uses HTTPS to the fixed NVIDIA endpoint; it does not contain the former UI session or CORS server logic.