"""Run the weekly SpendLogs export with a local Docker stand-in."""
import hashlib
import json
import os
import stat
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory


EXPORT_SCRIPT = Path(__file__).resolve().parents[1] / "spendlogs-export" / "export_spendlogs_weekly.sh"


class SpendLogsExportTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.output = self.root / "spendlogs"
        self.rows = self.root / "db-output"
        self.args = self.root / "docker-args"
        self.compose = self.root / "compose project"
        self.compose.mkdir()
        docker = self.root / "docker"
        docker.write_text(
            '#!/bin/sh\n'
            'printf "%s\\0" "$@" > "$TEST_ARGS"\n'
            'cat "$TEST_ROWS" || exit 1\n'
            'exit "$TEST_DOCKER_STATUS"\n'
        )
        docker.chmod(0o700)

    def export(self, rows, docker_status=0):
        self.rows.write_bytes(rows)
        env = {
            "PATH": os.pathsep.join((str(self.root), os.defpath)),
            "LITELLM_COMPOSE_DIR": str(self.compose),
            "SPENDLOGS_OUTPUT_DIR": str(self.output),
            "TEST_ARGS": str(self.args),
            "TEST_ROWS": str(self.rows),
            "TEST_DOCKER_STATUS": str(docker_status),
        }
        return subprocess.run(["bash", str(EXPORT_SCRIPT)], env=env, capture_output=True, timeout=10)

    def test_full_export_creates_private_snapshot_with_matching_manifest(self):
        rows = b'{"request_id":"first"}\n{"request_id":"second"}\n'
        result = self.export(rows)
        self.assertEqual(result.returncode, 0, result.stderr)
        args = self.args.read_bytes().decode().rstrip("\0").split("\0")
        self.assertEqual(args[:8], ["compose", "--project-directory", str(self.compose), "-f",
                                    str(self.compose / "compose.yaml"), "exec", "-T", "postgres"])
        self.assertIn("LiteLLM_SpendLogs", args[-1])
        manifests = list(self.output.glob("*.manifest.json"))
        self.assertEqual(len(manifests), 1)
        manifest = json.loads(manifests[0].read_bytes())
        week = manifest["iso_week_utc"]
        self.assertRegex(week, r"^\d{4}-W\d{2}$")
        snapshot = self.output / f"{week}.jsonl"
        self.assertCountEqual(list(self.output.iterdir()), [snapshot, self.output / f"{week}.manifest.json"])
        self.assertEqual(snapshot.read_bytes(), rows)
        self.assertEqual(manifest["row_count"], 2)
        self.assertEqual(manifest["sha256"], hashlib.sha256(rows).hexdigest())
        self.assertEqual(manifest["scope"], "full_table_snapshot")
        for path, mode in [(self.output, 0o700), (snapshot, 0o600), (manifests[0], 0o600)]:
            with self.subTest(path=path.name):
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), mode)

    def test_failed_reexport_preserves_previous_files_and_cleans_partial_output(self):
        successful = self.export(b'{"request_id":"original"}\n')
        self.assertEqual(successful.returncode, 0, successful.stderr)
        original_files = {path.name: path.read_bytes() for path in self.output.iterdir()}

        failed = self.export(b'{"request_id":"incomplete"}\n', docker_status=17)

        self.assertEqual(failed.returncode, 17)
        remaining_files = {path.name: path.read_bytes() for path in self.output.iterdir()}
        self.assertEqual(remaining_files, original_files)
