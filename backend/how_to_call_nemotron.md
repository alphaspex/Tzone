# How to Call Nemotron

This guide covers both NVIDIA Nemotron models added to the Tzone backend.

## 1. Setup

Set `NVIDIA_API_KEY` in the backend environment (Render: **tzone-web → Environment**).

Run your Python code with `backend/` on the Python path, then import:

```python
from nvidia_nemotron import (
    call_nemotron_35_super_vl_120b_a12b,
    call_nemotron_3_nano_omni_30b_a3b_reasoning,
)
```

Both functions send requests to NVIDIA's chat-completions endpoint. The model ID and request structure are built in; you only pass `messages` and the settings you want to change.

## 2. Nemotron 3.5 Super VL 120B A12B

Function: `call_nemotron_35_super_vl_120b_a12b(messages, **params)`

### Parameters

| Parameter | Type | Default | Allowed values / limits |
|---|---|---:|---|
| `messages` | list of message objects | Required | At least one message |
| `temperature` | number | `1` | `0` to `2` |
| `top_p` | number | `0.95` | Greater than `0`, up to `1` |
| `max_tokens` | integer | `16384` | `1` to `131072` |
| `reasoning_effort` | string | `"none"` | `"none"`, `"low"`, `"high"` |
| `seed` | integer or null | `42` | No numeric range published |
| `stream` | boolean | `true` | `true` or `false` |
| `stop` | string, list of strings, or null | Not set | Stop generation at the supplied string(s) |
| `tools` | list of objects | Not set | Tool/function definitions |
| `tool_choice` | string or object | Not set | Tool-selection mode or a specific function |
| `parallel_tool_calls` | boolean | `true` | Allow multiple tool calls in one response |
| `response_format` | object | Not set | `text`, `json_object`, or `json_schema` format |
| `stream_options` | object | Not set | Includes `include_usage` and `continuous_usage_stats` |
| `chat_template_kwargs` | object | Not set | NVIDIA chat-template options, such as `enable_thinking` |

### Message format

Each item in `messages` is an object:

- `role` (required): `developer`, `system`, `user`, `assistant`, `tool`, or `function`.
- `content` (optional): text, a list of content parts, or null. This model supports text, image, and video input. Image parts can use an image URL or data URI.
- `name` (optional): message or participant name.
- `tool_call_id` (optional): identifies a tool result.
- `tool_calls` (optional): assistant tool-call definitions.
- `reasoning_content` (optional): separate reasoning text.
- `function_call` (optional): legacy function-call field; prefer `tool_calls`.

### Example

```python
response = call_nemotron_35_super_vl_120b_a12b(
    messages=[{"role": "user", "content": "Describe this image."}],
    max_tokens=2048,
    temperature=0.7,
    reasoning_effort="none",
    stream=False,
)
```

To enable reasoning, use `reasoning_effort="low"` or `"high"`.

## 3. Nemotron 3 Nano Omni 30B A3B Reasoning

Function: `call_nemotron_3_nano_omni_30b_a3b_reasoning(messages, **params)`

### Parameters

| Parameter | Type | Default | Allowed values / limits |
|---|---|---:|---|
| `messages` | list of message objects | Required | At least one message |
| `max_tokens` | integer or null | `65536` | At least `1` when set; NVIDIA reference gives no maximum |
| `reasoning_budget` | integer | `16384` | `-1` to `32768`; `-1` disables budget enforcement |
| `seed` | integer or null | Not set | No numeric range published |
| `stream` | boolean or null | `true` | `true` for event stream, `false` for one response |
| `temperature` | number or null | `0.6` | `0` to `2` |
| `top_p` | number or null | `0.95` | Greater than `0`, up to `1` |
| `chat_template_kwargs` | object | `{"enable_thinking": false}` | Set `enable_thinking` to `true` to enable reasoning |

### Message format

Each item in `messages` is an object:

- `role` (required): use `system`, `user`, `assistant`, or `tool` as needed.
- `content` (required): text or a list of typed content parts. Supported input types can include `text`, `image_url`, `video_url`, `audio_url`, or `input_audio`, depending on the endpoint schema. Content-part arrays are not supported for system or assistant messages.

### Example

```python
response = call_nemotron_3_nano_omni_30b_a3b_reasoning(
    messages=[{"role": "user", "content": "Summarize this audio."}],
    max_tokens=4096,
    reasoning_budget=8192,
    stream=False,
)
```

Thinking is **off by default**. Enable it for a call with:

```python
chat_template_kwargs={"enable_thinking": True}
```

## 4. Can I pass only some parameters?

**Yes.** Pass only the settings you need. All omitted settings use that model's defaults. You do not need to build the NVIDIA request body yourself.

Each function has its own allow-list. Unsupported parameters raise `TypeError`; for example:

- Super VL accepts `reasoning_effort`, `tools`, and `response_format`.
- Nano Omni accepts `reasoning_budget` and `chat_template_kwargs`; it does not accept Super VL-only fields such as `reasoning_effort` or `tools`.

The function requires `messages`. It also accepts two wrapper settings which are **not** sent in the JSON request body:

| Wrapper setting | Default | Purpose |
|---|---:|---|
| `api_key` | `NVIDIA_API_KEY` environment variable | Optional API key override |
| `timeout` | `300` seconds | Request timeout; must be positive |

The `model` field is fixed inside each function and cannot be overridden.

## 5. Streaming or one response

Both models default to `stream=True`.

- `stream=True`: returns an iterator of decoded server-sent events. Use a loop to read the events.
- `stream=False`: returns one response dictionary.

```python
for event in call_nemotron_35_super_vl_120b_a12b(
    messages=[{"role": "user", "content": "Hello!"}],
    stream=True,
):
    print(event)
```

## Official API references

- [Nemotron 3.5 Super VL API reference](https://build.nvidia.com/nvidia/nemotron-3.5-super-vl-120b-a12b/apireference)
- [Nemotron 3 Nano Omni API reference](https://build.nvidia.com/nvidia/nemotron-3-nano-omni-30b-a3b-reasoning/apireference)
