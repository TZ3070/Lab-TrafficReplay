"""Exercise the HTTP handler and its durable task store without network services."""
import json
import sqlite3
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from http_support import exchange
from support import api, core


class ReplayApiTests(unittest.TestCase):
    def setUp(self):
        resources = ExitStack()
        self.addCleanup(resources.close)
        tmp = resources.enter_context(TemporaryDirectory())
        resources.enter_context(patch.object(core, "STATE_DB_PATH", str(Path(tmp) / "state.sqlite")))
        for registry in (core.jobs, core.cancel_events):
            resources.enter_context(patch.dict(registry, clear=True))
        self.worker = Mock()
        threads = SimpleNamespace(Event=threading.Event, Thread=self.worker)
        resources.enter_context(patch.object(api, "threading", threads))
        core.initialize_state_db()
        self.request = {"model_id": "example", "start_time": 100, "end_time": 200}

    def create(self, payload=None, key="operation"):
        data = self.request if payload is None else payload
        return exchange("POST", "/api/replays", json.dumps(data).encode(),
                        key=key, token=api.BENCHMARK_API_KEY)

    def accepted(self):
        status, task = self.create()
        self.assertEqual(status, 202, task)
        return task["replay_id"]

    def test_identical_requests_in_legacy_and_current_format_launch_one_worker(self):
        run_id = self.accepted()
        legacy = {"source_model": "example", "target_model": "example", "speed": "*1",
                  "start": "1970-01-01T00:01:40Z", "end": "1970-01-01T00:03:20Z"}
        status, duplicate = self.create(legacy)
        self.assertEqual((status, duplicate["replay_id"]), (200, run_id))
        self.worker.return_value.start.assert_called_once_with()

    def test_changed_request_or_second_active_task_returns_conflict(self):
        run_id = self.accepted()
        status, conflict = self.create({**self.request, "speed": 2})
        self.assertEqual(status, 409)
        self.assertIn("different request", conflict["error"])
        status, busy = self.create(key="second-operation")
        self.assertEqual((status, busy["active_task"]["replay_id"]), (409, run_id))
        self.worker.return_value.start.assert_called_once_with()

    def test_burst_preserves_source_and_target_in_active_task(self):
        data = {"source_model": "source", "target_model": "destination",
                "start_time": 100, "end_time": 200, "speed": "burst"}
        status, task = self.create(data)
        self.assertEqual(status, 202)
        self.assertEqual((task["source_model"], task["target_model"]), ("source", "destination"))
        self.assertEqual((task["dispatch_mode"], task["speed"]), ("burst", "burst"))
        status, active = exchange("GET", "/api/replays/active", token=api.BENCHMARK_API_KEY)
        self.assertEqual((status, active), (200, {"active": True, "task": task}))

    def test_invalid_submission_does_not_register_a_job(self):
        cases = [
            ("missing body fields", {}, "key"),
            ("non-object body", [], "key"),
            ("no key", self.request, None),
            ("too long key", self.request, "k" * 257),
            ("empty model", {**self.request, "model_id": ""}, "key"),
            ("empty interval", {**self.request, "end_time": 100}, "key"),
            ("unknown dispatch", {**self.request, "dispatch_mode": "fast"}, "key"),
            ("contradictory dispatch", {**self.request, "dispatch_mode": "scheduled", "speed": "burst"}, "key"),
            ("zero speed", {**self.request, "speed": 0}, "key"),
            ("nonfinite speed", {**self.request, "speed": "inf"}, "key"),
            ("invalid multiplier", {**self.request, "speed": "*"}, "key"),
        ]
        for label, payload, key in cases:
            with self.subTest(label=label):
                status, result = self.create(payload, key)
                self.assertEqual(status, 400, result)
                self.assertTrue(result["error"])
                self.assertFalse(core.jobs)
        self.worker.assert_not_called()

    def test_public_model_lookup_and_private_task_lookup(self):
        with patch.object(api, "query_models", return_value=["source"]), \
             patch.object(api, "query_target_models", return_value=["target"]):
            self.assertEqual(exchange("GET", "/api/models"),
                             (200, {"source_models": ["source"], "target_models": ["target"]}))
        for token in (None, "invalid"):
            with self.subTest(token=token):
                self.assertEqual(exchange("GET", "/api/replays/active", token=token)[0], 401)
        self.assertEqual(exchange("GET", "/api/replays/missing", token=api.BENCHMARK_API_KEY)[0], 404)

    def test_cancel_is_idempotent_and_persisted(self):
        run_id = self.accepted()
        path = f"/api/replays/{run_id}/cancel"
        status, cancelling = exchange("POST", path, token=api.BENCHMARK_API_KEY)
        self.assertEqual((status, cancelling["status"], cancelling["cancellable"]),
                         (202, "cancelling", False))
        self.assertTrue(core.cancel_events[run_id].is_set())
        self.assertEqual(exchange("POST", path, token=api.BENCHMARK_API_KEY), (202, cancelling))
        core.jobs.clear()
        status, persisted = self.create()
        self.assertEqual((status, persisted), (200, cancelling))

    def test_restart_fails_interrupted_job_and_accepts_a_new_one(self):
        interrupted = self.accepted()
        core.jobs.clear()
        core.cancel_events.clear()
        core.initialize_state_db()
        status, recovered = self.create()
        self.assertEqual((status, recovered["replay_id"], recovered["status"]),
                         (200, interrupted, "failed"))
        self.assertIn("restarted", recovered["error"])
        self.assertIsInstance(recovered["finished_at"], (int, float))
        self.assertEqual(exchange("POST", f"/api/replays/{interrupted}/cancel",
                                  token=api.BENCHMARK_API_KEY)[0], 409)
        status, fresh = self.create(key="new-operation")
        self.assertEqual(status, 202)
        self.assertNotEqual(fresh["replay_id"], interrupted)

    def test_restart_preserves_terminal_job_counts_and_finish_time(self):
        run_id = self.accepted()
        core.update_job(run_id, status="running", request_count=2, started_at=101)
        for code in (200, 503):
            core.increment_sent(run_id)
            core.append_result(run_id, {"status_code": code})
        core.update_job(run_id, status="completed", finished_at=110)
        core.jobs.clear()
        core.initialize_state_db()
        status, task = exchange("GET", f"/api/replays/{run_id}", token=api.BENCHMARK_API_KEY)
        self.assertEqual(status, 200)
        self.assertEqual((task["status"], task["finished_at"], task["failed_count"]),
                         ("completed", 110, 1))
        self.assertEqual(task["progress"], {"ready": True, "total": 2, "sent": 2, "completed": 2,
                                           "skipped": 0, "percent": 100, "sent_percent": 100})

    def test_concurrent_registration_of_same_key_yields_one_durable_job(self):
        barrier = threading.Barrier(2, timeout=5)

        def register(run_id):
            barrier.wait()
            return core.register_job({"run_id": run_id, "status": "queued"}, "key", "fingerprint")

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(register, ("first", "second")))
        self.assertCountEqual([state for state, _ in outcomes], ["created", "existing"])
        self.assertEqual(outcomes[0][1]["run_id"], outcomes[1][1]["run_id"])
        self.assertEqual(len(core.jobs), 1)

    def test_storage_error_returns_server_error_without_launching_worker(self):
        with patch.object(api, "register_job", side_effect=sqlite3.OperationalError("test storage failure")):
            status, result = self.create()
        self.assertEqual((status, result), (500, {"error": "Replay state storage is unavailable"}))
        self.worker.assert_not_called()
