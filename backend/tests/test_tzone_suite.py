"""Minimal backend tests: NVIDIA model wrapper, MCP registry/import and SSRF defenses."""
from __future__ import annotations
import json, os, sys, tempfile, unittest
from email.message import Message
from unittest.mock import patch
from urllib.request import Request

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BACKEND_DIR not in sys.path: sys.path.insert(0, BACKEND_DIR)

from db import TzoneDatabase
from mcp_client import parse_mcp_servers_import
from nvidia_nemotron import NANO_OMNI_MODEL, SUPER_VL_MODEL, SlidingWindowRateLimiter, call_nemotron_35_super_vl_120b_a12b
from security import SSRFBlockedError, mask_headers, merge_masked_headers, validate_outbound_url

class FakeResponse:
    def __init__(self, payload: bytes):
        self.payload=payload; self.headers=Message(); self.headers["Content-Type"]="application/json"
    def read(self, amount=None): return self.payload if amount is None else self.payload[:amount]
    def readline(self): return self.read()
    def getcode(self): return 200
    def close(self): pass
    def __enter__(self): return self
    def __exit__(self,*args): self.close()

class SecurityTests(unittest.TestCase):
    def test_ssrf_blocks_private_targets(self):
        for url in ("http://127.0.0.1/a","http://169.254.169.254/latest/meta-data","http://10.0.0.1/"):
            with self.subTest(url=url), self.assertRaises(SSRFBlockedError): validate_outbound_url(url)
    def test_masked_secrets_are_preserved(self):
        raw={"Authorization":"Bearer private-token-123456","Content-Type":"application/json"}
        masked=mask_headers(raw)
        self.assertNotIn("private-token",masked["Authorization"])
        self.assertEqual(masked["Content-Type"],"application/json")
        self.assertEqual(merge_masked_headers(raw,{"Authorization":masked["Authorization"]})["Authorization"],raw["Authorization"])

class MCPRegistryTests(unittest.TestCase):
    def test_mcp_servers_and_github_oauth_state_only(self):
        with tempfile.TemporaryDirectory() as folder:
            db=TzoneDatabase(sqlite_path=os.path.join(folder,"mcp.sqlite3")); db.init_schema()
            saved=db.upsert_mcp_server(name="example",url="https://example.com/mcp",headers={"Authorization":"Bearer secret123456"})
            self.assertIn("••••••••",saved["headers"]["Authorization"])
            self.assertEqual(db.get_mcp_server(saved["id"],include_raw_secrets=True)["headers"]["Authorization"],"Bearer secret123456")
            db.update_mcp_discovery(saved["id"],detected_transport="streamable_http",protocol_version="2025-03-26",tools=[{"name":"ping"}],status="ok")
            db.create_github_oauth_state("state",saved["id"],"verifier","2999-01-01T00:00:00Z")
            self.assertIsNotNone(db.consume_github_oauth_state("state"))
            self.assertIsNone(db.consume_github_oauth_state("state"))
            self.assertTrue(db.delete_mcp_server(saved["id"]))
    def test_mcp_config_import(self):
        entries, skipped=parse_mcp_servers_import({"mcpServers":{"example":{"url":"https://example.com/mcp"}}})
        self.assertEqual(entries[0]["name"],"example"); self.assertEqual(skipped,[])

class ModelTests(unittest.TestCase):
    def test_nemotron_call_uses_expected_model_and_disables_native_reasoning(self):
        captured=[]
        def fake_urlopen(request: Request, timeout=300):
            captured.append(json.loads(request.data.decode("utf-8")))
            body={"choices":[{"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],"usage":{"completion_tokens":1}}
            return FakeResponse(json.dumps(body).encode())
        with patch("nvidia_nemotron._client.urlopen",side_effect=fake_urlopen):
            result=call_nemotron_35_super_vl_120b_a12b(
                messages=[{"role":"user","content":"test"}],api_key="nvapi-test",
                pacer=SlidingWindowRateLimiter(max_requests=30),reasoning_effort="high",
                chat_template_kwargs={"enable_thinking":True},stream=False)
        self.assertEqual(captured[0]["model"],SUPER_VL_MODEL)
        self.assertEqual(captured[0]["reasoning_effort"],"none")
        self.assertFalse(captured[0]["chat_template_kwargs"]["enable_thinking"])
        self.assertEqual(result["choices"][0]["message"]["content"],"ok")
        self.assertEqual(NANO_OMNI_MODEL,"nvidia/nemotron-3-nano-omni-30b-a3b-reasoning")

if __name__=="__main__": unittest.main()
