"""Replay dispatch tests replace the transport, keeping scheduling and parsing real."""
import io
import json
import random
import threading
import unittest
from datetime import datetime, timedelta, timezone
from urllib.error import HTTPError
from unittest.mock import patch

from support import core


def sse_event(payload):
    return "data: " + json.dumps(payload, ensure_ascii=False)


class ProviderResponseTests(unittest.TestCase):
    def test_nonstreaming_responses(self):
        cases = [
            ("chat", {"choices": [{"message": {"content": "答复"}}],
                      "usage": {"prompt_tokens": 3, "completion_tokens": 2}}, ("答复", 3, 2)),
            ("completion", {"choices": [{"text": "ok"}]}, ("ok", None, None)),
            ("messages", {"content": [{"text": "A"}, {"type": "image"}, {"text": "B"}],
                          "usage": {"input_tokens": 0, "output_tokens": 7}}, ("AB", 0, 7)),
            ("missing content", {"choices": []}, ("", None, None)),
            ("non-object", ["other"], ("", None, None)),
        ]
        for label, payload, expected in cases:
            with self.subTest(label=label):
                self.assertEqual(core.parse_response(json.dumps(payload).encode(), False), (*expected, None))

    def test_stream_preserves_usage_across_events_and_skips_keepalives(self):
        raw = "\r\n".join([
            ": keepalive", sse_event({"message": {"usage": {"input_tokens": 8}}}),
            sse_event({"delta": {"text": "hello"}}), "data: incomplete json",
            sse_event({"usage": {"output_tokens": 1}}), "data: [DONE]",
        ]).encode()
        self.assertEqual(core.parse_response(raw, True), ("hello", 8, 1, None))

    # Known defect: splitlines() also treats valid Unicode payload characters as SSE delimiters.
    @unittest.expectedFailure
    def test_unicode_separator_inside_json_string_is_data(self):
        for char in ("\u0085", "\u2028", "\u2029"):
            value = f"一{char}二"
            for delimiter in ("\r\n", "\r", "\n"):
                with self.subTest(codepoint=ord(char), delimiter=repr(delimiter)):
                    raw = delimiter.join([sse_event({"delta": {"text": value}}), "data: [DONE]"])
                    self.assertEqual(core.parse_response(raw.encode(), True), (value, None, None, None))

    def test_fuzz_stream_reconstructs_generated_text_and_usage(self):
        seed = 3070
        rng = random.Random(seed)
        alphabet = 'abc 中🙂"\\\n'
        for case in range(192):
            pieces = ["".join(rng.choices(alphabet, k=rng.randrange(12))) for _ in range(rng.randrange(1, 10))]
            inputs, outputs = rng.randrange(1000), rng.randrange(1000)
            if rng.choice((True, False)):
                events = [{"choices": [{"delta": {"content": part}}]} for part in pieces]
                events.append({"usage": {"prompt_tokens": inputs, "completion_tokens": outputs}})
            else:
                events = [{"message": {"usage": {"input_tokens": inputs}}}]
                events.extend({"delta": {"text": part}} for part in pieces)
                events.append({"usage": {"output_tokens": outputs}})
            lines = [sse_event(event) for event in events]
            lines.insert(rng.randrange(len(lines) + 1), rng.choice(("", ": ping", "event: message")))
            raw = rng.choice(("\r", "\n", "\r\n")).join([*lines, "data: [DONE]"]).encode()
            with self.subTest(seed=seed, case=case):
                self.assertEqual(core.parse_response(raw, True), ("".join(pieces), inputs, outputs, None))


class ReplayDispatchTests(unittest.TestCase):
    start = datetime(2025, 1, 1, tzinfo=timezone.utc)
    target = "test-target"

    def setUp(self):
        self.job = {"run_id": "run", "status": "preparing", "sent_count": 0, "completed_count": 0,
                    "failed_count": 0, "results": []}
        self.cancel = threading.Event()
        local_state = patch.multiple(core, jobs={"run": self.job}, cancel_events={"run": self.cancel},
                                     MAX_WORKERS=1, LITELLM_URL="http://provider.invalid",
                                     LITELLM_API_KEY="test-transport")
        local_state.start()
        self.addCleanup(local_state.stop)
        # Persistence is covered by the SQLite tests. Keep worker actions in memory here.
        self.replace("save_job")
        self.send = self.replace("urlopen", side_effect=AssertionError("unexpected upstream call"))
        self.select = self.replace("select_records", return_value=[])
        self.targets = self.replace("query_target_models", return_value=[self.target])

    def replace(self, name, **options):
        stub = patch.object(core, name, **options)
        self.addCleanup(stub.stop)
        return stub.start()

    def row(self, name, offset=0, **fields):
        return {"_timestamp": self.start + timedelta(seconds=offset), "request_id": name,
                "call_type": "chat_completion", "prompt": "hello", **fields}

    def execute(self, rows, mode="burst", speed=1):
        self.select.return_value = rows
        core.prepare_and_run("run", "source", self.target, self.start,
                             self.start + timedelta(hours=2), speed, mode)

    @staticmethod
    def response(raw):
        response = io.BytesIO(raw)
        response.status = 200
        return response

    def test_burst_replays_both_providers_and_counts_skipped_rows(self):
        stream = sse_event({"delta": {"text": "B"}}).encode()
        self.send.side_effect = [self.response(b'{"choices":[{"text":"A"}]}'), self.response(stream)]
        self.execute([
            self.row("chat"), self.row("unsupported", call_type="unsupported"),
            self.row("messages", 3600, call_type="anthropic_messages",
                     request_body={"model": "old", "stream": True, "messages": [{"role": "user", "content": "hi"}]}),
        ])
        self.assertEqual(self.job["status"], "succeeded")
        self.assertEqual([self.job[key] for key in ("selected_count", "skipped_count", "request_count",
                                                   "sent_count", "completed_count", "failed_count")],
                         [3, 1, 2, 2, 2, 0])
        self.assertEqual([(r["request_id"], r["output"]) for r in self.job["results"]],
                         [("chat", "A"), ("messages", "B")])
        chat, messages = [call.args[0] for call in self.send.call_args_list]
        self.assertEqual(chat.full_url, "http://provider.invalid/v1/chat/completions")
        self.assertEqual(messages.full_url, "http://provider.invalid/v1/messages")
        self.assertEqual(messages.get_header("Anthropic-version"), "2023-06-01")
        for request in (chat, messages):
            self.assertEqual(request.get_method(), "POST")
            self.assertEqual(json.loads(request.data)["model"], self.target)
            self.assertEqual(request.get_header("Authorization"), "Bearer test-transport")

    def test_scheduled_speed_scales_inter_request_delay(self):
        self.send.side_effect = lambda *args, **kwargs: self.response(b"ok")
        with patch.object(core, "time", wraps=core.time) as clock, patch.object(self.cancel, "wait", return_value=False) as wait:
            clock.time.return_value = 1735689600.0
            clock.monotonic.return_value = 100.0
            self.execute([self.row("first"), self.row("second", 60)], mode="scheduled", speed=4)
        wait.assert_called_once_with(15.0)
        self.assertEqual(self.job["status"], "succeeded")
        self.assertEqual(self.job["last_scheduled_at"] - self.job["started_at"], 15.0)

    def test_cancel_before_preparation_skips_reads_and_dispatch(self):
        self.cancel.set()
        self.execute([self.row("never")])
        self.assertEqual(self.job["status"], "cancelled")
        self.assertEqual(self.job["sent_count"], 0)
        self.select.assert_not_called()
        self.send.assert_not_called()

    def test_no_replayable_rows_persists_skip_count(self):
        with self.assertLogs(core.logger, level="ERROR"):
            self.execute([{}, self.row("unsupported", call_type="unsupported")])
        self.assertEqual(self.job["status"], "failed")
        self.assertEqual((self.job["request_count"], self.job["skipped_count"]), (0, 2))
        self.assertIn("No replayable requests", self.job["error"])
        self.send.assert_not_called()

    def test_unavailable_target_fails_before_dispatch(self):
        self.targets.return_value = []
        with self.assertLogs(core.logger, level="ERROR"):
            self.execute([self.row("first")])
        self.assertEqual(self.job["status"], "failed")
        self.assertIn("target model", self.job["error"])
        self.send.assert_not_called()

    def test_failed_requests_preserve_partial_results_and_redact_credentials(self):
        denied = HTTPError("http://provider.invalid", 403, "test rejection", {},
                           io.BytesIO(b'{"error":{"token":"example-value"}}'))
        self.send.side_effect = [denied, TimeoutError(), self.response(sse_event({"type": "error"}).encode()),
                                 self.response(b'{"choices":[{"text":"ok"}]}')]
        with self.assertLogs(core.logger, level="ERROR"):
            self.execute([self.row("denied"), self.row("slow"),
                          self.row("stream", request_body={"messages": [{"content": "x"}], "stream": True}),
                          self.row("success")])
        self.assertEqual(self.job["status"], "failed")
        self.assertEqual(self.job["error"], "3 request(s) failed")
        self.assertEqual((self.job["completed_count"], self.job["failed_count"]), (4, 3))
        by_id = {r["request_id"]: r for r in self.job["results"]}
        self.assertEqual(by_id["denied"]["status_code"], 403)
        self.assertIn("[REDACTED]", by_id["denied"]["error"])
        self.assertNotIn("example-value", by_id["denied"]["error"])
        self.assertIn("timed out", by_id["slow"]["error"])
        self.assertIn("stream", by_id["stream"]["error"])
        self.assertEqual(by_id["success"]["output"], "ok")
