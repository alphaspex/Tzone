"""Attach the UI's cookie-authenticated WebSocket shell endpoint.

Commands are executed one at a time by the existing unprivileged, network-denied
ShellRunner. Each command gets an isolated temporary workspace; this is not a
persistent interactive process.
"""
from __future__ import annotations
import base64, hashlib, json, struct
from urllib.parse import urlparse
from shell_runner import ShellBusyError, ShellRunner

def _read_frame(handler):
    head = handler.rfile.read(2)
    if len(head) != 2: return None, None
    first, second = head
    opcode = first & 0x0F
    if not first & 0x80: raise ValueError("Fragmented WebSocket frames are not supported.")
    if not second & 0x80: raise ValueError("Client WebSocket frames must be masked.")
    length = second & 0x7F
    if length == 126:
        raw = handler.rfile.read(2)
        if len(raw) != 2: return None, None
        length = struct.unpack("!H", raw)[0]
    elif length == 127:
        raw = handler.rfile.read(8)
        if len(raw) != 8: return None, None
        length = struct.unpack("!Q", raw)[0]
    if length > 8192: raise ValueError("WebSocket message is too large.")
    mask, payload = handler.rfile.read(4), handler.rfile.read(length)
    if len(mask) != 4 or len(payload) != length: return None, None
    return opcode, bytes(v ^ mask[i % 4] for i, v in enumerate(payload))

def _send_frame(handler, payload: bytes, opcode: int = 1):
    length = len(payload)
    if length < 126: header = bytes((0x80 | opcode, length))
    elif length <= 65535: header = bytes((0x80 | opcode, 126)) + struct.pack("!H", length)
    else: header = bytes((0x80 | opcode, 127)) + struct.pack("!Q", length)
    handler.wfile.write(header + payload)
    handler.wfile.flush()

def install(server_module) -> None:
    original_create_services = server_module.create_app_services
    def create_app_services(*args, **kwargs):
        services = original_create_services(*args, **kwargs)
        services["shell_runner"] = ShellRunner(max_concurrent=2)
        return services
    server_module.create_app_services = create_app_services
    original_do_get = server_module.Handler.do_GET

    def do_get(self):
        path = urlparse(self.path).path.rstrip("/") or "/"
        if path != "/shell": return original_do_get(self)
        cookies = {}
        for item in self.headers.get("Cookie", "").split(";"):
            key, sep, value = item.strip().partition("=")
            if sep: cookies[key] = value
        if not server_module._valid_ui_session(cookies.get("tzone_session", "")):
            self.send_error(401, "Sign in before opening the shell.")
            return
        origin = self.headers.get("Origin")
        if origin and not server_module._is_allowed_origin(origin):
            self.send_error(403, "Origin is not allowed.")
            return
        ws_key = self.headers.get("Sec-WebSocket-Key", "")
        if self.headers.get("Upgrade", "").lower() != "websocket" or not ws_key:
            self.send_error(400, "A WebSocket upgrade is required.")
            return
        accept = base64.b64encode(hashlib.sha1((ws_key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
        self.send_response(101, "Switching Protocols")
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", accept)
        self.end_headers()
        self.close_connection = True
        _send_frame(self, json.dumps({"prompt": "$ "}).encode())
        while True:
            try:
                opcode, raw = _read_frame(self)
                if opcode is None or opcode == 8: break
                if opcode == 9:
                    _send_frame(self, raw or b"", opcode=10)
                    continue
                if opcode != 1: continue
                request = json.loads(raw.decode("utf-8"))
                command = request.get("command") if isinstance(request, dict) else None
                if not isinstance(command, str) or not command.strip(): continue
                result = self.svc["shell_runner"].execute(language="bash", code=command, timeout=10)
                output = result.get("stdout", "") + result.get("stderr", "")
                if result.get("timed_out"): output += "\\n[command timed out]"
                if result.get("exit_code") not in (0, None): output += "\\n[exit code " + str(result["exit_code"]) + "]"
                _send_frame(self, json.dumps({"output": output, "prompt": "$ "}).encode("utf-8"))
            except ShellBusyError as exc:
                _send_frame(self, json.dumps({"output": str(exc) + "\\n"}).encode())
            except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                _send_frame(self, json.dumps({"output": "Invalid command message: " + str(exc) + "\\n"}).encode())
            except (BrokenPipeError, ConnectionResetError, OSError):
                break
    server_module.Handler.do_GET = do_get
