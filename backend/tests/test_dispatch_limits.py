"""Control upstream completion order while exercising the real worker pool."""
import io
import json
import threading
import unittest
from concurrent.futures import wait
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from support import core


class DispatchLimitsTests(unittest.TestCase):
    def setUp(self):
        self.job = {"status": "queued", "sent_count": 0, "completed_count": 0, "failed_count": 0}
        self.cancel = threading.Event()
        settings = patch.multiple(core, jobs={"run": self.job}, cancel_events={"run": self.cancel},
                                  MAX_WORKERS=2)
        settings.start()
        self.addCleanup(settings.stop)

        start = datetime(2025, 1, 1, tzinfo=timezone.utc)
        self.prepared = []
        self.release = {}
        for index in range(5):
            request_id = str(index)
            self.release[request_id] = threading.Event()
            record = {"request_id": request_id, "_timestamp": start + timedelta(hours=index)}
            self.prepared.append((record, {"messages": [{"content": request_id}]}, "/v1/chat/completions"))

    def upstream(self, request, timeout):
        request_id = json.loads(request.data)["messages"][0]["content"]
        if not self.release[request_id].wait(5):
            raise TimeoutError(f"test did not release request {request_id}")
        response = io.BytesIO(b'{"choices":[{"text":"ok"}]}')
        response.status = 200
        return response

    def dispatch(self, mode):
        with patch.object(core, "urlopen", side_effect=self.upstream), patch.object(core, "save_job"):
            core.run_replay("run", "target", self.prepared, 1, mode)

    def test_burst_replaces_one_finished_request_at_a_time(self):
        windows = []

        def finish_next(futures, *, timeout, return_when):
            windows.append((self.job["sent_count"], len(futures)))
            self.release[str(len(windows) - 1)].set()
            done, pending = wait(futures, timeout=5, return_when=return_when)
            self.assertTrue(done, "released worker did not complete")
            return done, pending

        with patch.object(core, "wait", side_effect=finish_next):
            self.dispatch("burst")
        self.assertEqual(windows, [(2, 2), (3, 2), (4, 2), (5, 2), (5, 1)])
        self.assertEqual(self.job["status"], "succeeded")
        self.assertEqual(self.job["completed_count"], 5)

    def test_cancel_during_burst_drains_in_flight_requests_only(self):
        def cancel_first_batch(futures, *, timeout, return_when):
            self.cancel.set()
            self.release["0"].set()
            self.release["1"].set()
            return wait(futures, timeout=5, return_when=return_when)

        with patch.object(core, "wait", side_effect=cancel_first_batch):
            self.dispatch("burst")
        self.assertEqual(self.job["status"], "cancelled")
        self.assertEqual((self.job["sent_count"], self.job["completed_count"]), (2, 2))
        self.assertCountEqual([r["request_id"] for r in self.job["results"]], ["0", "1"])
        self.assertEqual(self.job["failed_count"], 0)

    def test_cancel_while_waiting_for_scheduled_request_skips_remaining_rows(self):
        def cancel_at_delay(delay):
            self.assertGreater(delay, 0)
            self.cancel.set()
            return True

        self.release["0"].set()
        with patch.object(self.cancel, "wait", side_effect=cancel_at_delay) as wait_for_delay:
            self.dispatch("scheduled")
        wait_for_delay.assert_called_once()
        self.assertEqual(self.job["status"], "cancelled")
        self.assertEqual((self.job["sent_count"], self.job["completed_count"]), (1, 1))
        self.assertEqual([r["request_id"] for r in self.job["results"]], ["0"])
