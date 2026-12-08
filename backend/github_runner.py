"""GitHub CLI integration for Tzone's authenticated terminal.

GitHub CLI runs as a dedicated unprivileged user with network access. Its
credentials are isolated from the ordinary network-denied shell and stored
under that user's private home directory.
"""
from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any


MAX_OUTPUT_BYTES = 65_536
MAX_COMMAND_TIMEOUT_SECONDS = 120
ALLOWED_COMMANDS = {
    "alias", "api", "auth", "browse", "codespace", "config", "extension",
    "gist", "gpg-key", "issue", "org", "pr", "project", "release",
    "repo", "run", "search", "secret", "ssh-key", "status", "workflow",
}


class GitHubRunner:
    """Run gh as a dedicated low-privilege account, never inside Bash's jail."""

    def __init__(
        self,
        *,
        uid: int = 10003,
        gid: int = 10003,
        home: str = "/var/lib/tzone-github",
    ) -> None:
        self.uid = int(os.environ.get("TZONE_GITHUB_UID", str(uid)))
        self.gid = int(os.environ.get("TZONE_GITHUB_GID", str(gid)))
        self.home = Path(os.environ.get("TZONE_GITHUB_HOME", home)).resolve()
        self.binary = shutil.which("gh")
        if not self.binary:
            raise RuntimeError("GitHub CLI is not installed in this container.")
        if os.geteuid() != 0 and (os.geteuid() != self.uid or os.getegid() != self.gid):
            raise RuntimeError("The backend must run as root to start the isolated GitHub CLI user.")
        self._lock = threading.Lock()
        self._login_process: subprocess.Popen | None = None
        self._login_output: Any = None
        self._prepare_home()

    def _prepare_home(self) -> None:
        self.home.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.home, 0o700)
        config = self.home / ".config"
        config.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(config, 0o700)
        if os.geteuid() == 0:
            os.chown(self.home, self.uid, self.gid)
            os.chown(config, self.uid, self.gid)

    def _drop_privileges(self) -> None:
        if os.geteuid() == 0:
            os.setgroups([])
            os.setgid(self.gid)
            os.setuid(self.uid)

    def _child_env(self) -> dict[str, str]:
        return {
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.home / ".config"),
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "TZ": "UTC",
            "GH_HOST": "github.com",
            "GH_BROWSER": "/bin/true",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_NOSYSTEM": "1",
        }

    def _popen(self, argv: list[str], *, stdout: Any, stdin: Any = subprocess.DEVNULL) -> subprocess.Popen:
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

    def _read_login_output(self) -> str:
        if self._login_output is None:
            return ""
        self._login_output.flush()
        self._login_output.seek(0)
        raw = self._login_output.read(MAX_OUTPUT_BYTES + 1)
        return raw[:MAX_OUTPUT_BYTES].decode("utf-8", errors="replace")

    def _login_state(self) -> tuple[bool, str]:
        process = self._login_process
        if process is None:
            return False, ""
        output = self._read_login_output()
        if process.poll() is None:
            return True, output
        self._login_process = None
        if self._login_output is not None:
            self._login_output.close()
            self._login_output = None
        if process.returncode == 0:
            return False, output + "\nGitHub browser sign-in completed. Run: gh auth status"
        return False, output + f"\nGitHub sign-in exited with code {process.returncode}."

    def start_login(self) -> str:
        with self._lock:
            pending, output = self._login_state()
            if pending:
                return output + "\nGitHub sign-in is already waiting for browser approval."
            output_file = tempfile.TemporaryFile()
            try:
                process = self._popen(
                    [
                        self.binary, "auth", "login", "--hostname", "github.com",
                        "--git-protocol", "https", "--skip-ssh-key", "--web",
                        "--insecure-storage",
                    ],
                    stdout=output_file,
                )
            except OSError as exc:
                output_file.close()
                return f"Could not start GitHub browser sign-in: {exc}"
            self._login_process = process
            self._login_output = output_file
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                output = self._read_login_output()
                if re.search(r"[A-Z0-9]{4}-[A-Z0-9]{4}", output) or "github.com/login/device" in output:
                    break
                if process.poll() is not None:
                    break
                time.sleep(0.1)
            if process.poll() is not None:
                _, output = self._login_state()
                return output
            return (
                output
                + "\nIf the code is not shown yet, wait a moment and run gh auth status."
                + "\nComplete the displayed one-time code in your browser; keep this terminal open."
            )

    def execute(self, command: str) -> str:
        try:
            argv = shlex.split(command)
        except ValueError as exc:
            return f"Invalid GitHub CLI command: {exc}"
        if not argv or argv[0] != "gh":
            return "GitHub CLI commands must start with gh."
        if any("\x00" in arg for arg in argv):
            return "GitHub CLI command contains an invalid null character."
        subcommand = next((arg for arg in argv[1:] if not arg.startswith("-")), "")
        if argv[1] in {"--help", "--version"}:
            subcommand = argv[1]
        if subcommand not in ALLOWED_COMMANDS and subcommand not in {"--help", "--version"}:
            return f"Unsupported GitHub CLI command: {subcommand or '(missing)'}."
        if argv[1:3] == ["auth", "token"] or "--show-token" in argv:
            return "For safety, displaying the stored GitHub access token is disabled."
        if argv[1:3] == ["auth", "login"]:
            return self.start_login()

        with self._lock:
            pending, login_output = self._login_state()
            if pending:
                return (
                    login_output
                    + "\nGitHub browser sign-in is still pending. Complete approval in your browser, "
                      "then retry this command."
                )
            with tempfile.TemporaryFile() as output_file:
                try:
                    process = self._popen(argv, stdout=output_file)
                    try:
                        process.wait(timeout=MAX_COMMAND_TIMEOUT_SECONDS)
                    except subprocess.TimeoutExpired:
                        try:
                            os.killpg(process.pid, 15)
                        except ProcessLookupError:
                            pass
                        try:
                            process.wait(timeout=3)
                        except subprocess.TimeoutExpired:
                            try:
                                os.killpg(process.pid, 9)
                            except ProcessLookupError:
                                pass
                        return "GitHub CLI command timed out after 2 minutes."
                    output_file.seek(0)
                    raw = output_file.read(MAX_OUTPUT_BYTES + 1)
                except OSError as exc:
                    return f"Could not run GitHub CLI: {exc}"
        result = raw[:MAX_OUTPUT_BYTES].decode("utf-8", errors="replace")
        if len(raw) > MAX_OUTPUT_BYTES:
            result += "\n[output truncated]"
        if process.returncode not in (0, None):
            result += f"\n[exit code {process.returncode}]"
        return result or f"GitHub CLI finished (exit code {process.returncode})."
