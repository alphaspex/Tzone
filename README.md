# Tzone — Multimodal Custom-Reasoning MCP Agent

Tzone is an ultra-lightweight, password-protected multimodal MCP agent designed for **Render Free Docker** (`tzone-web`, 512 MB RAM) and **Render Static Site** (`tzone-ui`, zero-build).

## Architecture Highlights

1. **Cloudflare D1 (`tzone-db`) + Automatic Local SQLite Fallback**
   - Provisioned D1 database: `tzone-db` (`0f8fa14c-5011-4c34-97ec-a8e0ecd5aa2d`) with tables `conversations`, `messages`, `mcp_servers`, `custom_tools`, and `media_assets` (see `cloudflare/schema.sql`).
   - `backend/db.py` connects via **Cloudflare D1 HTTPS REST API** (`CF_API_TOKEN` + `CF_ACCOUNT_ID` + `CF_D1_DATABASE_ID`) or the deployed **Authenticated D1 Worker Gateway** (`CF_D1_GATEWAY_URL` + `CF_D1_GATEWAY_TOKEN`, source in `cloudflare/d1-gateway/worker.js`), and automatically falls back to local `/tmp/tzone.db` SQLite when remote secrets are unset or unreachable.

2. **NVIDIA Nemotron Models with Strict Zero Native Reasoning**
   - **Main Agent (`nvidia/nemotron-3.5-super-vl-120b-a12b`)**: Always enforces `reasoning_effort="none"` and `chat_template_kwargs={"enable_thinking": False}`, `tool_choice="auto"` (stripping invented arguments on zero-property tools), up to `131072` `max_tokens`, 100+ TPS unbuffered SSE streaming, and a thread-safe **30 RPM sliding-window pacer** with automatic HTTP `429` (`Retry-After` + backoff) retry.
   - **On-Demand Perception (`nvidia/nemotron-3-nano-omni-30b-a3b-reasoning`)**: Always enforces `chat_template_kwargs={"enable_thinking": False}` and `reasoning_budget=-1`, exposed **exclusively** through the `inspect_media(media_id_or_url, prompt, modality)` tool for images (`png`/`jpeg`/`webp`/`gif`), audio (`wav`/`mp3`), and video (`mp4`).

3. **Three Custom Reasoning Modes (Streamed Live via SSE)**
   - `fast`: 2-call chain (`Call 1: Tactical Plan + Tool Calls` → execute tools → `Call 2: Streamed Final Answer`).
   - `thinking`: 4-stage chain (`Stage 1: Planner` → `Stage 2: Executor` tool/media loop → `Stage 3: Critic/Verifier` with max 1 `REVISE` pass → `Stage 4: Final Synthesizer`).
   - `ultra`: Reserved empty placeholder in UI and `backend/agent_engine.py` (`run_ultra_mode`) for custom future pipelines.

4. **Pure-Python Remote MCP Client & Custom HTTP/Webhook Tools**
   - Supports **Streamable HTTP (`2025-03-26+`)** and **Legacy HTTP+SSE (`2024-11-05`)** with automatic protocol detection, `mcpServers` JSON import, and live tool discovery/testing (no heavy `stdio` Node/uv runtimes).
   - Visual + JSON Schema **Custom HTTP/Webhook Tool Builder** supporting `{{param}}` templates in URLs, headers, and bodies, outbound **SSRF protection** (DNS + IP validation + redirect verification), and **secret header masking** (`••••••••`).

5. **Memory-Safe Media Persistence (Hugging Face Storage Buckets + `hf-mount`)**
   - Streams uploaded and MCP-returned media to `hf://buckets/<owner>/<bucket>/media/...` via `huggingface_hub` Storage Bucket API (`create_bucket`, `batch_bucket_files`, `download_bucket_files`) or `HF_BUCKET_MOUNT_DIR` (`hf-mount`), loading bytes **on demand only** inside `inspect_media` and releasing buffers immediately.

## Environment Variables (`tzone-web` on Render)

| Variable | Required | Description |
|---|---|---|
| `NVIDIA_API_KEY` | Yes (for `fast`/`thinking`) | NVIDIA NIM API key for Nemotron 120B & Nano Omni 30B |
| `ACCESS_PASSWORD` | Optional | Shared UI/API password (defaults to `okok`) |
| `CF_API_TOKEN` | Optional | Cloudflare API token with D1 Write permission (enables direct D1 REST API) |
| `CF_ACCOUNT_ID` | Pre-set in `render.yaml` | Cloudflare Account ID (`a966d6bd6012302f878f408d6cc287e5`) |
| `CF_D1_DATABASE_ID` | Pre-set in `render.yaml` | D1 `tzone-db` UUID (`0f8fa14c-5011-4c34-97ec-a8e0ecd5aa2d`) |
| `CF_D1_GATEWAY_URL` | Pre-set in `render.yaml` | Worker Gateway (`https://tzone-d1-gateway.tzone-alphaspex.workers.dev`) |
| `CF_D1_GATEWAY_TOKEN` | Optional | Shared Bearer token if using the D1 Worker Gateway instead of `CF_API_TOKEN` |
| `SQLITE_DB_PATH` | Optional | Automatic SQLite fallback path (defaults to `/tmp/tzone.db`) |
| `HF_TOKEN` | Optional | Hugging Face token for `hf://buckets/...` media storage |
| `HF_BUCKET_ID` | Optional | Hugging Face bucket `<owner>/<bucket>` (auto-created privately if missing) |
| `HF_BUCKET_MOUNT_DIR` | Optional | Local mount path when running `hf-mount` |
| `UI_ORIGIN` | Optional | Allowed CORS frontend origin (defaults to `https://tzone-ui.onrender.com`) |

## Running Tests Locally

```bash
python3 -m unittest discover -s backend/tests -p "test_*.py" -v
```