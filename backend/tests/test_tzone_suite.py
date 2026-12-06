"""Comprehensive Automated Test Suite for Tzone Custom-Reasoning Multimodal MCP Agent."""
from __future__ import annotations

import base64
from email.message import Message
import io
import json
import os
from pathlib import Path
import queue
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from agent_engine import AgentEngine
from custom_tools import execute_custom_http_tool, render_body_template, render_url_template
from db import TzoneDatabase
from mcp_client import RemoteMCPClient, parse_mcp_servers_import
from media_store import MediaStore
from nvidia_nemotron import (
    NANO_OMNI_MODEL,
    SUPER_VL_MODEL,
    SlidingWindowRateLimiter,
    call_nemotron_35_super_vl_120b_a12b,
    call_nemotron_3_nano_omni_30b_a3b_reasoning,
    consume_nemotron_stream,
    sanitize_tool_call_arguments,
)
from security import SSRFBlockedError, mask_headers, merge_masked_headers, validate_outbound_url
from server import Handler, TzoneHTTPServer, create_app_services

# Minimal valid 1x1 PNG
TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)
# Minimal valid WAV header + 4 samples
TINY_WAV = b"RIFF$\x00\x00\x00WAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00@\x1f\x00\x00@\x1f\x00\x00\x01\x00\x08\x00data\x04\x00\x00\x00\x80\x80\x80\x80"
# Minimal MP3 frame stub
TINY_MP3 = b"ID3\x04\x00\x00\x00\x00\x00\x00\xff\xfb\x90d\x00\x00\x00\x00"
# Minimal MP4 ftyp box stub
TINY_MP4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom"


def _make_sse_response_bytes(chunks: list[dict]) -> bytes:
    lines = [f"data: {json.dumps(c)}\n\n" for c in chunks]
    lines.append("data: [DONE]\n\n")
    return "".join(lines).encode("utf-8")


class FakeHTTPResponse:
    def __init__(self, body_bytes: bytes, content_type: str = "application/json", status: int = 200) -> None:
        self._stream = io.BytesIO(body_bytes)
        self._status = status
        msg = Message()
        msg["Content-Type"] = content_type
        self.headers = msg

    def readline(self) -> bytes:
        return self._stream.readline()

    def read(self, amt: int | None = None) -> bytes:
        return self._stream.read() if amt is None else self._stream.read(amt)

    def getcode(self) -> int:
        return self._status

    def close(self) -> None:
        self._stream.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


# ------------------------------------------------------------------
# 1. Security, SSRF & Header Masking Tests
# ------------------------------------------------------------------
class SecurityTests(unittest.TestCase):
    def test_ssrf_blocks_loopback_private_metadata_and_schemes(self) -> None:
        blocked_urls = [
            "http://127.0.0.1:8080/admin",
            "http://localhost/secret",
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.5/internal",
            "http://192.168.1.1/router",
            "http://172.16.5.4/api",
            "http://100.64.0.1/mesh",
            "http://[::1]:8000/mcp",
            "http://[::ffff:169.254.169.254]/meta",
            "http://metadata.google.internal/computeMetadata/v1/",
            "file:///etc/passwd",
            "ftp://example.com/file",
            "https://user:pass@example.com/api",
        ]
        for bad in blocked_urls:
            with self.subTest(url=bad):
                with self.assertRaises(SSRFBlockedError):
                    validate_outbound_url(bad)

    def test_secret_header_masking_and_non_destructive_merge(self) -> None:
        raw = {
            "Authorization": "Bearer sk-live-9876543210abcdef",
            "X-Api-Key": "supersecretkey9999",
            "Content-Type": "application/json",
        }
        masked = mask_headers(raw)
        self.assertEqual(masked["Content-Type"], "application/json")
        self.assertIn("••••••••cdef", masked["Authorization"])
        self.assertNotIn("9876543210", masked["Authorization"])
        self.assertIn("••••••••9999", masked["X-Api-Key"])

        # Editing UI sends masked Authorization back unchanged while rotating X-Api-Key
        edited = {
            "Authorization": masked["Authorization"],
            "X-Api-Key": "rotated-new-key-1111",
        }
        merged = merge_masked_headers(raw, edited)
        self.assertEqual(merged["Authorization"], "Bearer sk-live-9876543210abcdef")
        self.assertEqual(merged["X-Api-Key"], "rotated-new-key-1111")


# ------------------------------------------------------------------
# 2. Cloudflare D1 REST, Gateway & SQLite Fallback Tests
# ------------------------------------------------------------------
class DatabaseTests(unittest.TestCase):
    def test_sqlite_fallback_full_crud(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "tzone_test.db")
            db = TzoneDatabase(cf_api_token="", cf_gateway_token="", sqlite_path=db_path)
            db.init_schema()
            self.assertEqual(db.active_mode, "sqlite_fallback")

            conv = db.create_conversation(title="Test Chat", reasoning_mode="thinking")
            db.add_message(
                conversation_id=conv["id"],
                role="user",
                content="Hello D1!",
                media_ids=["media_1"],
            )
            loaded = db.get_conversation(conv["id"])
            self.assertIsNotNone(loaded)
            self.assertEqual(len(loaded["messages"]), 1)
            self.assertEqual(loaded["messages"][0]["content"], "Hello D1!")

            srv = db.upsert_mcp_server(
                name="my-mcp",
                url="https://example.com/mcp",
                headers={"Authorization": "Bearer secret123456"},
            )
            self.assertIn("••••••••", srv["headers"]["Authorization"])
            raw_srv = db.get_mcp_server(srv["id"], include_raw_secrets=True)
            self.assertEqual(raw_srv["headers"]["Authorization"], "Bearer secret123456")

    def test_d1_rest_and_auto_fallback_on_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "fallback.db")
            captured_requests = []

            def fake_urlopen(req: Request, timeout: float = 15.0):
                captured_requests.append((req.full_url, req.headers.get("Authorization"), json.loads(req.data.decode())))
                envelope = {
                    "success": True,
                    "errors": [],
                    "messages": [],
                    "result": [{"results": [{"ok": 1}], "success": True, "meta": {}}],
                }
                return FakeHTTPResponse(json.dumps(envelope).encode("utf-8"))

            db = TzoneDatabase(
                cf_account_id="acct_123",
                cf_database_id="db_456",
                cf_api_token="cf_tok_secret",
                sqlite_path=db_path,
            )
            self.assertEqual(db.active_mode, "d1_rest")
            with patch("db.urlopen", side_effect=fake_urlopen):
                rows = db.query("SELECT 1 AS ok WHERE ? = ?", [True, "yes"])
                self.assertEqual(rows, [{"ok": 1}])
                self.assertIn("/accounts/acct_123/d1/database/db_456/query", captured_requests[0][0])
                self.assertEqual(captured_requests[0][2]["params"], [1, "yes"])

            # Simulate remote outage -> automatic graceful degradation to SQLite fallback
            def failing_urlopen(req: Request, timeout: float = 15.0):
                raise HTTPError(req.full_url, 503, "Service Unavailable", Message(), io.BytesIO(b"down"))

            db.init_schema() if False else db._ensure_sqlite()
            with patch("db.urlopen", side_effect=failing_urlopen):
                conv = db.create_conversation(title="Survived Outage")
                self.assertEqual(db.active_mode, "sqlite_fallback")
                self.assertEqual(conv["title"], "Survived Outage")


# ------------------------------------------------------------------
# 3. Models, Strict Zero Native Reasoning, 30 RPM Pacer & 429 Retry
# ------------------------------------------------------------------
class NemotronModelTests(unittest.TestCase):
    def test_strict_zero_native_reasoning_and_tool_choice_auto(self) -> None:
        sent_payloads = []

        def fake_urlopen(req: Request, timeout: float = 300.0):
            sent_payloads.append(json.loads(req.data.decode("utf-8")))
            resp_json = {
                "choices": [{"message": {"role": "assistant", "content": "Direct answer."}, "finish_reason": "stop"}],
                "usage": {"completion_tokens": 12},
            }
            return FakeHTTPResponse(json.dumps(resp_json).encode("utf-8"))

        pacer = SlidingWindowRateLimiter(max_requests=30, window_seconds=60.0)
        with patch("nvidia_nemotron._client.urlopen", side_effect=fake_urlopen):
            # Caller attempts to turn native reasoning ON & force tool_choice="required" -> wrapper MUST override!
            call_nemotron_35_super_vl_120b_a12b(
                messages=[{"role": "user", "content": "Hi"}],
                api_key="nvapi-test",
                pacer=pacer,
                reasoning_effort="high",
                chat_template_kwargs={"enable_thinking": True},
                max_tokens=131072,
                tools=[{"type": "function", "function": {"name": "ping", "parameters": {"type": "object", "properties": {}}}}],
                tool_choice="required",
                stream=False,
            )
            p1 = sent_payloads[-1]
            self.assertEqual(p1["model"], SUPER_VL_MODEL)
            self.assertEqual(p1["reasoning_effort"], "none")
            self.assertEqual(p1["chat_template_kwargs"], {"enable_thinking": False})
            self.assertEqual(p1["tool_choice"], "auto")
            self.assertEqual(p1["max_tokens"], 131072)

            # Nano Omni 30B: caller attempts positive reasoning_budget & enable_thinking=True -> wrapper MUST override!
            call_nemotron_3_nano_omni_30b_a3b_reasoning(
                messages=[{"role": "user", "content": "Inspect"}],
                api_key="nvapi-test",
                pacer=pacer,
                reasoning_budget=16384,
                chat_template_kwargs={"enable_thinking": True},
                stream=False,
            )
            p2 = sent_payloads[-1]
            self.assertEqual(p2["model"], NANO_OMNI_MODEL)
            self.assertEqual(p2["reasoning_budget"], -1)
            self.assertEqual(p2["chat_template_kwargs"], {"enable_thinking": False})

    def test_zero_property_tool_strips_invented_arguments(self) -> None:
        tools = [
            {
                "type": "function",
                "function": {
                    "name": "list_deployments",
                    "parameters": {"type": "object", "properties": {}},
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "get_item",
                    "parameters": {
                        "type": "object",
                        "properties": {"id": {"type": "string"}},
                        "additionalProperties": False,
                    },
                },
            },
        ]
        self.assertEqual(
            sanitize_tool_call_arguments("list_deployments", '{"hallucinated": 123, "extra": "x"}', tools),
            {},
        )
        self.assertEqual(
            sanitize_tool_call_arguments("get_item", '{"id": "42", "invented": "drop_me"}', tools),
            {"id": "42"},
        )

    def test_sliding_window_30_rpm_pacer_and_429_retry(self) -> None:
        now = [1000.0]
        slept = []

        def fake_clock() -> float:
            return now[0]

        def fake_sleep(sec: float) -> None:
            slept.append(sec)
            now[0] += sec

        limiter = SlidingWindowRateLimiter(
            max_requests=30,
            window_seconds=60.0,
            sleep_fn=fake_sleep,
            clock_fn=fake_clock,
        )
        for _ in range(30):
            self.assertEqual(limiter.acquire(), 0.0)
            now[0] += 0.5  # 15s elapsed for 30 calls

        # 31st request within 60s window MUST wait ~45s
        waited = limiter.acquire()
        self.assertGreater(waited, 44.0)
        self.assertEqual(len(slept), 1)

        # Verify HTTP 429 automatic retry
        attempts = [0]

        def flaky_urlopen(req: Request, timeout: float = 30.0):
            attempts[0] += 1
            if attempts[0] == 1:
                hdrs = Message()
                hdrs["Retry-After"] = "0.05"
                raise HTTPError(req.full_url, 429, "Too Many Requests", hdrs, io.BytesIO(b"rate limit"))
            return FakeHTTPResponse(
                json.dumps({"choices": [{"message": {"role": "assistant", "content": "Recovered!"}}]}).encode()
            )

        with patch("nvidia_nemotron._client.urlopen", side_effect=flaky_urlopen):
            res = call_nemotron_35_super_vl_120b_a12b(
                messages=[{"role": "user", "content": "Test retry"}],
                api_key="nvapi-test",
                pacer=SlidingWindowRateLimiter(max_requests=100),
                stream=False,
            )
            self.assertEqual(attempts[0], 2)
            self.assertEqual(res["choices"][0]["message"]["content"], "Recovered!")


# ------------------------------------------------------------------
# 4. HF Storage Bucket + hf-mount + On-Demand inspect_media Tests
# ------------------------------------------------------------------
class MediaStoreTests(unittest.TestCase):
    def test_hf_bucket_api_upload_and_on_demand_inspect_media_all_modalities(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = TzoneDatabase(sqlite_path=os.path.join(tmp, "media.db"))
            db.init_schema()
            fake_remote_bucket: dict[str, bytes] = {}
            created_buckets: list[str] = []

            def fake_create_bucket(bucket_id, **kwargs):
                created_buckets.append(bucket_id)

            def fake_batch_bucket_files(bucket_id, *, add=None, **kwargs):
                for local_src, remote_rel in add or []:
                    fake_remote_bucket[f"{bucket_id}::{remote_rel}"] = Path(local_src).read_bytes()

            def fake_download_bucket_files(bucket_id, files, **kwargs):
                for remote_rel, local_dst in files:
                    data = fake_remote_bucket[f"{bucket_id}::{remote_rel}"]
                    Path(local_dst).write_bytes(data)

            omni_calls: list[dict] = []

            def fake_omni(messages, **kwargs):
                omni_calls.append({"messages": messages, "kwargs": kwargs})
                return {
                    "choices": [{"message": {"role": "assistant", "content": "Perceived details OK"}}],
                    "usage": {"completion_tokens": 10},
                }

            store = MediaStore(
                db,
                hf_token="hf_test_token",
                hf_bucket_id="alphaspex/tzone-media",
                hf_mount_dir="",
            )

            import huggingface_hub

            with (
                patch.object(huggingface_hub, "create_bucket", side_effect=fake_create_bucket),
                patch.object(huggingface_hub, "batch_bucket_files", side_effect=fake_batch_bucket_files),
                patch.object(huggingface_hub, "download_bucket_files", side_effect=fake_download_bucket_files),
                patch("media_store.call_nemotron_3_nano_omni_30b_a3b_reasoning", side_effect=fake_omni),
            ):
                img = store.store_bytes(TINY_PNG, filename="diagram.png", mime_type="image/png")
                wav = store.store_bytes(TINY_WAV, filename="voice.wav", mime_type="audio/wav")
                mp3 = store.store_bytes(TINY_MP3, filename="clip.mp3", mime_type="audio/mp3")
                mp4 = store.store_bytes(TINY_MP4, filename="demo.mp4", mime_type="video/mp4")

                self.assertEqual(img["storage_backend"], "hf_bucket")
                self.assertTrue(img["storage_uri"].startswith("hf://buckets/alphaspex/tzone-media/media/"))

                r_img = store.inspect_media(media_id_or_url=img["id"], prompt="OCR this", modality="auto", api_key="k")
                r_wav = store.inspect_media(media_id_or_url=wav["id"], prompt="Transcribe", modality="audio", api_key="k")
                r_mp3 = store.inspect_media(media_id_or_url=mp3["id"], prompt="Summarize", modality="audio", api_key="k")
                r_mp4 = store.inspect_media(media_id_or_url=mp4["id"], prompt="Events", modality="video", api_key="k")

                self.assertTrue(r_img["ok"] and r_wav["ok"] and r_mp3["ok"] and r_mp4["ok"])
                self.assertEqual(omni_calls[0]["messages"][1]["content"][0]["type"], "image_url")
                self.assertTrue(omni_calls[1]["messages"][1]["content"][0]["audio_url"]["url"].startswith("data:audio/wav;base64,"))
                self.assertTrue(omni_calls[2]["messages"][1]["content"][0]["audio_url"]["url"].startswith("data:audio/mpeg;base64,"))
                self.assertTrue(omni_calls[3]["messages"][1]["content"][0]["video_url"]["url"].startswith("data:video/mp4;base64,"))
                for c in omni_calls:
                    self.assertEqual(c["kwargs"]["reasoning_budget"], -1)
                    self.assertEqual(c["kwargs"]["chat_template_kwargs"], {"enable_thinking": False})

    def test_hf_mount_dir_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mount_dir = os.path.join(tmp, "hf_mount")
            os.makedirs(mount_dir, exist_ok=True)
            db = TzoneDatabase(sqlite_path=os.path.join(tmp, "mount.db"))
            db.init_schema()
            store = MediaStore(db, hf_bucket_id="alphaspex/tzone-media", hf_mount_dir=mount_dir)
            asset = store.store_bytes(TINY_PNG, filename="mounted.png", mime_type="image/png")
            self.assertEqual(asset["storage_backend"], "hf_mount")
            expected_file = os.path.join(mount_dir, asset["bucket_rel_path"])
            self.assertTrue(os.path.isfile(expected_file))


# ------------------------------------------------------------------
# 5. Remote MCP Client (Streamable HTTP 2025-03-26+ & Legacy SSE 2024-11-05) + Custom Tools
# ------------------------------------------------------------------
class MockStreamableMCPHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        method = body.get("method")
        req_id = body.get("id")

        if method == "notifications/initialized":
            self.send_response(202)
            self.end_headers()
            return

        if method == "initialize":
            resp = {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2025-03-26",
                    "serverInfo": {"name": "mock-streamable", "version": "1.0"},
                    "capabilities": {"tools": {}},
                },
            }
            raw = json.dumps(resp).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Mcp-Session-Id", "sess-streamable-123")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return

        if method == "tools/list":
            # Return via SSE stream on POST to test Streamable HTTP SSE mode too!
            resp = {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "tools": [
                        {
                            "name": "render_chart",
                            "description": "Returns text and a PNG chart",
                            "inputSchema": {
                                "type": "object",
                                "properties": {"metric": {"type": "string"}},
                                "required": ["metric"],
                            },
                        }
                    ]
                },
            }
            sse_bytes = f"event: message\ndata: {json.dumps(resp)}\n\n".encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(sse_bytes)))
            self.end_headers()
            self.wfile.write(sse_bytes)
            return

        if method == "tools/call":
            args = body.get("params", {}).get("arguments", {})
            resp = {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [
                        {"type": "text", "text": f"Rendered metric={args.get('metric')}"},
                        {
                            "type": "image",
                            "mimeType": "image/png",
                            "data": base64.b64encode(TINY_PNG).decode("ascii"),
                        },
                    ]
                },
            }
            raw = json.dumps(resp).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return

    def do_DELETE(self):
        self.send_response(204)
        self.end_headers()

    def log_message(self, *args):
        pass


class _LegacySSEBroker:
    def __init__(self) -> None:
        self.q: queue.Queue[bytes | None] = queue.Queue()


class MockLegacySSEMCPHandler(BaseHTTPRequestHandler):
    broker: _LegacySSEBroker

    def do_GET(self):
        if self.path != "/sse":
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(b"event: endpoint\ndata: /messages?sessionId=legacy1\n\n")
        self.wfile.flush()
        while True:
            try:
                msg = self.broker.q.get(timeout=3.0)
            except queue.Empty:
                break
            if msg is None:
                break
            try:
                self.wfile.write(msg)
                self.wfile.flush()
            except OSError:
                break

    def do_POST(self):
        if self.path == "/sse":
            # Legacy 2024-11-05 server rejects POST on /sse -> triggers auto-detect fallback!
            self.send_response(405)
            self.end_headers()
            return
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        req_id = body.get("id")
        method = body.get("method")
        if method == "initialize":
            rpc_res = {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "serverInfo": {"name": "mock-legacy-sse", "version": "1.0"},
                    "capabilities": {"tools": {}},
                },
            }
            self.broker.q.put(f"event: message\ndata: {json.dumps(rpc_res)}\n\n".encode("utf-8"))
        elif method == "tools/list":
            rpc_res = {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "tools": [
                        {
                            "name": "legacy_echo",
                            "description": "Legacy SSE echo tool",
                            "inputSchema": {"type": "object", "properties": {"msg": {"type": "string"}}},
                        }
                    ]
                },
            }
            self.broker.q.put(f"event: message\ndata: {json.dumps(rpc_res)}\n\n".encode("utf-8"))
        elif method == "tools/call":
            val = body.get("params", {}).get("arguments", {}).get("msg", "")
            rpc_res = {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"content": [{"type": "text", "text": f"legacy:{val}"}]},
            }
            self.broker.q.put(f"event: message\ndata: {json.dumps(rpc_res)}\n\n".encode("utf-8"))

        self.send_response(202)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"OK")

    def log_message(self, *args):
        pass


class MCPAndCustomToolsTests(unittest.TestCase):
    def test_streamable_http_and_legacy_sse_auto_detection_and_media_offload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = TzoneDatabase(sqlite_path=os.path.join(tmp, "mcp.db"))
            db.init_schema()
            media_store = MediaStore(db, local_fallback_dir=os.path.join(tmp, "media"))
            client = RemoteMCPClient(media_store=media_store, timeout=8.0)

            srv1 = ThreadingHTTPServer(("127.0.0.1", 0), MockStreamableMCPHandler)
            t1 = threading.Thread(target=srv1.serve_forever, daemon=True)
            t1.start()

            broker = _LegacySSEBroker()

            class BoundLegacyHandler(MockLegacySSEMCPHandler):
                pass

            BoundLegacyHandler.broker = broker
            srv2 = ThreadingHTTPServer(("127.0.0.1", 0), BoundLegacyHandler)
            t2 = threading.Thread(target=srv2.serve_forever, daemon=True)
            t2.start()

            try:
                url1 = f"http://127.0.0.1:{srv1.server_port}/mcp"
                disc1 = client.discover_tools(url=url1, transport="auto", _allow_loopback_test=True)
                self.assertEqual(disc1["detected_transport"], "streamable_http")
                self.assertEqual(disc1["tools"][0]["name"], "render_chart")

                call1 = client.call_tool(
                    url=url1,
                    transport="auto",
                    tool_name="render_chart",
                    arguments={"metric": "tps"},
                    _allow_loopback_test=True,
                )
                self.assertTrue(call1["ok"])
                self.assertEqual(len(call1["media_assets"]), 1)
                self.assertIn("inspect_media", call1["output"])

                url2 = f"http://127.0.0.1:{srv2.server_port}/sse"
                disc2 = client.discover_tools(url=url2, transport="auto", _allow_loopback_test=True)
                self.assertEqual(disc2["detected_transport"], "sse")
                self.assertEqual(disc2["tools"][0]["name"], "legacy_echo")

                broker.q = queue.Queue()
                call2 = client.call_tool(
                    url=url2,
                    transport="sse",
                    tool_name="legacy_echo",
                    arguments={"msg": "hello-2024"},
                    _allow_loopback_test=True,
                )
                self.assertEqual(call2["output"], "legacy:hello-2024")
            finally:
                broker.q.put(None)
                srv1.shutdown()
                srv1.server_close()
                srv2.shutdown()
                srv2.server_close()

    def test_mcp_servers_json_import_and_custom_tool_templating_ssrf(self) -> None:
        valid, skipped = parse_mcp_servers_import(
            {
                "mcpServers": {
                    "remote-one": {"url": "https://mcp.example.com/v1", "headers": {"X-Key": "abc"}},
                    "local-stdio": {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-fs"]},
                }
            }
        )
        self.assertEqual(len(valid), 1)
        self.assertEqual(valid[0]["name"], "remote-one")
        self.assertEqual(len(skipped), 1)
        self.assertEqual(skipped[0]["name"], "local-stdio")

        # Template rendering & JSON escaping
        url = render_url_template("https://example.com/search?q={{term}}", {"term": "a b&c"})
        self.assertEqual(url, "https://example.com/search?q=a%20b%26c")
        body = render_body_template('{"prompt": "{{text}}", "count": {{n}}}', {"text": 'say "hi"\nnow', "n": 3})
        self.assertEqual(json.loads(body), {"prompt": 'say "hi"\nnow', "count": 3})

        # Parameter-injected SSRF attempt MUST be blocked post-interpolation!
        malicious_tool = {
            "name": "fetch_proxy",
            "method": "GET",
            "url_template": "http://{{host}}/secret",
            "headers": {},
        }
        with self.assertRaises(SSRFBlockedError):
            execute_custom_http_tool(malicious_tool, {"host": "169.254.169.254"})


# ------------------------------------------------------------------
# 6. Custom Reasoning Modes (`fast`, `thinking` with REVISE, `ultra`) + HTTP/SSE Server E2E
# ------------------------------------------------------------------
class ReasoningChainsAndServerE2ETests(unittest.TestCase):
    def test_fast_thinking_revise_and_ultra_modes_over_http_sse(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = TzoneDatabase(sqlite_path=os.path.join(tmp, "e2e.db"))
            db.init_schema()
            media_store = MediaStore(db, local_fallback_dir=os.path.join(tmp, "media"))
            mcp_client = RemoteMCPClient(media_store=media_store)
            services = create_app_services(
                db=db,
                media_store=media_store,
                mcp_client=mcp_client,
                _allow_loopback_test=True,
            )

            http_srv = TzoneHTTPServer(("127.0.0.1", 0), Handler, services=services)
            t = threading.Thread(target=http_srv.serve_forever, daemon=True)
            t.start()
            base_url = f"http://127.0.0.1:{http_srv.server_port}"

            try:
                # 1. Health & Auth
                with urlopen(f"{base_url}/api/health") as r:
                    h = json.loads(r.read().decode())
                    self.assertEqual(h["status"], "ok")

                auth_req = Request(
                    f"{base_url}/api/auth",
                    data=json.dumps({"password": "okok"}).encode(),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urlopen(auth_req) as r:
                    a = json.loads(r.read().decode())
                    self.assertTrue(a["authorized"])

                # 2. Upload image media via raw stream
                up_req = Request(
                    f"{base_url}/api/media/upload",
                    data=TINY_PNG,
                    headers={
                        "X-Tzone-Password": "okok",
                        "Content-Type": "image/png",
                        "X-Filename": "arch.png",
                    },
                    method="POST",
                )
                with urlopen(up_req) as r:
                    up_res = json.loads(r.read().decode())
                    media_id = up_res["media"]["id"]
                    preview_path = up_res["media"]["preview_path"]

                # Verify HMAC-signed preview streaming works without X-Tzone-Password header
                with urlopen(f"{base_url}{preview_path}") as r:
                    self.assertEqual(r.read(), TINY_PNG)

                # 3. Test ULTRA placeholder mode over SSE (no NVIDIA_API_KEY needed)
                ultra_req = Request(
                    f"{base_url}/api/chat/stream",
                    data=json.dumps({"prompt": "Test ultra", "mode": "ultra"}).encode(),
                    headers={"Content-Type": "application/json", "X-Tzone-Password": "okok"},
                    method="POST",
                )
                with urlopen(ultra_req) as r:
                    sse_raw = r.read().decode("utf-8")
                    self.assertIn("ultra_placeholder", sse_raw)
                    self.assertIn("event: done", sse_raw)

                # 4. Test FAST mode (2-call chain + inspect_media tool call)
                fast_call_idx = [0]

                def fake_120b_fast(messages, **kwargs):
                    fast_call_idx[0] += 1
                    if fast_call_idx[0] == 1:
                        # Call 1: Tactical plan + inspect_media tool call
                        return iter(
                            [
                                {"choices": [{"delta": {"content": "- Inspect attached image\n- Summarize"}}]},
                                {
                                    "choices": [
                                        {
                                            "delta": {
                                                "tool_calls": [
                                                    {
                                                        "index": 0,
                                                        "id": "call_img_1",
                                                        "function": {
                                                            "name": "inspect_media",
                                                            "arguments": json.dumps(
                                                                {
                                                                    "media_id_or_url": media_id,
                                                                    "prompt": "Read diagram",
                                                                    "modality": "image",
                                                                }
                                                            ),
                                                        },
                                                    }
                                                ]
                                            },
                                            "finish_reason": "tool_calls",
                                        }
                                    ]
                                },
                            ]
                        )
                    # Call 2: Streamed final answer
                    return iter(
                        [
                            {"choices": [{"delta": {"content": "The diagram shows "}}]},
                            {"choices": [{"delta": {"content": "a clean 1x1 pixel!"}}], "usage": {"completion_tokens": 12}},
                        ]
                    )

                def fake_30b_omni(messages, **kwargs):
                    return {"choices": [{"message": {"role": "assistant", "content": "1x1 white PNG diagram"}}]}

                with (
                    patch.dict(os.environ, {"NVIDIA_API_KEY": "nvapi-mock"}),
                    patch("agent_engine.call_nemotron_35_super_vl_120b_a12b", side_effect=fake_120b_fast),
                    patch("media_store.call_nemotron_3_nano_omni_30b_a3b_reasoning", side_effect=fake_30b_omni),
                ):
                    fast_req = Request(
                        f"{base_url}/api/chat/stream",
                        data=json.dumps(
                            {"prompt": "What is in this diagram?", "media_ids": [media_id], "mode": "fast"}
                        ).encode(),
                        headers={"Content-Type": "application/json", "X-Tzone-Password": "okok"},
                        method="POST",
                    )
                    with urlopen(fast_req) as r:
                        fast_sse = r.read().decode("utf-8")
                    self.assertEqual(fast_call_idx[0], 2)
                    self.assertIn("event: tool_start", fast_sse)
                    self.assertIn("inspect_media", fast_sse)
                    self.assertIn("The diagram shows a clean 1x1 pixel!", fast_sse)

                # 5. Test THINKING mode with Critic VERDICT: REVISE (max 1 revision pass -> 5 total 120B calls)
                think_call_idx = [0]

                def fake_120b_thinking(messages, **kwargs):
                    think_call_idx[0] += 1
                    idx = think_call_idx[0]
                    if idx == 1:
                        return iter([{"choices": [{"delta": {"content": "Plan: compute 6*7 and verify."}}]}])
                    if idx == 2:
                        return iter([{"choices": [{"delta": {"content": "Draft: 6*7 = 41."}}]}])
                    if idx == 3:
                        return iter(
                            [{"choices": [{"delta": {"content": "Arithmetic mistake: 6*7 is 42.\nVERDICT: REVISE"}}]}]
                        )
                    if idx == 4:
                        return iter([{"choices": [{"delta": {"content": "Revised: 6*7 = 42."}}]}])
                    return iter([{"choices": [{"delta": {"content": "Verified final answer: **42**."}}]}])

                with (
                    patch.dict(os.environ, {"NVIDIA_API_KEY": "nvapi-mock"}),
                    patch("agent_engine.call_nemotron_35_super_vl_120b_a12b", side_effect=fake_120b_thinking),
                ):
                    think_req = Request(
                        f"{base_url}/api/chat/stream",
                        data=json.dumps({"prompt": "What is 6*7?", "mode": "thinking"}).encode(),
                        headers={"Content-Type": "application/json", "X-Tzone-Password": "okok"},
                        method="POST",
                    )
                    with urlopen(think_req) as r:
                        think_sse = r.read().decode("utf-8")
                    self.assertEqual(think_call_idx[0], 5)
                    self.assertIn('"stage": "planner"', think_sse)
                    self.assertIn('"stage": "executor"', think_sse)
                    self.assertIn('"verdict": "REVISE"', think_sse)
                    self.assertIn('"stage": "reviser"', think_sse)
                    self.assertIn('"stage": "synthesizer"', think_sse)
                    self.assertIn("Verified final answer: **42**.", think_sse)
            finally:
                http_srv.shutdown()
                http_srv.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
