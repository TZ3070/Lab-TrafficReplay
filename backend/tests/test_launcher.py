"""Check the deployment launcher's environment and argument handling in isolation."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from support import BACKEND


class LauncherTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.config = self.root / "test config.env"
        self.env = {
            "PATH": os.pathsep.join([str(self.root), os.defpath]),
            "PYTHONPATH": "existing-path",
            "BENCHMARK_ENV_FILE": str(self.config),
        }

    def launch(self, *args):
        return subprocess.run(
            ["bash", str(BACKEND / "app" / "run.sh"), *args],
            env=self.env, cwd=self.root, text=True, capture_output=True, timeout=5,
        )

    def test_missing_environment_file_exits_before_startup(self):
        result = self.launch()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(str(self.config), result.stderr)

    def test_launch_exports_config_and_preserves_arguments_with_spaces(self):
        self.config.write_text('BENCHMARK_PORT=1234\n', encoding="utf-8")
        interpreter = self.root / "python3"
        interpreter.write_text(
            '#!/bin/sh\nprintf "%s\\n" "$PWD" "$PYTHONPATH" "$BENCHMARK_PORT" "$@"\n',
            encoding="utf-8",
        )
        interpreter.chmod(0o700)
        result = self.launch("--label", "two words")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [
            str(BACKEND), str(BACKEND / "app") + os.pathsep + "existing-path",
            "1234", "-m", "benchmark.app", "--label", "two words",
        ])
