import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from nvidia_nemotron import call_nemotron_35_super_vl_120b_a12b

UI_ORIGIN = os.environ.get("UI_ORIGIN", "https://tzone-ui.onrender.com")
MODEL_NAME = "nvidia/nemotron-3.5-super-vl-120b-a12b"
# Deliberately configured as requested. This is a shared, hardcoded access password.
ACCESS_PASSWORD = "okok"


class Handler(BaseHTTPRequestHandler):
    def send_cors_headers(self):
        origin = self.headers.get("Origin")
        if origin == UI_ORIGIN:
            self.send_header("Access-Control-Allow-Origin", UI_ORIGIN)
            self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Tzone-Password")

    def send_json(self, status, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_cors_headers()
        self.end_headers()
        self.wfile.write(body)

    def read_payload(self):
        length = int(self.headers.get("Content-Length", "0"))
        if length < 1 or length > 1_000_000:
            self.send_json(400, {"error": "Request body is missing or too large."})
            return None
        try:
            payload = json.loads(self.rfile.read(length))
        except json.JSONDecodeError:
            self.send_json(400, {"error": "Request body must be valid JSON."})
            return None
        if not isinstance(payload, dict):
            self.send_json(400, {"error": "Request body must be a JSON object."})
            return None
        return payload

    def authorized(self, payload=None):
        supplied = self.headers.get("X-Tzone-Password", "")
        if payload is not None:
            supplied = payload.get("password", supplied)
        return isinstance(supplied, str) and supplied == ACCESS_PASSWORD

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_cors_headers()
        self.end_headers()

    def do_GET(self):
        if self.path == "/api/health":
            self.send_json(200, {"status": "ok", "service": "tzone-backend"})
            return
        self.send_json(404, {"error": "Not found"})

    def do_POST(self):
        if self.path not in ("/api/auth", "/api/chat"):
            self.send_json(404, {"error": "Not found"})
            return

        payload = self.read_payload()
        if payload is None:
            return

        if self.path == "/api/auth":
            if self.authorized(payload):
                self.send_json(200, {"authorized": True})
            else:
                self.send_json(401, {"error": "Incorrect password."})
            return

        if not self.authorized():
            self.send_json(401, {"error": "Access denied. Enter the correct password."})
            return

        try:
            messages = payload.get("messages")
            if not isinstance(messages, list) or not messages or len(messages) > 40:
                self.send_json(400, {"error": "Send between 1 and 40 chat messages."})
                return

            safe_messages = []
            for message in messages:
                if not isinstance(message, dict):
                    self.send_json(400, {"error": "Each message must be an object."})
                    return
                role = message.get("role")
                content = message.get("content")
                if role not in ("system", "user", "assistant") or not isinstance(content, str):
                    self.send_json(400, {"error": "Messages need a valid role and text content."})
                    return
                safe_messages.append({"role": role, "content": content[:20000]})

            if not os.environ.get("NVIDIA_API_KEY"):
                self.send_json(503, {"error": "The backend NVIDIA_API_KEY is not configured."})
                return

            result = call_nemotron_35_super_vl_120b_a12b(
                messages=safe_messages,
                max_tokens=4096,
                temperature=0.7,
                reasoning_effort="none",
                stream=False,
            )
            choices = result.get("choices", []) if isinstance(result, dict) else []
            message = choices[0].get("message", {}) if choices else {}
            reply = message.get("content", "") if isinstance(message, dict) else ""
            if isinstance(reply, list):
                reply = "".join(
                    part.get("text", "") for part in reply if isinstance(part, dict)
                )
            if not isinstance(reply, str) or not reply.strip():
                self.send_json(502, {"error": "The model returned an empty response."})
                return
            self.send_json(200, {"reply": reply, "model": MODEL_NAME})

        except Exception as exc:
            print(f"Chat request failed: {exc}", flush=True)
            self.send_json(502, {"error": "The AI request failed. Check backend logs and NVIDIA API configuration."})

    def log_message(self, format, *args):
        print("%s - %s" % (self.address_string(), format % args))


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "10000"))
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print(f"Tzone API listening on port {port}", flush=True)
    server.serve_forever()
