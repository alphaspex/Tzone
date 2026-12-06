"""Reusable NVIDIA Nemotron model clients for Tzone's Python backend."""

from ._client import (
    GLOBAL_NIM_PACER,
    NVIDIAAPIError,
    SlidingWindowRateLimiter,
    consume_nemotron_stream,
    sanitize_tool_call_arguments,
    strip_residual_thinking,
)
from .nemotron_35_super_vl_120b_a12b import (
    MAX_TOKENS_LIMIT as SUPER_VL_MAX_TOKENS_LIMIT,
    MODEL as SUPER_VL_MODEL,
    call_nemotron_35_super_vl_120b_a12b,
)
from .nemotron_3_nano_omni_30b_a3b_reasoning import (
    MODEL as NANO_OMNI_MODEL,
    call_nemotron_3_nano_omni_30b_a3b_reasoning,
)

__all__ = [
    "GLOBAL_NIM_PACER",
    "NANO_OMNI_MODEL",
    "NVIDIAAPIError",
    "SUPER_VL_MAX_TOKENS_LIMIT",
    "SUPER_VL_MODEL",
    "SlidingWindowRateLimiter",
    "call_nemotron_35_super_vl_120b_a12b",
    "call_nemotron_3_nano_omni_30b_a3b_reasoning",
    "consume_nemotron_stream",
    "sanitize_tool_call_arguments",
    "strip_residual_thinking",
]
