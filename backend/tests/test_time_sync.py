"""Verify clock sampling and adjustment decisions using synthetic clocks and pipes."""
import importlib.util
import io
import json
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch


def load_helper(name):
    path = Path(__file__).resolve().parents[1] / "time-sync" / (name + ".py")
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


receiver = load_helper("receive_on_b")
sender = load_helper("sync_from_a")


class ReceiveTimeTests(unittest.TestCase):
    def adjust(self, offset=2, rtt=0.25, age=1, wall_delta=1, apply=False):
        requests = [{"action": "probe"}, {"action": "adjust", "id": "sample",
                     "offset": offset, "rtt": rtt, "apply": apply}]
        wire = io.StringIO("".join(json.dumps(row) + "\n" for row in requests))
        clock = SimpleNamespace(time=MagicMock(side_effect=[100, 100, 100 + wall_delta, 101]),
                                monotonic=MagicMock(side_effect=[10, 10 + age]))
        output = io.StringIO()
        args = ["receive_on_b", "--chronyc", "/test/chronyc", "--socket", "/test/socket"]
        with patch.object(sys, "argv", args), patch.object(sys, "stdin", wire), \
             patch.object(receiver, "time", clock), redirect_stdout(output), \
             patch.object(receiver.uuid, "uuid4", return_value=SimpleNamespace(hex="sample")), \
             patch.object(receiver.subprocess, "run") as run:
            run.return_value.stdout = "accepted\n"
            receiver.main()
        probe, reply = map(json.loads, output.getvalue().splitlines())
        self.assertEqual(probe, {"id": "sample", "received_at": 100, "sent_at": 100})
        return reply, run

    def test_preview_computes_corrected_utc_time(self):
        reply, run = self.adjust()
        self.assertEqual(reply, {"submitted_to_chrony": False,
                                 "reference_utc": "1970-01-01T00:01:39+00:00"})
        run.assert_not_called()

    def test_apply_submits_one_corrected_sample(self):
        reply, run = self.adjust(apply=True)
        self.assertEqual(reply, {"submitted_to_chrony": True, "output": "accepted"})
        run.assert_called_once()
        command, = run.call_args.args
        self.assertEqual(command, ["/test/chronyc", "-h", "/test/socket", "settime",
                                   "Jan 01, 1970 00:01:39 UTC"])

    def test_unusable_samples_never_submit_a_correction(self):
        cases = [
            ({"age": 31}, "Sample expired"),
            ({"wall_delta": 2}, "clock changed"),
            ({"offset": -301}, "Offset exceeds"),
            ({"rtt": 1.01}, "delay exceeds"),
            ({"rtt": -0.01}, "delay exceeds"),
        ]
        for params, reason in cases:
            with self.subTest(params=params):
                reply, run = self.adjust(**params, apply=True)
                self.assertIn(reason, reply["error"])
                run.assert_not_called()


class SendTimeTests(unittest.TestCase):
    def test_minimum_delay_sample_is_sent_to_receiver(self):
        process = MagicMock(stdin=io.StringIO())
        probes = [{"id": name, "received_at": 103, "sent_at": 103}
                  for name in ("first", "best", "last")]
        process.stdout = io.StringIO("".join(json.dumps(row) + "\n" for row in
                                             [*probes, {"submitted_to_chrony": False}]))
        submitted = []
        process.stdin = MagicMock()
        process.stdin.write.side_effect = lambda line: submitted.append(json.loads(line))
        times = [100, 100.5, 100, 100.25, 100, 100.75]
        clock = SimpleNamespace(time=MagicMock(side_effect=times),
                                monotonic=MagicMock(side_effect=times))
        with patch.object(sys, "argv", ["sync", "--host", "b", "--remote-command", "receive"]), \
             patch.object(sender, "time", clock), patch.object(sender.subprocess, "Popen") as spawn, \
             redirect_stdout(io.StringIO()):
            spawn.return_value.__enter__.return_value = process
            sender.main()
        self.assertEqual(submitted[:3], [{"action": "probe"}] * 3)
        self.assertEqual(submitted[3:], [{"action": "adjust", "id": "best",
                                          "offset": 2.875, "rtt": 0.25, "apply": False}])

    def test_receiver_errors_propagate_to_sender(self):
        for text, error in [("", "closed"), ('{"error":"expired"}\n', "expired")]:
            with self.subTest(error=error):
                pipe = SimpleNamespace(stdin=io.StringIO(), stdout=io.StringIO(text))
                with self.assertRaisesRegex(RuntimeError, error):
                    sender.exchange(pipe, {"action": "probe"})

    def test_invalid_clock_samples_abort_before_adjustment_and_close_ssh(self):
        cases = [
            ("local clock jump", 1.0, 0.5, 0, "clock changed"),
            ("negative network delay", 0.1, 0.1, 0.5, "Invalid timing sample"),
            ("all probes slow", 1.5, 1.5, 0, "round-trip exceeds"),
        ]
        for label, wall_elapsed, elapsed, processing_time, message in cases:
            with self.subTest(label=label):
                process = MagicMock()
                samples = {"id": "sample", "received_at": 100, "sent_at": 100 + processing_time}
                clock = SimpleNamespace(time=MagicMock(side_effect=[100, 100 + wall_elapsed] * 3),
                                        monotonic=MagicMock(side_effect=[0, elapsed] * 3))
                with patch.object(sys, "argv", ["sync", "--host", "b", "--remote-command", "receive"]), \
                     patch.object(sender, "time", clock), patch.object(sender.subprocess, "Popen") as spawn, \
                     patch.object(sender, "exchange", return_value=samples) as exchange:
                    spawn.return_value.__enter__.return_value = process
                    with self.assertRaisesRegex(RuntimeError, message):
                        sender.main()
                self.assertTrue(exchange.called)
                self.assertTrue(all(call.args == (process, {"action": "probe"})
                                    for call in exchange.call_args_list))
                process.stdin.close.assert_called_once_with()
                process.wait.assert_called_once_with(timeout=5)
