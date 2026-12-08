"""Bounded, unprivileged command runner for Tzone's embedded shell API."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path


MAX_CODE_CHARS = 32_000
MAX_TIMEOUT_SECONDS = 10
MAX_OUTPUT_BYTES = 65_536


class ShellBusyError(RuntimeError):
    pass


class ShellRunner:
    """Runs one-shot Bash/Python snippets as a separate unprivileged Linux user."""

    def __init__(
        self,
        *,
        runner_uid: int | None = None,
        runner_gid: int | None = None,
        workspace_root: str = "/tmp/tzone-shell",
        max_concurrent: int = 2,
    ) -> None:
        self.runner_uid = int(os.environ.get("TZONE_SHELL_UID", "10001")) if runner_uid is None else int(runner_uid)
        self.runner_gid = int(os.environ.get("TZONE_SHELL_GID", "10001")) if runner_gid is None else int(runner_gid)
        self.workspace_root = workspace_root
        self._slots = threading.BoundedSemaphore(max_concurrent)
        self._launcher = str(Path(__file__).with_name("shell_launcher.py").resolve())
        os.makedirs(self.workspace_root, mode=0o711, exist_ok=True)
        os.chmod(self.workspace_root, 0o711)

    def execute(self, *, language: str, code: str, timeout: int = 5) -> dict:
        language = str(language or "").strip().lower()
        if language not in {"bash", "python"}:
            raise ValueError("language must be 'bash' or 'python'.")
        if not isinstance(code, str) or not code.strip():
            raise ValueError("code must be a non-empty string.")
        if len(code) > MAX_CODE_CHARS:
            raise ValueError(f"code must be at most {MAX_CODE_CHARS} characters.")
        try:
            timeout = int(timeout)
        except (TypeError, ValueError):
            raise ValueError("timeout must be an integer from 1 to 10 seconds.")
        if timeout < 1 or timeout > MAX_TIMEOUT_SECONDS:
            raise ValueError("timeout must be an integer from 1 to 10 seconds.")
        if not self._slots.acquire(blocking=False):
            raise ShellBusyError("The shell is busy. Try again shortly.")

        workspace = None
        started = time.monotonic()
        try:
            if os.geteuid() != 0 and (self.runner_uid != os.geteuid() or self.runner_gid != os.getegid()):
                raise RuntimeError("The backend must run as root to drop shell jobs to the configured runner user.")
            workspace = tempfile.mkdtemp(prefix="job-", dir=self.workspace_root)
            os.chmod(workspace, 0o700)
            if os.geteuid() == 0:
                os.chown(workspace, self.runner_uid, self.runner_gid)

            # Only this small allowlist reaches user code. Tzone credentials and
            # MCP/GitHub tokens are deliberately never copied into the child env.
            child_env = {
                "HOME": workspace,
                "TMPDIR": workspace,
                "PWD": workspace,
                "PATH": "/usr/local/bin:/usr/bin:/bin",
                "LANG": "C.UTF-8",
                "LC_ALL": "C.UTF-8",
                "TZ": "UTC",
                "PYTHONIOENCODING": "utf-8",
                "PYTHONNOUSERSITE": "1",
            }
            argv = [
                sys.executable, "-I", "-S", self._launcher,
                language, str(self.runner_uid), str(self.runner_gid),
                str(timeout), code, sys.executable,
            ]
            with tempfile.TemporaryFile() as stdout_file, tempfile.TemporaryFile() as stderr_file:
                process = subprocess.Popen(
                    argv,
                    cwd=workspace,
                    env=child_env,
                    stdin=subprocess.DEVNULL,
                    stdout=stdout_file,
                    stderr=stderr_file,
                    close_fds=True,
                    start_new_session=True,
                )
                timed_out = False
                try:
                    process.wait(timeout=timeout + 1)
                except subprocess.TimeoutExpired:
                    timed_out = True
                    try:
                        os.killpg(process.pid, 9)
                    except ProcessLookupError:
                        pass
                    process.wait(timeout=2)
                stdout_file.seek(0)
                stderr_file.seek(0)
                stdout = stdout_file.read(MAX_OUTPUT_BYTES + 1)
                stderr = stderr_file.read(MAX_OUTPUT_BYTES + 1)
                return {
                    "language": language,
                    "exit_code": process.returncode,
                    "timed_out": timed_out,
                    "stdout": stdout[:MAX_OUTPUT_BYTES].decode("utf-8", errors="replace"),
                    "stderr": stderr[:MAX_OUTPUT_BYTES].decode("utf-8", errors="replace"),
                    "stdout_truncated": len(stdout) > MAX_OUTPUT_BYTES,
                    "stderr_truncated": len(stderr) > MAX_OUTPUT_BYTES,
                    "duration_ms": round((time.monotonic() - started) * 1000),
                }
        finally:
            if workspace:
                shutil.rmtree(workspace, ignore_errors=True)
            self._slots.release()
