"""NVIDIA Nemotron 3.5 Super VL 120B A12B request schema and callable.

Official API reference:
https://build.nvidia.com/nvidia/nemotron-3.5-super-vl-120b-a12b/apireference
"""
from __future__ import annotations

from typing import Any, Iterator

from ._client import invoke_model

MODEL = "nvidia/nemotron-3.5-super-vl-120b-a12b"

# Complete documented POST body parameters for this model:
#
# model (required by the endpoint; fixed to MODEL below)
#   string; default: this module's MODEL constant.
#
# messages (required; minimum 1 item)
#   list[object]. Each message supports:
#   - role (required string enum): developer | system | user | assistant | tool | function.
#   - content (optional): string | list[object] | null. Use content parts for
#     multimodal input; for example text parts and image_url parts containing
#     an image URL or data URI. The model supports text, image and video input.
#   - name (optional string): optional message/participant name.
#   - tool_call_id (optional string): identifies the tool call for a tool result.
#   - tool_calls (optional list[object]): assistant tool-call definitions.
#   - reasoning_content (optional string | null): separate reasoning text.
#   - function_call (optional object | null): legacy; prefer tool_calls.
#
# temperature (optional number; default 1; range 0..2)
#   Higher values are less deterministic. NVIDIA advises not changing both
#   temperature and top_p in the same request.
#
# top_p (optional number; default 0.95; exclusive minimum 0, maximum 1)
#   Nucleus-sampling probability mass. Do not usually tune alongside temperature.
#
# max_tokens (optional integer; default 16384; range 1..131072)
#   Maximum generated tokens. NVIDIA's hosted completion budget is capped at 131072.
#
# reasoning_effort (optional string enum; default none)
#   none | low | high. Controls the model's reasoning mode.
#
# seed (optional integer | null; default 42)
#   Best-effort deterministic sampling when all other parameters are held constant.
#
# stream (optional boolean; default true)
#   true returns server-sent event chunks; false returns one JSON response.
#
# stop (optional string | list[string] | null)
#   One stop string or a list of stop strings.
#
# tools (optional list[object])
#   Tool/function definitions available to the model.
#
# tool_choice (optional string | object)
#   Tool selection mode or a specific function selection object.
#
# parallel_tool_calls (optional boolean; default true)
#   Whether the model may request multiple tools in one response.
#
# response_format (optional object)
#   Structured response configuration. The documented type choices are text,
#   json_object and json_schema. A json_schema format includes name, strict
#   and schema fields.
#
# stream_options (optional object)
#   Stream usage configuration: include_usage (boolean) and
#   continuous_usage_stats (boolean).
#
# chat_template_kwargs (optional object)
#   NVIDIA chat-template options. Prefer reasoning_effort for none/low/high.
#   The NVIDIA example also demonstrates enable_thinking as a template option.
#
# HTTP headers:
#   Authorization: Bearer NVIDIA_API_KEY (required)
#   Content-Type: application/json (required)
#   Accept: application/json or text/event-stream (selected from stream)
#
# The wrapper fixes model and messages, applies the documented defaults, and
# accepts any of the remaining documented body fields as keyword parameters.

ALLOWED_PARAMETERS = {
    "temperature",
    "top_p",
    "max_tokens",
    "reasoning_effort",
    "seed",
    "stream",
    "stop",
    "tools",
    "tool_choice",
    "parallel_tool_calls",
    "response_format",
    "stream_options",
    "chat_template_kwargs",
}

DEFAULT_PARAMETERS = {
    "temperature": 1,
    "top_p": 0.95,
    "max_tokens": 16384,
    "reasoning_effort": "none",
    "seed": 42,
    "stream": True,
    "parallel_tool_calls": True,
}


def call_nemotron_35_super_vl_120b_a12b(
    messages: list[dict[str, Any]],
    *,
    api_key: str | None = None,
    timeout: float = 300,
    **params: Any,
) -> dict[str, Any] | Iterator[Any]:
    """Call Nemotron 3.5 Super VL with custom NVIDIA chat parameters.

    Pass messages as the normal chat messages array. Any other documented
    NVIDIA body parameter may be overridden by keyword, for example:
        call_nemotron_35_super_vl_120b_a12b(
            messages=[{"role": "user", "content": "Describe this image."}],
            max_tokens=2048,
            reasoning_effort="low",
            stream=False,
        )

    With stream=True (the NVIDIA API default), the return value is an iterator
    yielding decoded SSE event objects. With stream=False, it is a JSON dict.
    """
    return invoke_model(
        model=MODEL,
        messages=messages,
        parameters=params,
        allowed_parameters=ALLOWED_PARAMETERS,
        defaults=DEFAULT_PARAMETERS,
        api_key=api_key,
        timeout=timeout,
        max_tokens_limit=131072,
    )
