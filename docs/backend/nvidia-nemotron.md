# NVIDIA Nemotron model package

Preserved source: backend/nvidia_nemotron/
Status: retained unchanged. This document describes the implementation without modifying it.

## Public package surface

__init__.py re-exports the shared transport utilities and two model-specific wrappers:

- call_nemotron_35_super_vl_120b_a12b
- call_nemotron_3_nano_omni_30b_a3b_reasoning

It also exports the model identifiers, NVIDIAAPIError, SlidingWindowRateLimiter, GLOBAL_NIM_PACER, consume_nemotron_stream, strip_residual_thinking and related helpers.

Both wrappers call NVIDIA NIM's OpenAI-compatible endpoint:
https://integrate.api.nvidia.com/v1/chat/completions

The API key is read from NVIDIA_API_KEY unless supplied explicitly as api_key. It must remain server-side and must not be committed or embedded in browser code.

## Model adapters

### Nemotron 3.5 Super VL 120B A12B

Module: nemotron_35_super_vl_120b_a12b.py

- Model ID: nvidia/nemotron-3.5-super-vl-120b-a12b
- Maximum max_tokens: 131,072.
- Accepts multimodal messages, including text, image and video content parts, plus tool/function-call structures described in the module schema.
- Allowlisted parameters include sampling controls, token limit, stop sequences, tools/tool choice, parallel tool calls, response format, stream options and chat-template kwargs.
- Defaults include temperature 0.6, top-p 0.95, max tokens 16,384, seed 42 and streaming enabled.
- The wrapper forces reasoning_effort to none and chat_template_kwargs.enable_thinking to false.

### Nemotron 3 Nano Omni 30B A3B Reasoning

Module: nemotron_3_nano_omni_30b_a3b_reasoning.py

- Model ID: nvidia/nemotron-3-nano-omni-30b-a3b-reasoning
- Supports multimodal perception inputs described in the module schema, including text, image, video and audio typed content parts where supported by the endpoint.
- Its allowlist is limited to max tokens, reasoning budget, seed, stream, temperature, top-p and chat-template kwargs.
- Defaults include max tokens 8,192, stream disabled, temperature 0.2 and top-p 0.95.
- The wrapper forces reasoning_budget to -1 and chat_template_kwargs.enable_thinking to false.

The wrappers deliberately constrain native reasoning settings; callers cannot override those enforced values.

## Shared transport: _client.py

The common client uses Python's standard library.

1. Payload validation rejects unknown model parameters; validates message arrays, numeric sampling ranges, token counts, reasoning settings and stream type before making the HTTP request.
2. Authentication and request creation send the API key as a Bearer token in the Authorization header. Requests are JSON POSTs to the fixed NVIDIA URL.
3. Rate control uses a thread-safe SlidingWindowRateLimiter. It defaults to 30 requests per 60 seconds. NVIDIA_RPM_LIMIT can set the request ceiling. GLOBAL_NIM_PACER is shared by both adapters.
4. Retries cover transient HTTP statuses 429, 502, 503 and 504, honoring Retry-After when present; URL/network errors are retried with bounded backoff. The model wrappers default to four retries and a 300-second timeout.
5. SSE parsing decodes server-sent event records; non-streaming responses are parsed as JSON.
6. Response normalization collects text deltas, reassembles tool-call fragments by index, sanitizes tool arguments against supplied tool definitions, strips residual thinking text, and returns content, tool calls, finish reason, usage, elapsed time and estimated tokens per second.

NVIDIAAPIError retains the upstream HTTP status, response body and any parsed retry delay. The shared client raises validation/type errors before reaching NVIDIA and runtime errors when the API key or network connection is unavailable.

## Direct Python usage

The package can be imported from a Python process with backend on PYTHONPATH (or from the backend working directory):

    from nvidia_nemotron import (
        call_nemotron_35_super_vl_120b_a12b,
        call_nemotron_3_nano_omni_30b_a3b_reasoning,
    )

    result = call_nemotron_35_super_vl_120b_a12b(
        messages=[{"role": "user", "content": "Explain this."}],
        max_tokens=2048,
        stream=False,
    )

    perception = call_nemotron_3_nano_omni_30b_a3b_reasoning(
        messages=[{"role": "user", "content": "Describe this media."}],
        stream=False,
    )

Set NVIDIA_API_KEY in the process environment before running these examples.

## Preserved versus removed interface

The package remains available. The old HTTP wrapper around it was server.py, which offered /api/models, /api/models/call, /api/chat and /api/chat/stream. That server was part of the removed general backend, not part of nvidia_nemotron/. The model package does not start a web server or expose HTTP routes on its own.

## Official API references

- https://build.nvidia.com/nvidia/nemotron-3.5-super-vl-120b-a12b/apireference
- https://build.nvidia.com/nvidia/nemotron-3-nano-omni-30b-a3b-reasoning/apireference