"""Shared NVIDIA NIM transport for the Tzone Nemotron wrappers.

Uses only Python's standard library; no extra runtime dependency is required.
"""
from __future__ import annotations

import json
import os
from typing import Any, Iterator
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

NVIDIA_CHAT_COMPLETIONS_URL = "https://integrate.api.nvidia.com/v1/chat/completions"


class NVIDIAAPIError(RuntimeError):
    """An NVIDIA API error, including the HTTP status and response body."""

    def __init__(self, status_code: int, response_body: str) -> None:
        self.status_code = status_code
        self.response_body = response_body
        super().__init__(
            f"NVIDIA API returned HTTP {status_code}: {response_body[:2000]}"
        )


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
    """Yield decoded JSON event objects from a server-sent-events response."""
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
        for raw_line in response:
            line = raw_line.decode("utf-8").rstrip("\r\n")
            if not line:
                if data_lines:
                    event = decode_event(data_lines)
                    data_lines.clear()
                    if event is _STREAM_DONE:
                        return
                    yield event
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
    except HTTPError as exc:
        error_body = exc.read().decode("utf-8", errors="replace")
        raise NVIDIAAPIError(exc.code, error_body) from exc
    except URLError as exc:
        raise RuntimeError(f"Could not reach NVIDIA NIM: {exc.reason}") from exc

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
    )
