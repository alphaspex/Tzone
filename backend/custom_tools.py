"""Custom HTTP / Webhook Tool Engine (`{{param}}` templates + JSON Schema + SSRF protection)."""
from __future__ import annotations

import io
import json
import re
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request

from media_store import CHUNK_SIZE, MediaStore, normalize_mime_and_modality
from security import open_safe_url, validate_outbound_url

TOOL_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
PLACEHOLDER_RE = re.compile(r"\{\{\s*([a-zA-Z0-9_.-]+)\s*\}\}")
QUOTED_PLACEHOLDER_RE = re.compile(r'"\{\{\s*([a-zA-Z0-9_.-]+)\s*\}\}"')

MAX_TEXT_RESPONSE_BYTES = 512 * 1024


def validate_custom_tool_definition(
    *,
    name: str,
    method: str,
    url_template: str,
    parameters_schema: Any,
    _allow_loopback_test: bool = False,
) -> None:
    clean_name = (name or "").strip()
    if not TOOL_NAME_RE.match(clean_name):
        raise ValueError(
            "Tool name must be 1–64 characters using only letters, numbers, underscores, or hyphens."
        )
    if clean_name == "inspect_media" or clean_name.startswith("mcp__"):
        raise ValueError(f"Tool name '{clean_name}' is reserved.")

    upper = (method or "POST").strip().upper()
    if upper not in ("GET", "POST", "PUT", "PATCH", "DELETE"):
        raise ValueError(f"Unsupported HTTP method '{upper}'.")

    raw_url = (url_template or "").strip()
    if not raw_url:
        raise ValueError("URL template is required.")

    # Replace {{param}} with a benign token to validate static host/scheme against SSRF immediately
    probe_url = PLACEHOLDER_RE.sub("sample", raw_url)
    validate_outbound_url(probe_url, _allow_loopback_test=_allow_loopback_test)

    if parameters_schema is not None and not isinstance(parameters_schema, dict):
        raise ValueError("parameters_schema must be a JSON Schema object.")


def _lookup_arg(arguments: dict[str, Any], key: str) -> Any:
    if key in arguments:
        return arguments[key]
    cur: Any = arguments
    for part in key.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return ""
    return cur


def render_url_template(url_template: str, arguments: dict[str, Any]) -> str:
    def _repl(match: re.Match[str]) -> str:
        val = _lookup_arg(arguments, match.group(1))
        if val is None:
            return ""
        if isinstance(val, (dict, list)):
            return quote(json.dumps(val, ensure_ascii=False), safe="")
        return quote(str(val), safe="")

    return PLACEHOLDER_RE.sub(_repl, url_template)


def render_header_template(value_template: str, arguments: dict[str, Any]) -> str:
    def _repl(match: re.Match[str]) -> str:
        val = _lookup_arg(arguments, match.group(1))
        if val is None:
            return ""
        # Prevent CRLF header injection
        return str(val).replace("\r", "").replace("\n", "")

    return PLACEHOLDER_RE.sub(_repl, value_template)


def render_body_template(body_template: str, arguments: dict[str, Any]) -> str:
    """Render `{{param}}` placeholders in a request body safely for JSON or raw text."""
    # First handle `"{{param}}"` inside JSON strings so quotes/newlines are JSON-escaped cleanly
    def _quoted_repl(match: re.Match[str]) -> str:
        val = _lookup_arg(arguments, match.group(1))
        if val is None:
            return '""'
        if isinstance(val, str):
            return json.dumps(val, ensure_ascii=False)
        return json.dumps(str(val), ensure_ascii=False)

    rendered = QUOTED_PLACEHOLDER_RE.sub(_quoted_repl, body_template)

    # Then handle unquoted `{{param}}`
    def _raw_repl(match: re.Match[str]) -> str:
        val = _lookup_arg(arguments, match.group(1))
        if val is None:
            return "null"
        if isinstance(val, (dict, list, bool, int, float)):
            return json.dumps(val, ensure_ascii=False)
        return str(val)

    return PLACEHOLDER_RE.sub(_raw_repl, rendered)


def extract_json_path(data: Any, dot_path: str) -> Any:
    clean = (dot_path or "").strip()
    if not clean:
        return data
    cur = data
    for token in clean.split("."):
        if not token:
            continue
        if isinstance(cur, list):
            try:
                idx = int(token)
                cur = cur[idx]
            except (ValueError, IndexError):
                return None
        elif isinstance(cur, dict):
            cur = cur.get(token)
        else:
            return None
    return cur


def execute_custom_http_tool(
    tool: dict[str, Any],
    arguments: dict[str, Any] | None,
    *,
    media_store: MediaStore | None = None,
    conversation_id: str | None = None,
    _allow_loopback_test: bool = False,
) -> dict[str, Any]:
    """Render `{{param}}` templates, validate outbound URL for SSRF, and execute HTTP webhook."""
    args = arguments if isinstance(arguments, dict) else {}
    method = str(tool.get("method") or "POST").upper()
    rendered_url = render_url_template(str(tool.get("url_template") or ""), args)

    # CRITICAL: Validate AFTER template rendering so parameter injection cannot target internal IPs
    safe_url = validate_outbound_url(rendered_url, _allow_loopback_test=_allow_loopback_test)

    raw_headers = tool.get("headers") if isinstance(tool.get("headers"), dict) else {}
    req_headers: dict[str, str] = {"User-Agent": "TzoneCustomTool/2.0"}
    for hk, hv in raw_headers.items():
        clean_key = str(hk).strip().replace("\r", "").replace("\n", "")
        if clean_key:
            req_headers[clean_key] = render_header_template(str(hv), args)

    body_bytes: bytes | None = None
    body_tpl = str(tool.get("body_template") or "")
    if method in ("POST", "PUT", "PATCH", "DELETE"):
        if body_tpl.strip():
            rendered_body = render_body_template(body_tpl, args)
            body_bytes = rendered_body.encode("utf-8")
            if not any(k.lower() == "content-type" for k in req_headers):
                req_headers["Content-Type"] = "application/json; charset=utf-8"
        elif method in ("POST", "PUT", "PATCH") and args:
            # If no template was set and params weren't all consumed in URL, send JSON body
            url_vars = set(PLACEHOLDER_RE.findall(str(tool.get("url_template") or "")))
            unused_args = {k: v for k, v in args.items() if k not in url_vars}
            if unused_args:
                body_bytes = json.dumps(unused_args, ensure_ascii=False).encode("utf-8")
                if not any(k.lower() == "content-type" for k in req_headers):
                    req_headers["Content-Type"] = "application/json; charset=utf-8"

    timeout = float(max(1, min(int(tool.get("timeout_seconds") or 30), 120)))
    req = Request(safe_url, data=body_bytes, method=method, headers=req_headers)
    started = time.perf_counter()

    status_code = 0
    resp_ctype = ""
    raw_buf = bytearray()
    created_media: list[dict[str, Any]] = []

    try:
        resp = open_safe_url(req, timeout=timeout, _allow_loopback_test=_allow_loopback_test)
        try:
            status_code = int(resp.getcode() or 200)
            resp_ctype = (resp.headers.get_content_type() or "").lower()

            # Check if response is supported binary media -> stream straight to MediaStore!
            is_supported_media = False
            if media_store is not None and resp_ctype.startswith(("image/", "audio/", "video/")):
                try:
                    normalize_mime_and_modality(resp_ctype, safe_url)
                    is_supported_media = True
                except ValueError:
                    is_supported_media = False

            if is_supported_media and media_store is not None:
                stored = media_store.store_stream(
                    resp,
                    filename=f"{tool.get('name', 'webhook')}_media",
                    mime_type=resp_ctype,
                    conversation_id=conversation_id,
                    source="custom_tool",
                )
                created_media.append(stored)
                duration_ms = round((time.perf_counter() - started) * 1000, 1)
                summary_payload = {
                    "status_code": status_code,
                    "media_id": stored["id"],
                    "modality": stored["modality"],
                    "mime_type": stored["mime_type"],
                    "storage_uri": stored["storage_uri"],
                    "instruction": (
                        f"Call inspect_media(media_id_or_url='{stored['id']}', "
                        f"prompt='...', modality='{stored['modality']}') to inspect this media."
                    ),
                }
                return {
                    "ok": 200 <= status_code < 400,
                    "status_code": status_code,
                    "duration_ms": duration_ms,
                    "output": json.dumps(summary_payload, ensure_ascii=False),
                    "media_assets": created_media,
                }

            while len(raw_buf) < MAX_TEXT_RESPONSE_BYTES:
                chunk = resp.read(min(CHUNK_SIZE, MAX_TEXT_RESPONSE_BYTES - len(raw_buf)))
                if not chunk:
                    break
                raw_buf.extend(chunk)
        finally:
            resp.close()
    except HTTPError as exc:
        status_code = int(exc.code)
        err_text = exc.read(65536).decode("utf-8", errors="replace")
        duration_ms = round((time.perf_counter() - started) * 1000, 1)
        return {
            "ok": False,
            "status_code": status_code,
            "duration_ms": duration_ms,
            "output": f"HTTP {status_code}: {err_text[:8000]}",
            "media_assets": [],
        }
    except URLError as exc:
        duration_ms = round((time.perf_counter() - started) * 1000, 1)
        return {
            "ok": False,
            "status_code": 0,
            "duration_ms": duration_ms,
            "output": f"Webhook connection failed: {exc.reason}",
            "media_assets": [],
        }

    duration_ms = round((time.perf_counter() - started) * 1000, 1)
    text_body = bytes(raw_buf).decode("utf-8", errors="replace")
    del raw_buf

    extract_path = str(tool.get("response_extract_path") or "").strip()
    if extract_path or resp_ctype == "application/json":
        try:
            parsed_json = json.loads(text_body)
            target = extract_json_path(parsed_json, extract_path) if extract_path else parsed_json
            formatted = (
                target
                if isinstance(target, str)
                else json.dumps(target, ensure_ascii=False, indent=2)
            )
            return {
                "ok": 200 <= status_code < 400,
                "status_code": status_code,
                "duration_ms": duration_ms,
                "output": formatted[:24000],
                "media_assets": [],
            }
        except json.JSONDecodeError:
            pass

    return {
        "ok": 200 <= status_code < 400,
        "status_code": status_code,
        "duration_ms": duration_ms,
        "output": text_body[:24000] if text_body else f"(HTTP {status_code} empty response)",
        "media_assets": [],
    }
