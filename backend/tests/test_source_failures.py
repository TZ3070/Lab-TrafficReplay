"""Data-source recovery with disposable archives and simulated database failures."""

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

from support import core


class DataSourceFailureTests(unittest.TestCase):
    def test_missing_archive_is_optional_but_explicit_missing_manifest_is_an_error(self):
        with tempfile.TemporaryDirectory() as root:
            missing = str(Path(root) / "missing")
            for source, manifest, required, message in [
                (missing, "", True, "does not exist"),
                (root, "", True, "No .jsonl files"),
                (root, missing, False, "manifest does not exist"),
            ]:
                with self.subTest(source=source, manifest=manifest, required=required), \
                        patch.multiple(core, SPENDLOGS_JSONL=source, SPENDLOGS_MANIFEST=manifest):
                    with self.assertRaisesRegex(RuntimeError, message):
                        core.jsonl_files(required=required)
            with patch.multiple(core, SPENDLOGS_JSONL=missing, SPENDLOGS_MANIFEST=""):
                self.assertEqual(core.jsonl_files(required=False), [])

    def test_unusable_postgres_row_closes_connection_before_falling_back(self):
        start = datetime(2024, 1, 1, tzinfo=timezone.utc)
        end = start + timedelta(seconds=1)
        connection = MagicMock()
        cursor = connection.cursor.return_value.__enter__.return_value
        cursor.__iter__.return_value = [('{"timestamp":1704067200}',), ("[]",)]
        fallback = {"request_id": "from-archive", "_timestamp": start, "model": "m"}

        def read_archive(*args, **kwargs):
            connection.close.assert_called_once()
            return iter([fallback])

        warnings = []
        with patch.object(core, "postgres_connect", return_value=connection), \
                patch.object(core, "iter_records", side_effect=read_archive), \
                self.assertLogs(core.logger, level="WARNING"):
            self.assertEqual(core.select_records("m", start, end, warnings), [fallback])
        self.assertIn("non-object row", warnings[0])

    def test_database_and_archive_failures_both_reach_time_range_diagnostic(self):
        with tempfile.TemporaryDirectory() as root:
            with patch.object(core, "postgres_connect", side_effect=OSError("database offline")), \
                    patch.multiple(core, SPENDLOGS_JSONL=root,
                                   SPENDLOGS_MANIFEST=str(Path(root) / "missing-manifest")), \
                    self.assertLogs(core.logger, level="WARNING"), self.assertRaises(RuntimeError) as error:
                core.select_time_range()
        self.assertIn("database offline", str(error.exception))
        self.assertIn("missing-manifest", str(error.exception))

    def test_model_discovery_falls_back_after_cursor_error(self):
        connection = MagicMock()
        connection.cursor.side_effect = OSError("database offline")
        with patch.object(core, "postgres_connect", return_value=connection), \
                patch.object(core, "iter_records", return_value=iter([{"model": "retired"}])), \
                self.assertLogs(core.logger, level="WARNING") as logged:
            self.assertEqual(core.query_models(), ["retired"])
        self.assertIn("database offline", logged.output[0])
        connection.close.assert_called_once()
