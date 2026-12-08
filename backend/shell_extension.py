"""Attach the embedded shell endpoint to the existing Tzone HTTP API."""
from __future__ import annotations

from urllib.parse import urlparse

from shell_runner import ShellBusyError, ShellRunner


def install(server_module) -> None:
    original_create_services = server_module.create_app_services

    def create_app_services(*args, **kwargs):
        services = original_create_services(*args, **kwargs)
        services["shell_runner"] = ShellRunner()
        return services

    server_module.create_app_services = create_app_services

    original_do_post = server_module.Handler.do_POST

    def do_post(self):
        path = urlparse(self.path).path.rstrip("/") or "/"
        if path != "/api/shell/execute":
            return original_do_post(self)

        payload = self.read_payload()
        if payload is None:
            return
        if not self.require_auth(payload):
            return
        language = payload.get("language")
        code = payload.get("code")
        timeout = payload.get("timeout", 5)
        try:
            result = self.svc["shell_runner"].execute(
                language=language, code=code, timeout=timeout
            )
            self.send_json(200, result)
        except ShellBusyError as exc:
            self.send_json(429, {"error": str(exc)})
        except ValueError as exc:
            self.send_json(400, {"error": str(exc)})
        except (OSError, RuntimeError) as exc:
            self.send_json(503, {"error": f"Shell execution is unavailable: {exc}"})

    server_module.Handler.do_POST = do_post
