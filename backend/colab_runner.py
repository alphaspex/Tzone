"""Colab CLI integration for Tzone's authenticated terminal."""
from __future__ import annotations

import json
import os
import select
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any


MAX_OUTPUT_BYTES = 65_536
MAX_COLAB_TIMEOUT_SECONDS = 600
ALLOWED_COMMANDS = {
    "auth", "drivemount", "edit", "exec", "install", "log", "logout",
    "ls", "new", "repl", "rm", "run", "sessions", "ssh", "status",
    "stop", "usage", "version", "whoami",
}


class ColabRunner:
    """Runs Colab CLI as a dedicated unprivileged user, outside the shell seccomp jail."""

    def __init__(
        self,
        *,
        uid: int = 10002,
        gid: int = 10002,
        home: str = "/var/lib/tzone-colab",
    ) -> None:
        self.uid = int(os.environ.get("TZONE_COLAB_UID", str(uid)))
        self.gid = int(os.environ.get("TZONE_COLAB_GID", str(gid)))
        self.home = Path(os.environ.get("TZONE_COLAB_HOME", home)).resolve()
        self.binary = shutil.which("colab")
        if not self.binary:
            raise RuntimeError("google-colab-cli is not installed in this container.")
        if os.geteuid() != 0 and (os.geteuid() != self.uid or os.getegid() != self.gid):
            raise RuntimeError("The backend must run as root to start the isolated Colab CLI user.")
        self._prepare_home()
        self._restore_token_from_environment()

    @property
    def token_path(self) -> Path:
        return self.home / ".config" / "colab-cli" / "token.json"

    def _prepare_home(self) -> None:
        self.home.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.home, 0o700)
        temp_dir = Path("/tmp/tzone-colab")
        temp_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(temp_dir, 0o700)
        if os.geteuid() == 0:
            os.chown(self.home, self.uid, self.gid)
            os.chown(temp_dir, self.uid, self.gid)

    def _drop_privileges(self) -> None:
        if os.geteuid() == 0:
            os.setgroups([])
            os.setgid(self.gid)
            os.setuid(self.uid)

    def _child_env(self) -> dict[str, str]:
        return {
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.home / ".config"),
            "TMPDIR": "/tmp/tzone-colab",
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "TZ": "UTC",
            "PYTHONUNBUFFERED": "1",
            "PYTHONIOENCODING": "utf-8",
            "PYTHONNOUSERSITE": "1",
            # Render has no desktop secret-service daemon. Use a private,
            # per-service keyring file so OAuth survives separate CLI processes.
            "PYTHON_KEYRING_BACKEND": "keyrings.alt.file.PlaintextKeyring",
        }

    def _restore_token_from_environment(self) -> None:
        raw = os.environ.get("COLAB_TOKEN_JSON", "").strip()
        if not raw:
            return
        try:
            token: Any = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise RuntimeError("COLAB_TOKEN_JSON is not valid JSON.") from exc
        if not isinstance(token, dict) or not token.get("refresh_token"):
            raise RuntimeError("COLAB_TOKEN_JSON must contain a Google OAuth refresh_token.")
        self.token_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.token_path.parent, 0o700)
        if os.geteuid() == 0:
            os.chown(self.token_path.parent, self.uid, self.gid)
        fd = os.open(self.token_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, json.dumps(token, separators=(",", ":")).encode("utf-8"))
            os.fchmod(fd, 0o600)
            if os.geteuid() == 0:
                os.fchown(fd, self.uid, self.gid)
        finally:
            os.close(fd)

        seed_code = (
            "import keyring,sys; "
            "raw=open(sys.argv[1],encoding='utf-8').read(); "
            "keyring.set_password('google-colab-cli','oauth_token',raw)"
        )
        try:
            completed = subprocess.run(
                [sys.executable, "-s", "-c", seed_code, str(self.token_path)],
                cwd=self.home,
                env=self._child_env(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
                preexec_fn=self._drop_privileges if os.geteuid() == 0 else None,
                close_fds=True,
            )
            if completed.returncode == 0:
                self.token_path.unlink(missing_ok=True)
        except (OSError, subprocess.TimeoutExpired):
            pass

    def _popen(self, argv: list[str], *, stdin: Any, stdout: Any) -> subprocess.Popen:
        return subprocess.Popen(
            argv,
            cwd=self.home,
            env=self._child_env(),
            stdin=stdin,
            stdout=stdout,
            stderr=subprocess.STDOUT,
            bufsize=0,
            close_fds=True,
            start_new_session=True,
            preexec_fn=self._drop_privileges if os.geteuid() == 0 else None,
        )

    def start_login(self) -> tuple[subprocess.Popen | None, str]:
        """Start the CLI credential check, which triggers OAuth without allocating compute."""
        process = self._popen(
            [self.binary, "whoami"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )
        output = bytearray()
        deadline = time.monotonic() + 30
        prompt = b"Enter the authorization code:"
        try:
            while time.monotonic() < deadline:
                if prompt in output:
                    return process, output.decode("utf-8", errors="replace")
                if process.poll() is not None:
                    tail, _ = process.communicate(timeout=3)
                    output.extend(tail or b"")
                    return None, output.decode("utf-8", errors="replace")
                readable, _, _ = select.select([process.stdout], [], [], 0.2)
                if readable:
                    chunk = os.read(process.stdout.fileno(), 4096)
                    if not chunk:
                        break
                    output.extend(chunk)
                    if len(output) > MAX_OUTPUT_BYTES:
                        break
            self._terminate(process)
            return None, (
                output.decode("utf-8", errors="replace")
                + "\nCould not start the interactive Google sign-in flow. "
                  "Check the Colab CLI output and try again."
            )
        except Exception:
            self._terminate(process)
            raise

    def finish_login(self, process: subprocess.Popen, code: str) -> str:
        code = str(code or "").strip()
        if not code or len(code) > 4096 or "\n" in code or "\r" in code:
            return "Paste the Google authorization code as a single line."
        try:
            if process.stdin is None or process.poll() is not None:
                return "The sign-in prompt is no longer active. Run colab login again."
            try:
                tail, _ = process.communicate(input=(code + "\n").encode("utf-8"), timeout=180)
            except subprocess.TimeoutExpired:
                self._terminate(process)
                return "Google sign-in timed out. Run colab login again."
            output = (tail or b"").decode("utf-8", errors="replace")
            if process.returncode == 0:
                token_json = self.export_token()
                try:
                    parsed = json.loads(token_json)
                    if not isinstance(parsed, dict) or not parsed.get("refresh_token"):
                        raise ValueError("missing refresh_token")
                except (json.JSONDecodeError, ValueError):
                    return output + "\nCould not export the saved token. Run colab token export."
                output += (
                    "\n\nCopy this JSON into the Render environment variable "
                    "COLAB_TOKEN_JSON, then save and deploy:\n"
                    + token_json
                )
            return output
        except (BrokenPipeError, OSError, ValueError) as exc:
            self._terminate(process)
            return f"Google sign-in failed: {exc}"

    def _terminate(self, process: subprocess.Popen) -> None:
        if process.poll() is not None:
            return
        try:
            os.killpg(process.pid, signal.SIGTERM)
            process.wait(timeout=3)
        except (ProcessLookupError, subprocess.TimeoutExpired):
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass

    def export_token(self) -> str:
        script = r"""
import json
import keyring
from pathlib import Path

raw = None
try:
    raw = keyring.get_password("google-colab-cli", "oauth_token")
except Exception:
    pass
if not raw:
    path = Path.home() / ".config" / "colab-cli" / "token.json"
    if path.exists():
        raw = path.read_text(encoding="utf-8")
if not raw:
    raise SystemExit("No saved Colab OAuth token was found. Run colab login first.")
try:
    value = json.loads(raw)
except Exception as exc:
    raise SystemExit("The saved Colab token is not valid JSON.") from exc
if not isinstance(value, dict) or not value.get("refresh_token"):
    raise SystemExit("The saved token does not contain a refresh_token.")
print(json.dumps(value, indent=2))
"""
        completed = subprocess.run(
            [sys.executable, "-s", "-c", script],
            cwd=self.home,
            env=self._child_env(),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
            preexec_fn=self._drop_privileges if os.geteuid() == 0 else None,
            close_fds=True,
        )
        if completed.returncode != 0:
            return (completed.stderr or completed.stdout or "Token export failed.").strip()
        return completed.stdout.strip()

    def execute(self, command: str) -> str:
        try:
            argv = shlex.split(command)
        except ValueError as exc:
            return f"Invalid Colab command: {exc}"
        if not argv or argv[0] != "colab":
            return "Colab commands must start with colab."
        if len(argv) == 1:
            argv.append("--help")
        subcommand = next((arg for arg in argv[1:] if not arg.startswith("-")), "")
        if subcommand and subcommand not in ALLOWED_COMMANDS and subcommand not in {"--help", "--version"}:
            return (
                f"Unsupported Colab CLI command: {subcommand}\n"
                "Use colab --help to see available commands."
            )
        if any("\x00" in arg for arg in argv):
            return "Colab command contains an invalid null character."

        with tempfile.TemporaryFile() as output_file:
            try:
                process = self._popen(argv, stdin=subprocess.DEVNULL, stdout=output_file)
                try:
                    process.wait(timeout=MAX_COLAB_TIMEOUT_SECONDS)
                except subprocess.TimeoutExpired:
                    self._terminate(process)
                    return "Colab command timed out after 10 minutes."
                output_file.seek(0)
                output = output_file.read(MAX_OUTPUT_BYTES + 1)
            except OSError as exc:
                return f"Could not run Colab CLI: {exc}"
        text = output[:MAX_OUTPUT_BYTES].decode("utf-8", errors="replace")
        if len(output) > MAX_OUTPUT_BYTES:
            text += "\n[output truncated]"
        if process.returncode not in (0, None):
            text += f"\n[exit code {process.returncode}]"
        return text or f"Colab command finished (exit code {process.returncode})."
