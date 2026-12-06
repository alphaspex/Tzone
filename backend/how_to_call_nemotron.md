# Calling NVIDIA Nemotron

Set NVIDIA_API_KEY in the backend environment. Keep it server-side; do not commit it or expose it in browser code.

The backend exposes two direct NVIDIA model calls:

- nvidia/nemotron-3.5-super-vl-120b-a12b
- nvidia/nemotron-3-nano-omni-30b-a3b-reasoning

Python usage:

```python
from nvidia_nemotron import (
    call_nemotron_35_super_vl_120b_a12b,
    call_nemotron_3_nano_omni_30b_a3b_reasoning,
)

response = call_nemotron_35_super_vl_120b_a12b(
    messages=[{"role": "user", "content": "Explain this concept."}],
    max_tokens=2048,
    stream=False,
)

perception = call_nemotron_3_nano_omni_30b_a3b_reasoning(
    messages=[{"role": "user", "content": "Describe the attached media."}],
    stream=False,
)
```

Both model wrappers fix their NVIDIA model IDs and enforce native-reasoning settings. The shared transport validates request parameters, supports SSE streaming, applies a thread-safe 30-requests-per-minute sliding-window pacer, and retries transient rate-limit/server errors.

The backend also exposes POST /api/models/call. Supply a model ID, a messages array, and optional model-specific parameters. Set stream=true for an SSE response or false for a normal JSON response.

Full request parameter schemas are documented in the two model-specific Python modules and in backend/nvidia_nemotron/README.md.
