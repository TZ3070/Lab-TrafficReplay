"""Exercise a complete archive-backed replay through the public HTTP interface."""
import io
import json
import threading
import unittest
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from http_support import exchange
from support import api, core


class ArchiveReplayWorkflowTests(unittest.TestCase):
    def setUp(self):
        resources = ExitStack()
        self.addCleanup(resources.close)
        root = Path(resources.enter_context(TemporaryDirectory()))
        archive = root / "week.jsonl"
        archived = {"model": "retired", "timestamp": 100, "call_type": "completion"}
        rows = [
            {**archived, "request_id": "first", "prompt": "hello"},
            {**archived, "request_id": "missing-body"},
            {**archived, "request_id": "outside", "timestamp": 110, "prompt": "too late"},
        ]
        archive.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        resources.enter_context(patch.multiple(
            core, SPENDLOGS_JSONL=str(archive), SPENDLOGS_MANIFEST="",
            STATE_DB_PATH=str(root / "state.sqlite"),
        ))
        for registry in (core.jobs, core.cancel_events):
            resources.enter_context(patch.dict(registry, clear=True))
        core.initialize_state_db()
        resources.enter_context(patch.object(core, "postgres_connect", side_effect=OSError("offline")))
        self.transport = resources.enter_context(patch.object(core, "urlopen", side_effect=self.provider))
        self.workers = []

        def capture_thread(**kwargs):
            thread = threading.Thread(**kwargs)
            self.workers.append(thread)
            return thread

        threads = SimpleNamespace(Event=threading.Event, Thread=capture_thread)
        resources.enter_context(patch.object(api, "threading", threads))
        self.addCleanup(self.join_workers)

    def join_workers(self):
        for thread in self.workers:
            thread.join(timeout=5)
            self.assertFalse(thread.is_alive(), "replay worker failed to finish")

    @staticmethod
    def provider(request, timeout):
        routes = {
            ("GET", "/v1/models"): {"data": [{"id": "replacement"}]},
            ("POST", "/v1/chat/completions"): {"choices": [{"text": "hi"}],
                                                "usage": {"prompt_tokens": 3, "completion_tokens": 1}},
        }
        payload = routes[(request.get_method(), request.selector)]
        response = io.BytesIO(json.dumps(payload).encode())
        response.status = 200
        return response

    def test_replay_result_survives_restart_and_retry_without_resending(self):
        params = b'{"source_model":"retired","target_model":"replacement","start_time":100,"end_time":110}'
        options = {"token": api.BENCHMARK_API_KEY, "key": "one-replay"}
        status, created = exchange("POST", "/api/replays", params, **options)
        self.assertEqual(status, 202, created)
        self.join_workers()

        path = f"/api/replays/{created['replay_id']}"
        status, finished = exchange("GET", path, token=api.BENCHMARK_API_KEY)
        self.assertEqual((status, finished["status"]), (200, "succeeded"), finished)
        self.assertEqual((finished["selected_count"], finished["skipped_count"]), (2, 1))
        self.assertEqual(finished["progress"]["percent"], 100)
        result, = finished["results"]
        self.assertEqual((result["request_id"], result["output"], result["input_tokens"],
                          result["output_tokens"]), ("first", "hi", 3, 1))
        requests = [call.args[0] for call in self.transport.call_args_list]
        self.assertEqual([r.get_method() for r in requests], ["GET", "POST"])
        self.assertEqual(json.loads(requests[1].data), {
            "model": "replacement", "messages": [{"role": "user", "content": "hello"}],
        })

        core.jobs.clear()
        core.cancel_events.clear()
        core.initialize_state_db()
        self.assertEqual(exchange("POST", "/api/replays", params, **options), (200, finished))
        self.assertEqual(exchange("GET", path, token=api.BENCHMARK_API_KEY), (200, finished))
        self.assertEqual(len(self.workers), 1)
        self.assertEqual(self.transport.call_count, 2)
