"""Tests for Tzone's isolated embedded shell runner."""
from __future__ import annotations

import os
import tempfile
import unittest

from pathlib import Path
import sys
BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from shell_runner import ShellRunner


class ShellRunnerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.runner = ShellRunner(
            runner_uid=os.geteuid(),
            runner_gid=os.getegid(),
            workspace_root=os.path.join(self.temp.name, "jobs"),
        )

    def tearDown(self):
        self.temp.cleanup()

    def test_bash_execution(self):
        result = self.runner.execute(language="bash", code="printf 'bash-ok'")
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["stdout"], "bash-ok")

    def test_python_execution(self):
        result = self.runner.execute(language="python", code="print(sum(range(5)))")
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["stdout"].strip(), "10")

    def test_environment_does_not_include_provider_secrets(self):
        result = self.runner.execute(
            language="python",
            code="import os; print('NVIDIA_API_KEY' in os.environ)",
        )
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["stdout"].strip(), "False")

    def test_network_syscalls_are_denied(self):
        result = self.runner.execute(
            language="python",
            code="import socket\ntry:\n socket.socket()\n print('allowed')\nexcept PermissionError:\n print('blocked')",
        )
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["stdout"].strip(), "blocked")

    def test_invalid_language_and_code_size_are_rejected(self):
        with self.assertRaises(ValueError):
            self.runner.execute(language="node", code="console.log(1)")
        with self.assertRaises(ValueError):
            self.runner.execute(language="python", code="x" * 32_001)


if __name__ == "__main__":
    unittest.main()
