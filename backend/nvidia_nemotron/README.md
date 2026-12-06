# NVIDIA Nemotron clients

These model-specific methods call NVIDIA NIM's OpenAI-compatible chat-completions endpoint:

https://integrate.api.nvidia.com/v1/chat/completions

Set NVIDIA_API_KEY in the backend environment. Never expose it in browser code or commit it to Git.

Use the model-specific functions directly:

    from nvidia_nemotron import (
        call_nemotron_35_super_vl_120b_a12b,
        call_nemotron_3_nano_omni_30b_a3b_reasoning,
    )

    result = call_nemotron_35_super_vl_120b_a12b(
        messages=[{"role": "user", "content": "Explain this."}],
        max_tokens=2048,
        stream=False,
    )

    result = call_nemotron_3_nano_omni_30b_a3b_reasoning(
        messages=[{"role": "user", "content": "Describe this media."}],
        stream=False,
    )

Both wrappers fix the model ID and enforce native-reasoning settings. They use Python's standard library and share a thread-safe 30 RPM sliding-window rate limiter with automatic retry for transient rate limits and server errors.

By default, the models stream SSE event objects. Use stream=False for a single JSON response. The direct HTTP API exposes POST /api/models/call and accepts model, messages, and optional model-specific parameters.

The adjacent model modules document the supported request parameters and constraints.

Official API references:

- https://build.nvidia.com/nvidia/nemotron-3.5-super-vl-120b-a12b/apireference
- https://build.nvidia.com/nvidia/nemotron-3-nano-omni-30b-a3b-reasoning/apireference
