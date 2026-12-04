# Tzone

A minimal, password-protected AI chat app powered by NVIDIA Nemotron.

## Project files

- `render.yaml` — Defines the two Render services: the static frontend (`UI/`) and Python backend (`backend/`).
- `Dockerfile` — Root-level Docker image for serving the simple root `index.html` status page.
- `index.html` — Root-level status page.
- `UI/index.html` — Frontend entry point; loads the UI configuration and application script.
- `UI/config.js` — Sets the backend API URL used by the browser.
- `UI/app.js` — Builds the chat interface, handles password login, keeps the conversation history, and sends chat requests to the backend.
- `backend/server.py` — HTTP API for health checks, password authentication, and chat requests; validates messages and calls the selected NVIDIA model.
- `backend/Dockerfile` — Builds and starts the Python backend container.
- `backend/index.html` — Simple backend status page.
- `backend/how_to_call_nemotron.md` — Usage guide for calling the available Nemotron model clients.
- `backend/nvidia_nemotron/__init__.py` — Exposes the model client functions.
- `backend/nvidia_nemotron/_client.py` — Shared NVIDIA API transport, request validation, and streaming response handling.
- `backend/nvidia_nemotron/nemotron_35_super_vl_120b_a12b.py` — Client wrapper for Nemotron 3.5 Super VL 120B A12B.
- `backend/nvidia_nemotron/nemotron_3_nano_omni_30b_a3b_reasoning.py` — Client wrapper for Nemotron 3 Nano Omni 30B A3B.
- `backend/nvidia_nemotron/README.md` — Documentation for the model client package.

The backend requires `NVIDIA_API_KEY` in its Render environment.