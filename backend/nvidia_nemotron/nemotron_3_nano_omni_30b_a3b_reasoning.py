"""NVIDIA Nemotron 3 Nano Omni 30B A3B Reasoning request schema and callable.

Official API reference:
https://build.nvidia.com/nvidia/nemotron-3-nano-omni-30b-a3b-reasoning/apireference
"""
from __future__ import annotations

from typing import Any, Iterator

from ._client import invoke_model

MODEL = "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning"

# Complete documented POST body parameters for this model:
#
# messages (required; minimum 1 item)
#   list[object]. Each message has:
#   - role (required; the current model API reference lists the field but does
#     not publish an enum here; use system, user, assistant or tool as needed).
#   - content (required): string | list[object]. For multimodal user input use
#     typed parts: text, image_url, video_url, audio_url, or input_audio when
#     supported by the endpoint schema. Image URLs may be normal URLs or data
#     URIs. The docs state array content parts are not supported for system or
#     assistant messages.
#
# model (required string; fixed to MODEL below)
#   nvidia/nemotron-3-nano-omni-30b-a3b-reasoning.
#
# max_tokens (optional integer | null; default 65536)
#   Maximum generated tokens. The current model API reference does not publish
#   an explicit numeric minimum or maximum for this field.
#
# reasoning_budget (optional integer; default 16384; range -1..32768)
#   Maximum number of internal reasoning tokens before the reasoning trace is
#   forced to end. Set -1 to disable budget enforcement.
#
# seed (optional integer | null; no default or numeric range published)
#   Changing the seed varies the response; keeping it fixed can make results
#   reproducible when all other request parameters are unchanged.
#
# stream (optional boolean | null; default true)
#   true returns server-sent event chunks; false returns one JSON response.
#
# temperature (optional number | null; default 0.6; range 0..2)
#   Higher values make output more random; lower values make it more focused.
#   NVIDIA recommends changing temperature OR top_p, not both.
#
# top_p (optional number | null; default 0.95)
#   Nucleus-sampling probability mass. The model-specific API reference does
#   not print explicit numeric bounds; probability mass is conventionally
#   greater than 0 and at most 1.
#
# HTTP headers:
#   Authorization: Bearer NVIDIA_API_KEY (required)
#   Content-Type: application/json (required)
#   Accept: application/json or text/event-stream (selected from stream)
#
# NVIDIA's model card documents reasoning control through
# chat_template_kwargs.enable_thinking (false disables reasoning). This
# template field is supported by the hosted NIM endpoint even though it is
# not shown among the 8 standard API-reference parameters.
#
# The standard API-reference fields are: model, messages, max_tokens,
# reasoning_budget, seed, stream, temperature and top_p.
# Unsupported fields are rejected instead of silently sent to this model.

ALLOWED_PARAMETERS = {
    "max_tokens",
    "reasoning_budget",
    "seed",
    "stream",
    "temperature",
    "top_p",
    "chat_template_kwargs",
}

DEFAULT_PARAMETERS = {
    "max_tokens": 65536,
    "reasoning_budget": 16384,
    "stream": True,
    "temperature": 0.6,
    "top_p": 0.95,
    "chat_template_kwargs": {"enable_thinking": False},
}


def call_nemotron_3_nano_omni_30b_a3b_reasoning(
    messages: list[dict[str, Any]],
    *,
    api_key: str | None = None,
    timeout: float = 300,
    **params: Any,
) -> dict[str, Any] | Iterator[Any]:
    """Call Nemotron 3 Nano Omni with custom NVIDIA chat parameters.

    Pass messages as the normal chat messages array. Any other documented
    model parameter may be overridden by keyword, for example:
        call_nemotron_3_nano_omni_30b_a3b_reasoning(
            messages=[{"role": "user", "content": "Summarize this clip."}],
            reasoning_budget=8192,
            max_tokens=4096,
            chat_template_kwargs={"enable_thinking": True},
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
        allow_nullable_stream=True,
    )
