"""NVIDIA Nemotron 3 Nano Omni 30B A3B Reasoning request schema and callable.

Official API reference:
https://build.nvidia.com/nvidia/nemotron-3-nano-omni-30b-a3b-reasoning/apireference
"""
from __future__ import annotations

from typing import Any, Callable, Iterator

from ._client import SlidingWindowRateLimiter, invoke_model

MODEL = "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning"

# Complete documented POST body parameters for this model:
#
# messages (required; minimum 1 item)
#   list[object]. Each message has:
#   - role (required): system, user, assistant or tool.
#   - content (required): string | list[object]. For multimodal user input use
#     typed parts: text, image_url, video_url, audio_url, or input_audio when
#     supported by the endpoint schema. Image/audio/video URLs may be normal URLs
#     or base64 data URIs. Array content parts are not supported for system or
#     assistant messages.
#
# model (required string; fixed to MODEL below)
#   nvidia/nemotron-3-nano-omni-30b-a3b-reasoning.
#
# max_tokens (optional integer | null; default 16384)
#   Maximum generated tokens.
#
# reasoning_budget (enforced to -1 ALWAYS for Tzone)
#   Set -1 to disable reasoning budget enforcement alongside enable_thinking=False.
#
# chat_template_kwargs (enforced {"enable_thinking": False} ALWAYS)
#   Disables internal chain-of-thought reasoning so Nano Omni acts purely as
#   Tzone's fast on-demand multimodal perception model as a standalone multimodal model callable.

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
    "max_tokens": 8192,
    "reasoning_budget": -1,
    "stream": False,
    "temperature": 0.2,
    "top_p": 0.95,
    "chat_template_kwargs": {"enable_thinking": False},
}


def call_nemotron_3_nano_omni_30b_a3b_reasoning(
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
    """Call Nemotron 3 Nano Omni 30B A3B with strict zero native reasoning.

    Always enforces:
    - `chat_template_kwargs={"enable_thinking": False}`
    - `reasoning_budget=-1`
    """
    enforced = dict(params)
    enforced["reasoning_budget"] = -1
    existing_tpl = enforced.get("chat_template_kwargs")
    tpl = dict(existing_tpl) if isinstance(existing_tpl, dict) else {}
    tpl["enable_thinking"] = False
    enforced["chat_template_kwargs"] = tpl

    return invoke_model(
        model=MODEL,
        messages=messages,
        parameters=enforced,
        allowed_parameters=ALLOWED_PARAMETERS,
        defaults=DEFAULT_PARAMETERS,
        api_key=api_key,
        timeout=timeout,
        allow_nullable_stream=True,
        pacer=pacer,
        max_retries=max_retries,
        on_pace_wait=on_pace_wait,
        on_retry=on_retry,
    )
