# Loopiter — Multimodal AI Workspace

Loopiter is an ultra-lightweight, password-protected multimodal MCP agent designed for **Render Free Docker** (`tzone-web`, 512 MB RAM) and **Render Static Site** (`tzone-ui`, zero-build).

## Architecture Highlights

1. **Cloudflare D1 (`tzone-db`) + Automatic Local SQLite Fallback**
   - Provisioned D1 database: `tzone-db` (`60c0bc69-d31c-43c6-9b36-4b2616a21281`) with tables `conversations`, `messages`, `mcp_servers`, `custom_tools`, and `media_assets` (see `cloudflare/schema.sql`).
   - `backend/db.py` connects via **Cloudflare D1 HTTPS REST API** (`CF_API_TOKEN` + `CF_ACCOUNT_ID` + `CF_D1_DATABASE_ID`) or the deployed **Authenticated D1 Worker Gateway** (`CF_D1_GATEWAY_URL` + `CF_D1_GATEWAY_TOKEN`, source in `cloudflare/d1-gateway/worker.js`), with local `/tmp/tzone.db` SQLite fallback for development. Render sets `CF_D1_AUTO_FALLBACK=0`, so production will not silently split data into ephemeral SQLite if D1 is unavailable.

2. **NVIDIA Nemotron Models with Strict Zero Native Reasoning**
   - **Main Agent (`nvidia/nemotron-3.5-super-vl-120b-a12b`)**: Always enforces `reasoning_effort="none"` and `chat_template_kwargs={"enable_thinking": False}`, `tool_choice="auto"` (stripping invented arguments on zero-property tools), up to `131072` `max_tokens`, 100+ TPS unbuffered SSE streaming, and a thread-safe **30 RPM sliding-window pacer** with automatic HTTP `429` (`Retry-After` + backoff) retry.
   - **On-Demand Perception (`nvidia/nemotron-3-nano-omni-30b-a3b-reasoning`)**: Always enforces `chat_template_kwargs={"enable_thinking": False}` and `reasoning_budget=-1`, exposed **exclusively** through the `inspect_media(media_id_or_url, prompt, modality)` tool for images (`png`/`jpeg`/`webp`/`gif`), audio (`wav`/`mp3`), and video (`mp4`).

3. **Three Custom Reasoning Modes (Streamed Live via SSE)**
   - `fast`: 2-call chain (`Call 1: Tactical Plan + Tool Calls` → execute tools → `Call 2: Streamed Final Answer`).
   - `thinking`: 4-stage chain (`Stage 1: Planner` → `Stage 2: Executor` tool/media loop → `Stage 3: Critic/Verifier` with max 1 `REVISE` pass → `Stage 4: Final Synthesizer`).
   - `ultra`: Deep multi-stage pipeline using the full Thinking workflow with a larger synthesis budget and stricter low-temperature final synthesis. All three modes require `NVIDIA_API_KEY`.

4. **Pure-Python Remote MCP Client & Custom HTTP/Webhook Tools**
   - Supports **Streamable HTTP (`2025-03-26+`)** and **Legacy HTTP+SSE (`2024-11-05`)** with automatic protocol detection, `mcpServers` JSON import, and live tool discovery/testing (no heavy `stdio` Node/uv runtimes).
   - Visual + JSON Schema **Custom HTTP/Webhook Tool Builder** supporting `{{param}}` templates in URLs, headers, and bodies, outbound **SSRF protection** (DNS + IP validation + redirect verification), and **secret header masking** (`••••••••`).

5. **Memory-Safe Media Persistence (Hugging Face Storage Buckets + `hf-mount`)**
   - Streams uploaded and MCP-returned media to `hf://buckets/<owner>/<bucket>/media/...` via `huggingface_hub` Storage Bucket API (`create_bucket`, `batch_bucket_files`, `download_bucket_files`) or `HF_BUCKET_MOUNT_DIR` (`hf-mount`), loading bytes **on demand only** inside `inspect_media` and releasing buffers immediately.

## Environment Variables (`tzone-web` on Render)

| Variable | Required | Description |
|---|---|---|
| `NVIDIA_API_KEY` | Yes (for `fast`/`thinking`) | NVIDIA NIM API key for Nemotron 120B & Nano Omni 30B |
| `ACCESS_PASSWORD` | Required on Render | Strong UI/API password, stored as a Render secret; `okok` is local-development fallback only |
| `CF_API_TOKEN` | Optional | Cloudflare API token with D1 Write permission (enables direct D1 REST API) |
| `CF_ACCOUNT_ID` | Pre-set in `render.yaml` | Cloudflare Account ID (`ad2f9bcb89b0518e9160277fa7467f8d`) |
| `CF_D1_DATABASE_ID` | Pre-set in `render.yaml` | D1 `tzone-db` UUID (`60c0bc69-d31c-43c6-9b36-4b2616a21281`) |
| `CF_D1_GATEWAY_URL` | Pre-set in `render.yaml` | Worker Gateway (`https://tzone-d1-gateway.alphaspex.workers.dev`) |
| `CF_D1_GATEWAY_TOKEN` | Required for gateway mode | Shared Bearer token for the authenticated D1 Worker Gateway |
| `SQLITE_DB_PATH` | Optional | Local SQLite fallback path (defaults to `/tmp/tzone.db`) |
| `CF_D1_AUTO_FALLBACK` | Optional | Set to `0` in production to prevent silent split-brain fallback to ephemeral SQLite |
| `HF_BUCKET_AUTO_CREATE` | Optional | Set to `0` when using an already-provisioned bucket |
| `HF_TOKEN` | Required for bucket storage | Hugging Face token with write access to the configured private bucket |
| `HF_BUCKET_ID` | Required for bucket storage | Existing Hugging Face bucket `<owner>/<bucket>` |
| `HF_BUCKET_MOUNT_DIR` | Optional | Local mount path when running `hf-mount` |
| `UI_ORIGIN` | Optional | Allowed CORS frontend origin (defaults to `https://tzone-ui.onrender.com`) |
| `VERCEL_MCP_TOKEN` | Optional | Provider MCP bearer credential; Vercel MCP may still require OAuth/trusted-client authorization |
| `CLOUDFLARE_MCP_TOKEN` | Optional | Cloudflare API token used as a Bearer credential for its official MCP endpoint |
| `RENDER_MCP_TOKEN` | Optional | Render API key used as a Bearer credential for its official MCP endpoint |
| `HF_MCP_TOKEN` | Optional | Dedicated Hugging Face MCP credential; kept separate from `HF_TOKEN` used by bucket media storage |

The four provider MCP entries can be added from **MCP & Tools → Connect provider MCPs**. Each secret stays in Render and is expanded only in memory by the backend. A single dot (`.`) means “not configured yet”; it is never sent to the provider.

## Chat UX

- User messages can be edited and continued from that exact point. Loopiter keeps the edited user turn and removes later turns before generating again.
- The chat layout adapts to phones and tablets with an off-canvas conversation drawer and touch-sized composer controls.

## Running Tests Locally

```bash
python3 -m unittest discover -s backend/tests -p "test_*.py" -v
```