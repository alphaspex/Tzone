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

    # Super VL: custom sampling, reasoning and output budget.
    result = call_nemotron_35_super_vl_120b_a12b(
        messages=[{"role": "user", "content": "Explain this image."}],
        temperature=0.7,
        top_p=0.9,
        max_tokens=2048,
        reasoning_effort="low",
        stream=False,
    )

    # Nano Omni: custom reasoning budget and output budget.
    result = call_nemotron_3_nano_omni_30b_a3b_reasoning(
        messages=[{"role": "user", "content": "Summarize this audio."}],
        reasoning_budget=8192,
        max_tokens=4096,
        stream=False,
    )

## Method names

- call_nemotron_35_super_vl_120b_a12b(messages, **params)
- call_nemotron_3_nano_omni_30b_a3b_reasoning(messages, **params)

Each method fixes the exact model ID and request structure. Both default to reasoning disabled: Super VL uses reasoning_effort="none"; Nano Omni uses chat_template_kwargs={"enable_thinking": False}. Override either default per call with the relevant parameter. Pass custom supported API fields as keyword arguments; do not rebuild the HTTP payload. Unknown model parameters and documented numeric bounds are checked before sending.

api_key and timeout are wrapper controls, not NVIDIA JSON body fields. The API key defaults to NVIDIA_API_KEY; timeout defaults to 300 seconds.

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
