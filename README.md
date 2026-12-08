# Tzone

Tzone currently retains the NVIDIA Nemotron Python client library and the static UI.

## NVIDIA Nemotron package

The model client package is preserved at backend/nvidia_nemotron/:

- Nemotron 3.5 Super VL 120B A12B
- Nemotron 3 Nano Omni 30B A3B Reasoning

The package calls NVIDIA NIM's OpenAI-compatible chat-completions endpoint and reads NVIDIA_API_KEY from the server-side process environment. It provides model-specific parameter validation, a shared thread-safe rate limiter, retries for transient upstream errors, SSE parsing and normalized tool-call responses.

The package can be imported directly from Python with the backend directory on PYTHONPATH:

    from nvidia_nemotron import (
        call_nemotron_35_super_vl_120b_a12b,
        call_nemotron_3_nano_omni_30b_a3b_reasoning,
    )

    result = call_nemotron_35_super_vl_120b_a12b(
        messages=[{"role": "user", "content": "Explain this."}],
        max_tokens=2048,
        stream=False,
    )

Set NVIDIA_API_KEY in the process environment. Never commit the key or expose it in browser code.

## Backend reduction

The non-NVIDIA backend services have been removed. This includes the old HTTP API server, MCP integrations, SQLite and Bucket storage, authentication helpers, shell execution, GitHub/Colab runners, Docker runtime files and backend test suite.

The old HTTP endpoints (/api/models, /api/models/call, /api/chat and /api/chat/stream) were provided by server.py, which is no longer present. The preserved model package is a Python library; by itself it does not run an HTTP server or provide those routes.

The detailed pre-removal implementation record is in docs/backend/. Start with docs/backend/README.md.

## UI and Render

The static UI remains in UI/ and is still declared in render.yaml. Its current source references the former tzone-web backend hostname for login, terminal, database and message calls. Those backend-dependent UI functions will not work until the frontend is separately adapted or an API service is restored.