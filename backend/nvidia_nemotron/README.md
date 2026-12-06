# NVIDIA Nemotron clients

These model-specific methods call NVIDIA NIM's OpenAI-compatible chat-completions endpoint:

https://integrate.api.nvidia.com/v1/chat/completions

## Setup

Set NVIDIA_API_KEY in the Tzone backend environment (Render: the tzone-web service's environment variables). Do not place this key in browser code or commit it to Git.

The client uses Python's standard library; no extra package installation is needed.

## Import and call

    from nvidia_nemotron import (
        call_nemotron_35_super_vl_120b_a12b,
        call_nemotron_3_nano_omni_30b_a3b_reasoning,
    )

    # Super VL: custom sampling and output budget (up to 131072 tokens; zero native reasoning enforced).
    result = call_nemotron_35_super_vl_120b_a12b(
        messages=[{"role": "user", "content": "Explain this architecture."}],
        temperature=0.6,
        max_tokens=16384,
        reasoning_effort="none",
        chat_template_kwargs={"enable_thinking": False},
        stream=False,
    )

    # Nano Omni: on-demand multimodal perception inside inspect_media (zero native reasoning enforced).
    result = call_nemotron_3_nano_omni_30b_a3b_reasoning(
        messages=[{"role": "user", "content": "Summarize this audio."}],
        reasoning_budget=-1,
        chat_template_kwargs={"enable_thinking": False},
        max_tokens=8192,
        stream=False,
    )

## Method names

- call_nemotron_35_super_vl_120b_a12b(messages, **params)
- call_nemotron_3_nano_omni_30b_a3b_reasoning(messages, **params)

Each method fixes the exact model ID and strictly locks native reasoning OFF (`reasoning_effort="none"` + `enable_thinking=False` on Super VL 120B; `reasoning_budget=-1` + `enable_thinking=False` on Nano Omni 30B). Shared calls pass through a 30 RPM sliding-window pacer (`GLOBAL_NIM_PACER`) with automatic HTTP 429 retry.

api_key, timeout, pacer, max_retries, on_pace_wait, and on_retry are wrapper controls, not NVIDIA JSON body fields. The API key defaults to NVIDIA_API_KEY; timeout defaults to 300 seconds.

## Streaming

NVIDIA documents stream=true as the default for both models. With the default, the method returns an iterator of decoded server-sent-event objects. Set stream=False for a single JSON dictionary response.

    for event in call_nemotron_35_super_vl_120b_a12b(
        messages=[{"role": "user", "content": "Hello"}],
        stream=True,
    ):
        print(event)

## Request schemas

The adjacent model modules document every body parameter, nested message fields, defaults, option values, and numeric bounds from NVIDIA's model-specific API references. The two models deliberately have different allow-lists: do not pass Super VL-only fields such as reasoning_effort or tools to Nano Omni.

Official references:

- https://build.nvidia.com/nvidia/nemotron-3.5-super-vl-120b-a12b/apireference
- https://build.nvidia.com/nvidia/nemotron-3-nano-omni-30b-a3b-reasoning/apireference
