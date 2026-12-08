# Backend subsystem documentation

This is an implementation record of the backend on main revision 088e16652a3ee31dddbaf8b828a25a55762990de, immediately before the backend reduction.

The refactor retains the NVIDIA model package at backend/nvidia_nemotron/ unchanged. The surrounding HTTP server, MCP integration, persistence, security helpers, shell runtimes, GitHub and Colab runners, build files and backend tests are removed. These documents preserve a detailed description of those former subsystems.

## Documents

| File | Source area |
|---|---|
| api-server.md | server.py: HTTP routing, authentication, model API and MCP/OAuth routes |
| nvidia-nemotron.md | nvidia_nemotron/: model wrappers, shared transport, validation and streaming |
| mcp-client.md | mcp_client.py: protocol negotiation, configuration import, tool discovery and invocation |
| persistence.md | db.py and bucket_store.py: SQLite registry and Hugging Face Bucket snapshots |
| security.md | security.py and server authentication, CORS, token masking and SSRF controls |
| shell-execution.md | shell_runner.py, shell_launcher.py and shell_extension.py |
| github-runner.md | github_runner.py: restricted GitHub CLI and device login |
| colab-runner.md | colab_runner.py: restricted Colab CLI, Google OAuth and token handling |
| build-and-tests.md | Docker image, dependencies, GitHub Actions and test coverage |

## Architecture before removal

server.py was the HTTP entry point. It imported the NVIDIA package alongside the MCP client, SQLite database, Hugging Face bucket bridge and SSRF/header security helpers. shell_bootstrap.py patched the server with a WebSocket shell route and registered the Colab and GitHub command runners.

The browser UI was hosted separately from the API. It logged in through /api/login, restored sessions through /api/session, opened /shell as a WebSocket, and used /api/db for browser SQLite snapshots. Its message action also referenced /api/message; that path was not implemented in the inspected server.py.

## Preservation boundary

The following five files are retained byte-for-byte:

- backend/nvidia_nemotron/README.md
- backend/nvidia_nemotron/__init__.py
- backend/nvidia_nemotron/_client.py
- backend/nvidia_nemotron/nemotron_35_super_vl_120b_a12b.py
- backend/nvidia_nemotron/nemotron_3_nano_omni_30b_a3b_reasoning.py

The package remains callable directly from Python by importing its model-specific functions and providing NVIDIA_API_KEY. The old HTTP API is not part of the preserved package: /api/models, /api/models/call, /api/chat and /api/chat/stream were implemented by the removed server.py.

The UI source is not part of this backend cleanup. It still contains calls to the old service hostname and to shell, database and message routes. Those features cannot function until the UI is separately adapted or an API service is restored.

## Notes on source behavior

These documents distinguish inspected code behavior from historical README claims. In particular, the former README advertised POST /api/shell/execute, while the inspected HTTP handler exposed the shell through the /shell WebSocket route installed by shell_extension.py. No /api/shell/execute branch appeared in the inspected do_POST handler.