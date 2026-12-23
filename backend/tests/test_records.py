"""SpendLogs selection, normalization, and replay preparation contracts."""

import json
import random
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError, URLError

from support import core


UTC = timezone.utc


class RecordFormatTests(unittest.TestCase):
    def test_timestamp_forms_describe_the_same_instant(self):
        instant = datetime(2024, 1, 1, tzinfo=UTC)
        for field, value in [
            ("timestamp", instant.timestamp()),
            ("startTime", "2024-01-01T00:00:00"),
            ("timestamp", "2024-01-01T08:00:00+08:00"),
            ("startTime", "2024-01-01T00:00:00Z"),
        ]:
            with self.subTest(field=field, value=value):
                self.assertEqual(core.record_time({field: value}), instant)
        self.assertEqual(core.parse_time("2024-01-01T08:00:00+08:00"), instant)
        self.assertEqual(core.parse_unix_time(instant.timestamp(), "start"), instant)

    def test_fraction_precision_and_zone_fuzz(self):
        rng = random.Random(1471)
        for _ in range(200):
            digits = "".join(str(rng.randrange(10)) for _ in range(rng.randint(1, 15)))
            offset = rng.choice(["", "Z", "+08:00", "-05:30"])
            sample = "2024-06-30T12:00:00." + digits + offset
            zone_minutes = {"": 0, "Z": 0, "+08:00": 480, "-05:30": -330}[offset]
            expected = datetime(2024, 6, 30, 12, tzinfo=UTC) + timedelta(
                microseconds=int(digits[:6].ljust(6, "0")), minutes=-zone_minutes
            )
            with self.subTest(sample=sample):
                self.assertEqual(core.record_time({"timestamp": sample}), expected)

    def test_reject_invalid_timestamps(self):
        for value in [True, None, "10", float("nan"), float("inf"), -1e30]:
            with self.subTest(unix=value), self.assertRaisesRegex(ValueError, "start"):
                core.parse_unix_time(value, "start")
        for value in ["2024-01-01", "invalid"]:
            with self.subTest(iso=value), self.assertRaises(ValueError):
                core.parse_time(value)
        for record in [{}, {"startTime": []}, {"timestamp": "not a time"}]:
            with self.subTest(record=record), self.assertRaises(ValueError):
                core.record_time(record)

    def test_replayable_body_sources_preserve_generation_parameters(self):
        messages = [{"role": "user", "content": "example"}]
        clean = {"messages": messages, "top_p": 0.7}
        raw = {**clean, "Metadata": {}, "Headers": {}, "LiTeLlM_trace_id": "old",
               "drop_params": True, "api_key": "obsolete", "authorization": "obsolete"}
        for record in [
            {"request_body": raw}, {"body": json.dumps(raw)},
            {"metadata": {"proxy_server_request": raw}}, {"request": raw},
            {"proxy_server_request": raw},
        ]:
            with self.subTest(record=record):
                self.assertEqual(core.extract_body(record), clean)
                self.assertIn("Headers", raw)
        self.assertEqual(core.extract_body({"prompt": "example"}), {"messages": messages})
        self.assertEqual(core.extract_body({"messages": messages}), {"messages": messages})

    def test_preparation_routes_supported_rows_and_counts_skips(self):
        cases = [
            ({"call_type": "completion", "prompt": "one"}, "/v1/chat/completions"),
            ({"call_type": "anthropic_messages", "prompt": "two"}, "/v1/messages"),
            ({"call_type": "acompletion", "body": {"messages": ["x"], "system": "s"}},
             "/v1/messages"),
        ]
        invalid = [{"request": "bad json"}, {"call_type": "other", "prompt": "test"},
                   {"body": {"messages": []}}, {"body": [1]}]
        prepared, skipped = core.prepare_replay_records([row for row, _ in cases] + invalid)
        self.assertEqual([(row, path) for row, _, path in prepared], cases)
        self.assertEqual(skipped, len(invalid))
        with self.assertRaises(core.NoReplayableRequestsError) as error:
            core.prepare_replay_records(invalid)
        self.assertEqual(error.exception.skipped_count, len(invalid))


class SpendLogSourceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.archive = Path(temp.name) / "archive"
        self.archive.mkdir()
        config = patch.multiple(core, SPENDLOGS_JSONL=str(self.archive), SPENDLOGS_MANIFEST="")
        config.start()
        self.addCleanup(config.stop)

    def write_rows(self, name, rows):
        path = self.archive / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        return str(path.resolve())

    def test_manifest_resolves_relative_sources_and_deduplicates_archives(self):
        first = self.write_rows("a.jsonl", [])
        second = self.write_rows("week/b.JSONL", [])
        self.write_rows("notes.txt", [])
        manifest = self.archive.parent / "manifest"
        manifest.write_text("# archives\n\narchive/week\narchive/a.jsonl\n", encoding="utf-8")
        with patch.object(core, "SPENDLOGS_MANIFEST", str(manifest)):
            self.assertEqual(core.jsonl_files(), [first, second])
            manifest.write_text("# archives\nmissing.jsonl\n", encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "Manifest line 2"):
                core.jsonl_files()

    def test_ordered_merge_prioritizes_database_and_keeps_anonymous_rows(self):
        start = datetime.fromtimestamp(10, UTC)
        end = datetime.fromtimestamp(20, UTC)
        archive = [
            (11, "dup", "m"), (10, "a", "m"), (11, "a", "m"), (12, None, "m"),
            (12, None, "m"), (13, "other", "n"), (20, "end", "m"), (9, "early", "m"),
        ]
        self.write_rows("snapshot.jsonl", [
            {"timestamp": time, "request_id": key, "model": model} for time, key, model in archive
        ])
        database = {"_timestamp": start + timedelta(seconds=4), "request_id": "dup",
                    "_data_source": "postgres"}
        with patch.object(core, "read_postgres_records", return_value=[database]) as read_db:
            selected = core.select_records("m", start, end)
        read_db.assert_called_once_with("m", start, end)
        self.assertEqual([(r["request_id"], r["_data_source"]) for r in selected], [
            ("a", "jsonl"), (None, "jsonl"), (None, "jsonl"), ("dup", "postgres")
        ])

    def test_fallback_reports_data_source_and_keeps_records(self):
        self.write_rows("snapshot.jsonl", [{"timestamp": 5, "request_id": "archive", "model": "m"}])
        warnings = []
        with patch.object(core, "postgres_connect", side_effect=OSError("offline")):
            result = core.select_records("m", datetime.fromtimestamp(0, UTC),
                                         datetime.fromtimestamp(10, UTC), warnings)
        self.assertEqual([row["request_id"] for row in result], ["archive"])
        self.assertEqual(len(warnings), 1)
        self.assertIn("offline", warnings[0])

    def test_invalid_jsonl_names_the_file_and_line(self):
        path = self.archive / "bad.jsonl"
        for line in ["broken", "[]"]:
            path.write_text("\n" + line, encoding="utf-8")
            with self.subTest(line=line), self.assertRaisesRegex(RuntimeError, r"bad\.jsonl line 2"):
                list(core.iter_records())

    def test_time_range_fallback_skips_malformed_rows(self):
        (self.archive / "range.jsonl").write_text(
            'bad\n[]\n{}\n\n{"timestamp":19}\n{"timestamp":1}\n', encoding="utf-8"
        )
        with patch.object(core, "postgres_connect", side_effect=OSError("offline")):
            result = core.select_time_range()
        self.assertEqual((result["source"], result["min"], result["max"], result["count"]),
                         ("jsonl", 1, 19, 2))
        self.assertIn("offline", result["warnings"][0])

    def test_database_bounds_prefer_postgres_and_normalize_zones(self):
        connection = MagicMock()
        cursor = connection.cursor.return_value.__enter__.return_value
        first = datetime(2024, 4, 12)
        last = datetime(2024, 4, 13, tzinfo=timezone(timedelta(hours=8)))
        cursor.fetchone.return_value = (first, last, 17)
        with patch.object(core, "postgres_connect", return_value=connection):
            self.assertEqual(core.select_time_range(), {
                "source": "postgres", "min": first.replace(tzinfo=UTC).timestamp(),
                "max": last.timestamp(), "count": 17, "warnings": []
            })
        connection.close.assert_called_once()

    def test_database_reads_bind_model_and_half_open_utc_range(self):
        connection = MagicMock()
        cursor = connection.cursor.return_value.__enter__.return_value
        start = datetime(2024, 6, 1, tzinfo=UTC)
        end = start + timedelta(seconds=1)
        cursor.__iter__.return_value = [(json.dumps({"timestamp": start.timestamp()}),)]
        with patch.object(core, "postgres_connect", return_value=connection):
            rows = core.read_postgres_records("m", start, end)
        sql, params = cursor.execute.call_args.args
        self.assertEqual(params, ("m", start, end))
        self.assertIn('"startTime" >= %s', sql)
        self.assertIn('"startTime" < %s', sql)
        self.assertEqual([(r["_data_source"], r["_timestamp"]) for r in rows], [("postgres", start)])
        connection.close.assert_called_once()

    def test_model_discovery_unions_normalized_names(self):
        self.write_rows("models.jsonl", [
            {"timestamp": 1, "model": name} for name in ["", "archive", " shared ", None]
        ])
        connection = MagicMock()
        cursor = connection.cursor.return_value.__enter__.return_value
        cursor.__iter__.return_value = [("db",), ("shared",), (None,), (" ",)]
        with patch.object(core, "postgres_connect", return_value=connection):
            self.assertEqual(core.query_models(), ["archive", "db", "shared"])
        connection.close.assert_called_once()


class TargetModelTests(unittest.TestCase):
    def test_names_are_sorted_and_unique(self):
        response = BytesIO(json.dumps({"data": [
            {"id": "z"}, {"id": "a"}, {"id": "z"}, {"id": ""}, {}, None
        ]}).encode())
        with patch.object(core, "urlopen", return_value=response) as fetch:
            self.assertEqual(core.query_target_models(), ["a", "z"])
        req = fetch.call_args.args[0]
        self.assertTrue(req.full_url.endswith("/v1/models"))
        self.assertEqual(req.get_header("Authorization"), "Bearer " + core.LITELLM_API_KEY)

    def test_reports_upstream_failure(self):
        for error, message in [
            (HTTPError("unused", 503, "unavailable", {}, None), "HTTP 503"),
            (URLError("offline"), "Could not connect"),
        ]:
            with self.subTest(message=message), patch.object(core, "urlopen", side_effect=error):
                with self.assertRaisesRegex(RuntimeError, message):
                    core.query_target_models()
        with patch.object(core, "urlopen", return_value=BytesIO(b"bad json")):
            with self.assertRaisesRegex(RuntimeError, "invalid JSON"):
                core.query_target_models()
