"""Routing, preview, and error contracts of the public Benchmark HTTP interface."""
import unittest
from datetime import datetime, timezone
from urllib.parse import urlencode
from unittest.mock import patch

from http_support import exchange
from support import api


class MetadataContractTests(unittest.TestCase):
    def test_time_range_is_available_before_authentication(self):
        bounds = {"min": 100.5, "max": 210, "count": 3, "source": "jsonl", "warnings": []}
        with patch.object(api, "select_time_range", return_value=bounds):
            self.assertEqual(exchange("GET", "/api/time-range"), (200, bounds))

    def test_preview_reports_usable_missing_and_source_warnings(self):
        def selected_rows(model, start, end, warnings):
            self.assertEqual(model, "模型 A")
            self.assertEqual(start, datetime(2026, 1, 1, tzinfo=timezone.utc))
            self.assertEqual(end, datetime(2026, 1, 2, tzinfo=timezone.utc))
            warnings.append("历史数据来自本地归档")
            return [{"prompt": "sample"}, {"request_body": {}}, {"request_id": "missing"}]

        query = urlencode({"model": "模型 A", "start": "2026-01-01T08:00:00+08:00",
                           "end": "2026-01-02T08:00:00+08:00"})
        with patch.object(api, "select_records", side_effect=selected_rows):
            response = exchange("GET", f"/api/preview?{query}", token=api.BENCHMARK_API_KEY)
        self.assertEqual(response, (200, {"count": 3, "replayable_count": 1, "missing_payload_count": 2,
                                          "warnings": ["历史数据来自本地归档"]}))

    def test_preview_validates_required_fields_and_time_order_before_lookup(self):
        fields = {"model": "sample", "start": "2026-01-01T00:00:00Z", "end": "2026-01-02T00:00:00Z"}
        invalid = [{"model": ""}, {"start": "2026-01-01T00:00:00"}, {"end": fields["start"]}]
        with patch.object(api, "select_records") as lookup:
            for changed in invalid:
                with self.subTest(changed=changed):
                    path = "/api/preview?" + urlencode({**fields, **changed})
                    status, response = exchange("GET", path, token=api.BENCHMARK_API_KEY)
                    self.assertEqual(status, 400)
                    self.assertTrue(response["error"])
            lookup.assert_not_called()


class RouteContractTests(unittest.TestCase):
    def test_missing_authentication_precedes_preview_or_task_mutation(self):
        for method, path in [("GET", "/api/preview"), ("POST", "/api/replays"),
                             ("POST", "/api/replays/missing/cancel")]:
            with self.subTest(method=method, path=path):
                status, response = exchange(method, path)
                self.assertEqual(status, 401)
                self.assertIn("token", response["error"])

    def test_unknown_route_and_missing_task_return_distinct_errors(self):
        for method, path, message in [
            ("GET", "/api/unknown", "not found"),
            ("POST", "/api/unknown", "not found"),
            ("POST", "/api/replays/missing/cancel", "replay not found"),
        ]:
            with self.subTest(method=method, path=path), patch.dict(api.jobs, clear=True):
                self.assertEqual(exchange(method, path, token=api.BENCHMARK_API_KEY),
                                 (404, {"error": message}))

    def test_no_active_job_returns_explicit_empty_snapshot(self):
        with patch.dict(api.jobs, {"old": {"status": "completed"}}, clear=True):
            self.assertEqual(exchange("GET", "/api/replays/active", token=api.BENCHMARK_API_KEY),
                             (200, {"active": False, "task": None}))

    def test_cancel_without_worker_event_returns_conflict_and_preserves_status(self):
        task = {"run_id": "pending", "target_model": "example", "status": "queued", "failed_count": 0}
        with patch.dict(api.jobs, {"pending": task}, clear=True), patch.dict(api.cancel_events, clear=True):
            status, response = exchange("POST", "/api/replays/pending/cancel", token=api.BENCHMARK_API_KEY)
        self.assertEqual(status, 409)
        self.assertEqual(response["task"]["replay_id"], "pending")
        self.assertEqual(response["task"]["status"], "queued")
        self.assertIn("unavailable", response["error"])
        self.assertNotIn("cancel_requested_at", task)

    def test_invalid_body_size_and_malformed_json_do_not_register_a_task(self):
        cases = [("empty", b"", "non-empty"), ("over limit", b" " * 1_000_001, "1 MB"),
                 ("incomplete JSON", b'{"model_id":', "valid JSON")]
        with patch.object(api, "register_job") as register:
            for label, body, detail in cases:
                with self.subTest(label=label):
                    status, response = exchange("POST", "/api/replays", body, key="sample",
                                                token=api.BENCHMARK_API_KEY)
                    self.assertEqual(status, 400)
                    self.assertIn(detail, response["error"])
            register.assert_not_called()
