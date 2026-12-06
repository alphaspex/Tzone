"""Shared NVIDIA NIM transport for the Tzone Nemotron wrappers.

Uses only Python's standard library; no extra runtime dependency is required.
Includes a thread-safe 30 RPM sliding-window pacer, HTTP 429 / transient 5xx
retry with Retry-After support, high-throughput SSE streaming, and zero-property
tool-call argument sanitization.
"""
from __future__ import annotations

from collections import deque
import json
import os
import random
import re
import threading
import time
from typing import Any, Callable, Iterator
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

NVIDIA_CHAT_COMPLETIONS_URL = "https://integrate.api.nvidia.com/v1/chat/completions"

RETRYABLE_HTTP_STATUSES = {429, 502, 503, 504}


class NVIDIAAPIError(RuntimeError):
    """An NVIDIA API error, including the HTTP status and response body."""

    def __init__(
        self,
        status_code: int,
        response_body: str,
        retry_after: float | None = None,
    ) -> None:
        self.status_code = status_code
        self.response_body = response_body
        self.retry_after = retry_after
        super().__init__(
            f"NVIDIA API returned HTTP {status_code}: {response_body[:2000]}"
        )


class SlidingWindowRateLimiter:
    """Thread-safe sliding-window rate limiter (default: 30 requests per 60s)."""

    def __init__(
        self,
        max_requests: int | None = None,
        window_seconds: float = 60.0,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        env_rpm = int(os.environ.get("NVIDIA_RPM_LIMIT", "30") or "30")
        self.max_requests = max(1, int(max_requests if max_requests is not None else env_rpm))
        self.window_seconds = max(1.0, float(window_seconds))
        self._sleep = sleep_fn
        self._clock = clock_fn
        self._timestamps: deque[float] = deque()
        self._lock = threading.Lock()

    def acquire(self, on_wait: Callable[[float], None] | None = None) -> float:
        """Reserve a slot in the sliding window, sleeping if at capacity.

        Returns total seconds waited.
        """
        total_waited = 0.0
        while True:
            with self._lock:
                now = self._clock()
                cutoff = now - self.window_seconds
                while self._timestamps and self._timestamps[0] <= cutoff:
                    self._timestamps.popleft()

                if len(self._timestamps) < self.max_requests:
                    self._timestamps.append(now)
                    return total_waited

                oldest = self._timestamps[0]
                wait_s = max(0.02, (oldest + self.window_seconds) - now + 0.03)

            if on_wait is not None:
                try:
                    on_wait(wait_s)
                except Exception:
                    pass
            self._sleep(wait_s)
            total_waited += wait_s

    def current_window_count(self) -> int:
        with self._lock:
            now = self._clock()
            cutoff = now - self.window_seconds
            while self._timestamps and self._timestamps[0] <= cutoff:
                self._timestamps.popleft()
            return len(self._timestamps)


GLOBAL_NIM_PACER = SlidingWindowRateLimiter()


def sanitize_tool_call_arguments(
    tool_name: str,
    raw_arguments: Any,
    tools: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Parse tool-call JSON arguments and strip invented keys on zero-property tools.

    vLLM / NIM can emit invented keys when a tool declares zero properties (`"properties": {}`).
    When `properties` is empty or omitted on a tool schema, this function unconditionally
    returns `{}`.
    """
    tool_schema: dict[str, Any] | None = None
    if isinstance(tools, list):
        for entry in tools:
            if not isinstance(entry, dict):
                continue
            fn = entry.get("function") if entry.get("type") == "function" else entry
            if isinstance(fn, dict) and fn.get("name") == tool_name:
                params = fn.get("parameters")
                if isinstance(params, dict):
                    tool_schema = params
                else:
                    tool_schema = {"type": "object", "properties": {}}
                break

    if tool_schema is not None:
        props = tool_schema.get("properties")
        if not isinstance(props, dict) or len(props) == 0:
            return {}

    parsed: Any = {}
    if isinstance(raw_arguments, dict):
        parsed = dict(raw_arguments)
    elif isinstance(raw_arguments, str):
        text = raw_arguments.strip()
        if text:
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError:
                # Attempt recovery if multiple JSON objects or trailing noise occurred
                match = re.search(r"\{.*\}", text, flags=re.DOTALL)
                if match:
                    try:
                        parsed = json.loads(match.group(0))
                    except json.JSONDecodeError:
                        parsed = {}
                else:
                    parsed = {}

    if not isinstance(parsed, dict):
        parsed = {}

    if tool_schema is not None and tool_schema.get("additionalProperties") is False:
        allowed_keys = set((tool_schema.get("properties") or {}).keys())
        parsed = {k: v for k, v in parsed.items() if k in allowed_keys}

    return parsed


_THINK_TAG_RE = re.compile(r"^\s*<think>.*?</think>\s*", flags=re.DOTALL)


def strip_residual_thinking(text: str) -> str:
    """Strip any residual empty `<think>...</think>` prefix if emitted by an endpoint."""
    if not isinstance(text, str) or "<think>" not in text:
        return text or ""
    return _THINK_TAG_RE.sub("", text)


def _parse_retry_after(headers: Any) -> float | None:
    if headers is None:
        return None
    raw = headers.get("Retry-After") or headers.get("retry-after") or headers.get("x-ratelimit-reset-requests")
    if not raw:
        return None
    try:
        val = float(str(raw).strip().rstrip("s"))
        if 0 < val <= 120:
            return val
    except ValueError:
        pass
    return None


def _validate_payload(
    payload: dict[str, Any],
    *,
    allowed_parameters: set[str],
    max_tokens_limit: int | None,
    allow_nullable_stream: bool,
) -> None:
    unknown = set(payload) - ({"model", "messages"} | allowed_parameters)
    if unknown:
        names = ", ".join(sorted(unknown))
        raise TypeError(f"Unsupported parameter(s) for this model: {names}")

    messages = payload.get("messages")
    if not isinstance(messages, list) or not messages:
        raise ValueError("messages must be a non-empty list of message objects")

    temperature = payload.get("temperature")
    if temperature is not None:
        if isinstance(temperature, bool) or not isinstance(temperature, (int, float)):
            raise TypeError("temperature must be a number")
        if not 0 <= temperature <= 2:
            raise ValueError("temperature must be between 0 and 2")

    top_p = payload.get("top_p")
    if top_p is not None:
        if isinstance(top_p, bool) or not isinstance(top_p, (int, float)):
            raise TypeError("top_p must be a number")
        if not 0 < top_p <= 1:
            raise ValueError("top_p must be greater than 0 and at most 1")

    max_tokens = payload.get("max_tokens")
    if max_tokens is not None:
        if isinstance(max_tokens, bool) or not isinstance(max_tokens, int):
            raise TypeError("max_tokens must be an integer or None")
        if max_tokens < 1:
            raise ValueError("max_tokens must be at least 1")
        if max_tokens_limit is not None and max_tokens > max_tokens_limit:
            raise ValueError(f"max_tokens must not exceed {max_tokens_limit}")

    reasoning_budget = payload.get("reasoning_budget")
    if reasoning_budget is not None:
        if isinstance(reasoning_budget, bool) or not isinstance(reasoning_budget, int):
            raise TypeError("reasoning_budget must be an integer")
        if not -1 <= reasoning_budget <= 32768:
            raise ValueError("reasoning_budget must be between -1 and 32768")

    reasoning_effort = payload.get("reasoning_effort")
    if reasoning_effort is not None and reasoning_effort not in {"none", "low", "high"}:
        raise ValueError("reasoning_effort must be one of: none, low, high")

    stream = payload.get("stream")
    if stream is None and allow_nullable_stream:
        return
    if stream is not None and not isinstance(stream, bool):
        raise TypeError("stream must be a boolean" + (" or None" if allow_nullable_stream else ""))


def _iter_sse(response: Any) -> Iterator[Any]:
    """Yield decoded JSON event objects from a server-sent-events response at line speed."""
    data_lines: list[str] = []

    def decode_event(lines: list[str]) -> Any:
        data = "\n".join(lines)
        if data.strip() == "[DONE]":
            return _STREAM_DONE
        try:
            return json.loads(data)
        except json.JSONDecodeError:
            return data

    try:
        while True:
            raw_line = response.readline()
            if not raw_line:
                break
            line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
            if not line:
                if data_lines:
                    event = decode_event(data_lines)
                    data_lines.clear()
                    if event is _STREAM_DONE:
                        return
                    yield event
                continue
            if line.startswith(":"):
                # SSE keep-alive comment
                continue
            if line.startswith("data:"):
                data_lines.append(line[5:].lstrip())

        if data_lines:
            event = decode_event(data_lines)
            if event is not _STREAM_DONE:
                yield event
    finally:
        response.close()


_STREAM_DONE = object()


def post_chat_completion(
    *,
    model: str,
    messages: list[dict[str, Any]],
    parameters: dict[str, Any],
    allowed_parameters: set[str],
    defaults: dict[str, Any],
    api_key: str | None,
    timeout: float,
    max_tokens_limit: int | None = None,
    allow_nullable_stream: bool = False,
    pacer: SlidingWindowRateLimiter | None = None,
    max_retries: int = 4,
    on_pace_wait: Callable[[float], None] | None = None,
    on_retry: Callable[[int, int, float], None] | None = None,
) -> dict[str, Any] | Iterator[Any]:
    """Build and send the fixed NVIDIA chat-completions shape for one model."""
    key = api_key or os.environ.get("NVIDIA_API_KEY")
    if not key:
        raise RuntimeError(
            "NVIDIA_API_KEY is not set. Add it to the backend environment or pass api_key."
        )
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
        raise ValueError("timeout must be a positive number of seconds")

    unexpected = set(parameters) - allowed_parameters
    if unexpected:
        names = ", ".join(sorted(unexpected))
        raise TypeError(f"Unsupported parameter(s) for {model}: {names}")

    body_parameters = {**defaults, **parameters}
    payload = {"model": model, "messages": messages, **body_parameters}
    _validate_payload(
        payload,
        allowed_parameters=allowed_parameters,
        max_tokens_limit=max_tokens_limit,
        allow_nullable_stream=allow_nullable_stream,
    )

    try:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise TypeError(f"Request parameters must be JSON serializable: {exc}") from exc

    is_streaming = bool(payload.get("stream"))
    active_pacer = pacer if pacer is not None else GLOBAL_NIM_PACER
    retries = max(0, int(max_retries))

    response = None
    for attempt in range(retries + 1):
        active_pacer.acquire(on_wait=on_pace_wait)
        request = Request(
            NVIDIA_CHAT_COMPLETIONS_URL,
            data=body,
            method="POST",
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
                "Accept": "text/event-stream" if is_streaming else "application/json",
            },
        )
        try:
            response = urlopen(request, timeout=float(timeout))
            break
        except HTTPError as exc:
            error_body = exc.read().decode("utf-8", errors="replace")
            retry_after = _parse_retry_after(exc.headers)
            if exc.code in RETRYABLE_HTTP_STATUSES and attempt < retries:
                backoff = retry_after if retry_after is not None else min(30.0, (1.5 * (2 ** attempt)) + random.uniform(0.1, 0.5))
                if on_retry is not None:
                    try:
                        on_retry(attempt + 1, exc.code, backoff)
                    except Exception:
                        pass
                time.sleep(backoff)
                continue
            raise NVIDIAAPIError(exc.code, error_body, retry_after=retry_after) from exc
        except URLError as exc:
            if attempt < retries:
                backoff = min(15.0, (1.0 * (2 ** attempt)) + random.uniform(0.1, 0.4))
                if on_retry is not None:
                    try:
                        on_retry(attempt + 1, 0, backoff)
                    except Exception:
                        pass
                time.sleep(backoff)
                continue
            raise RuntimeError(f"Could not reach NVIDIA NIM: {exc.reason}") from exc

    assert response is not None
    content_type = response.headers.get_content_type()
    if is_streaming and content_type == "text/event-stream":
        return _iter_sse(response)

    try:
        raw_response = response.read()
        status_code = response.getcode()
    finally:
        response.close()

    text = raw_response.decode("utf-8", errors="replace")
    try:
        return json.loads(text) if text else {}
    except json.JSONDecodeError as exc:
        raise NVIDIAAPIError(status_code, text) from exc


def invoke_model(
    *,
    model: str,
    messages: list[dict[str, Any]],
    parameters: dict[str, Any],
    allowed_parameters: set[str],
    defaults: dict[str, Any],
    api_key: str | None = None,
    timeout: float = 300,
    max_tokens_limit: int | None = None,
    allow_nullable_stream: bool = False,
    pacer: SlidingWindowRateLimiter | None = None,
    max_retries: int = 4,
    on_pace_wait: Callable[[float], None] | None = None,
    on_retry: Callable[[int, int, float], None] | None = None,
) -> dict[str, Any] | Iterator[Any]:
    """Internal entry point shared by the two public model-specific methods."""
    return post_chat_completion(
        model=model,
        messages=messages,
        parameters=parameters,
        allowed_parameters=allowed_parameters,
        defaults=defaults,
        api_key=api_key,
        timeout=timeout,
        max_tokens_limit=max_tokens_limit,
        allow_nullable_stream=allow_nullable_stream,
        pacer=pacer,
        max_retries=max_retries,
        on_pace_wait=on_pace_wait,
        on_retry=on_retry,
    )


def consume_nemotron_stream(
    stream_or_dict: dict[str, Any] | Iterator[Any],
    *,
    tools: list[dict[str, Any]] | None = None,
    on_content_delta: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Consume a streaming SSE iterator (or non-stream dict) into a normalized result.

    Streams content deltas immediately via `on_content_delta`, reassembles streamed
    `tool_calls`, sanitizes zero-property tool arguments, and measures live TPS.
    """
    started_at = time.perf_counter()
    first_token_at: float | None = None
    content_parts: list[str] = []
    tool_calls_by_idx: dict[int, dict[str, Any]] = {}
    finish_reason: str | None = None
    usage: dict[str, Any] = {}
    chunk_count = 0

    if isinstance(stream_or_dict, dict):
        choices = stream_or_dict.get("choices") or []
        msg = choices[0].get("message", {}) if choices and isinstance(choices[0], dict) else {}
        raw_content = msg.get("content") or ""
        if isinstance(raw_content, list):
            raw_content = "".join(p.get("text", "") for p in raw_content if isinstance(p, dict))
        clean_text = strip_residual_thinking(str(raw_content))
        if clean_text and on_content_delta is not None:
            on_content_delta(clean_text)
        raw_tcs = msg.get("tool_calls") or []
        normalized_tcs = []
        for idx, tc in enumerate(raw_tcs):
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function") or {}
            name = str(fn.get("name") or "")
            sanitized_args = sanitize_tool_call_arguments(name, fn.get("arguments"), tools)
            normalized_tcs.append(
                {
                    "id": str(tc.get("id") or f"call_{idx}"),
                    "type": "function",
                    "function": {
                        "name": name,
                        "arguments": json.dumps(sanitized_args, ensure_ascii=False),
                    },
                    "parsed_arguments": sanitized_args,
                }
            )
        elapsed = max(0.001, time.perf_counter() - started_at)
        usage_obj = stream_or_dict.get("usage") if isinstance(stream_or_dict.get("usage"), dict) else {}
        comp_tokens = int(usage_obj.get("completion_tokens") or max(1, len(clean_text) // 4) if clean_text else 0)
        return {
            "content": clean_text,
            "tool_calls": normalized_tcs,
            "finish_reason": choices[0].get("finish_reason") if choices else None,
            "usage": usage_obj,
            "duration_ms": round(elapsed * 1000, 1),
            "tps": round(comp_tokens / elapsed, 1) if comp_tokens > 0 else 0.0,
        }

    for event in stream_or_dict:
        if not isinstance(event, dict):
            continue
        if isinstance(event.get("usage"), dict) and event["usage"]:
            usage = event["usage"]
        choices = event.get("choices")
        if not isinstance(choices, list) or not choices:
            continue
        choice = choices[0]
        if not isinstance(choice, dict):
            continue
        if choice.get("finish_reason"):
            finish_reason = choice["finish_reason"]

        delta = choice.get("delta") or {}
        if not isinstance(delta, dict):
            continue

        text_delta = delta.get("content")
        if isinstance(text_delta, str) and text_delta:
            if first_token_at is None:
                first_token_at = time.perf_counter()
            chunk_count += 1
            content_parts.append(text_delta)
            if on_content_delta is not None:
                on_content_delta(text_delta)

        tc_deltas = delta.get("tool_calls")
        if isinstance(tc_deltas, list):
            for tc_delta in tc_deltas:
                if not isinstance(tc_delta, dict):
                    continue
                if first_token_at is None:
                    first_token_at = time.perf_counter()
                idx = int(tc_delta.get("index", 0) or 0)
                slot = tool_calls_by_idx.setdefault(
                    idx,
                    {"id": "", "type": "function", "name": "", "arguments_parts": []},
                )
                if tc_delta.get("id"):
                    slot["id"] = str(tc_delta["id"])
                fn_delta = tc_delta.get("function")
                if isinstance(fn_delta, dict):
                    if fn_delta.get("name"):
                        slot["name"] += str(fn_delta["name"])
                    if fn_delta.get("arguments"):
                        slot["arguments_parts"].append(str(fn_delta["arguments"]))

    ended_at = time.perf_counter()
    total_elapsed = max(0.001, ended_at - started_at)
    gen_window = max(0.001, ended_at - (first_token_at or started_at))
    full_content = strip_residual_thinking("".join(content_parts))

    normalized_tool_calls: list[dict[str, Any]] = []
    for idx in sorted(tool_calls_by_idx.keys()):
        slot = tool_calls_by_idx[idx]
        name = slot["name"].strip()
        if not name:
            continue
        raw_args_str = "".join(slot["arguments_parts"])
        sanitized_args = sanitize_tool_call_arguments(name, raw_args_str, tools)
        normalized_tool_calls.append(
            {
                "id": slot["id"] or f"call_{idx}_{int(ended_at * 1000)}",
                "type": "function",
                "function": {
                    "name": name,
                    "arguments": json.dumps(sanitized_args, ensure_ascii=False),
                },
                "parsed_arguments": sanitized_args,
            }
        )

    comp_tokens = int(usage.get("completion_tokens") or 0)
    if comp_tokens <= 0:
        approx_chars = len(full_content) + sum(
            len(tc["function"]["arguments"]) + len(tc["function"]["name"])
            for tc in normalized_tool_calls
        )
        comp_tokens = max(chunk_count, approx_chars // 4) if approx_chars > 0 else 0

    return {
        "content": full_content,
        "tool_calls": normalized_tool_calls,
        "finish_reason": finish_reason,
        "usage": usage,
        "duration_ms": round(total_elapsed * 1000, 1),
        "tps": round(comp_tokens / gen_window, 1) if comp_tokens > 0 else 0.0,
    }
