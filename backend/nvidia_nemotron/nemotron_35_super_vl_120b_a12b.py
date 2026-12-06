"""NVIDIA Nemotron 3.5 Super VL 120B A12B request schema and callable.

Official API reference:
https://build.nvidia.com/nvidia/nemotron-3.5-super-vl-120b-a12b/apireference
"""
from __future__ import annotations

from typing import Any, Callable, Iterator

from ._client import SlidingWindowRateLimiter, invoke_model

MODEL = "nvidia/nemotron-3.5-super-vl-120b-a12b"
MAX_TOKENS_LIMIT = 131072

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
# reasoning_effort (enforced to "none" ALWAYS for Tzone custom reasoning)
#   none | low | high. Tzone locks native reasoning strictly OFF ("none").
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
# tool_choice (enforced to "auto" when tools are provided unless "none")
#   Avoids vLLM forced-tool-choice invented arguments on zero-property tools.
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
# chat_template_kwargs (enforced enable_thinking=False ALWAYS)
#   NVIDIA chat-template options. Tzone strictly sets {"enable_thinking": False}.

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
    "temperature": 0.6,
    "top_p": 0.95,
    "max_tokens": 16384,
    "reasoning_effort": "none",
    "chat_template_kwargs": {"enable_thinking": False},
    "seed": 42,
    "stream": True,
    "parallel_tool_calls": True,
}


def call_nemotron_35_super_vl_120b_a12b(
    messages: list[dict[str, Any]],
    *,
    api_key: str | None = None,
    timeout: float = 300,
    pacer: SlidingWindowRateLimiter | None = None,
    max_retries: int = 4,
    on_pace_wait: Callable[[float], None] | None = None,
    on_retry: Callable[[int, int, float], None] | None = None,
    **params: Any,
) -> dict[str, Any] | Iterator[Any]:
    """Call Nemotron 3.5 Super VL 120B A12B with strict zero native reasoning.

    Always enforces:
    - `reasoning_effort="none"`
    - `chat_template_kwargs={"enable_thinking": False}`
    - `tool_choice="auto"` whenever `tools` are supplied (unless `"none"` is explicitly set)
    - `max_tokens` clamped/validated in `1..131072`
    """
    enforced = dict(params)
    # Strictly lock native reasoning OFF on every call
    enforced["reasoning_effort"] = "none"
    existing_tpl = enforced.get("chat_template_kwargs")
    tpl = dict(existing_tpl) if isinstance(existing_tpl, dict) else {}
    tpl["enable_thinking"] = False
    enforced["chat_template_kwargs"] = tpl

    tools = enforced.get("tools")
    if isinstance(tools, list) and len(tools) > 0:
        if enforced.get("tool_choice") != "none":
            enforced["tool_choice"] = "auto"
    else:
        enforced.pop("tools", None)
        enforced.pop("tool_choice", None)

    return invoke_model(
        model=MODEL,
        messages=messages,
        parameters=enforced,
        allowed_parameters=ALLOWED_PARAMETERS,
        defaults=DEFAULT_PARAMETERS,
        api_key=api_key,
        timeout=timeout,
        max_tokens_limit=MAX_TOKENS_LIMIT,
        pacer=pacer,
        max_retries=max_retries,
        on_pace_wait=on_pace_wait,
        on_retry=on_retry,
    )
