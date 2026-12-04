# How to Call Nemotron

## 1. Set your NVIDIA API key

Set `NVIDIA_API_KEY` in your environment (or in Render's backend environment variables).

## 2. Import the functions

Run your Python code with `backend/` on the Python path:

```python
from nvidia_nemotron import (
    call_nemotron_35_super_vl_120b_a12b,
    call_nemotron_3_nano_omni_30b_a3b_reasoning,
)
```

## 3. Call a model

Pass chat messages, then add any model parameters as keyword arguments.

**Nemotron 3.5 Super VL**

```python
response = call_nemotron_35_super_vl_120b_a12b(
    messages=[{"role": "user", "content": "Hello!"}],
    max_tokens=1024,
    stream=False,
)
```

**Nemotron 3 Nano Omni**

```python
response = call_nemotron_3_nano_omni_30b_a3b_reasoning(
    messages=[{"role": "user", "content": "Hello!"}],
    max_tokens=1024,
    stream=False,
)
```

## 4. Change parameters when needed

Pass only the settings you want to change. The function applies the defaults for everything else.

- Super VL: reasoning is off by default (`reasoning_effort="none"`). Set `reasoning_effort="low"` or `"high"` to enable it.
- Nano Omni: thinking is off by default. Set `chat_template_kwargs={"enable_thinking": True}` to enable it.

## 5. Streaming

By default, both functions stream responses (`stream=True`) and return an iterator of events. Use `stream=False` to get one regular response dictionary, as in the examples above.

For all supported parameters and their limits, see the comments in each model file:
- `nvidia_nemotron/nemotron_35_super_vl_120b_a12b.py`
- `nvidia_nemotron/nemotron_3_nano_omni_30b_a3b_reasoning.py`
