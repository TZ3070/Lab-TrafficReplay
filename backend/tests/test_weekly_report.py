"""Exercise the Prometheus weekly report without a live metrics service."""
import io
import json
import os
import re
import subprocess
import sys
import unittest
from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "weekly_report.py"
with patch.object(sys, "path", [str(SCRIPT.parent), *sys.path]):
    import weekly_report

MONDAY = date(2026, 12, 14)
END = int(datetime.fromisoformat("2026-12-21T00:00:00+08:00").timestamp())
WEEK = 604800
VALUES = {
    "request_success_total": 4, "prompt_tokens_total": 100, "generation_tokens_total": 24,
    "time_to_first_token_seconds_sum": 1, "time_to_first_token_seconds_count": 4,
    "time_to_first_token_seconds_bucket": 0.4,
    "e2e_request_latency_seconds_sum": 10, "e2e_request_latency_seconds_count": 4,
    "e2e_request_latency_seconds_bucket": 5,
    "inter_token_latency_seconds_sum": 0.5, "inter_token_latency_seconds_count": 20,
    "request_queue_time_seconds_sum": 0.02, "request_queue_time_seconds_count": 4,
    "request_decode_time_seconds_sum": 0.3, "request_generation_tokens_sum": 24,
    "request_generation_tokens_count": 4,
}


def vector(stamp, **samples):
    return [{"metric": {"model_name": model}, "value": [stamp, str(value)]}
            for model, value in samples.items()]


class WeeklyReportTests(unittest.TestCase):
    def test_client_retains_proxy_path_and_does_not_trust_query_warnings(self):
        with patch.dict(os.environ, {"PROMETHEUS_BEARER_TOKEN": "test-only"}, clear=True), \
                patch.object(weekly_report, "build_opener") as build:
            lookup = weekly_report.make_client("https://metrics.example/base/", "/api/prometheus/query", 30)
            body = {"status": "success", "data": {"resultType": "vector", "result": vector(END, m=15)}}
            opener = build.return_value
            opener.open.return_value = io.BytesIO(json.dumps(body).encode())
            self.assertEqual(lookup("sum with spaces", END), vector(END, m=15))
            request = opener.open.call_args.args[0]
            url = urlsplit(request.full_url)
            self.assertEqual(url.path, "/base/api/prometheus/query")
            self.assertEqual(parse_qs(url.query), {"query": ["sum with spaces"], "time": [str(END)]})
            self.assertEqual(request.get_header("Authorization"), "Bearer test-only")
            body["warnings"] = ["potentially partial"]
            opener.open.return_value = io.BytesIO(json.dumps(body).encode())
            with self.assertRaises(ValueError):
                lookup("query", END)
            with self.assertRaises(ValueError):
                weekly_report.make_client("http://metrics.example", "/api/v1/query", 30)

    def test_grouped_usage_nonfinite_latency_and_report_escaping(self):
        def lookup(expression, stamp):
            self.assertEqual(stamp, END)
            self.assertIn('vllm_', expression)
            self.assertIn('model_name, role', expression)
            self.assertIn('job="prod"', expression)
            return [{"metric": {"model_name": "<script>test|x</script>", "role": role},
                     "value": [stamp, "NaN" if "_bucket" in expression else str(n)]}
                    for role, n in (("proxy", 6), ("decode", 4))]

        data = weekly_report.report(MONDAY, ("model_name", "role"), {"job": "prod"},
                                    lookup, prefix="vllm_", compare=False)
        self.assertIsNone(data["previous"])
        self.assertEqual(len(data["current"]["models"]), 2)
        self.assertIsNone(data["current"]["models"][0]["p95_e2e_ms"])
        self.assertAlmostEqual(data["current"]["totals"]["requests_per_second"], 10 / WEEK)
        self.assertNotIn("<script>", weekly_report.html_report(data))
        self.assertIn("&#124;", weekly_report.markdown(data))
        json.dumps(data, allow_nan=False)

    def test_invalid_labels_and_duplicate_results(self):
        for groups, labels in [(("role",), []), (("model_name", "le"), []),
                               (("model_name",), ["job=one", "job=two"]),
                               (("model_name",), ["bad-name=x"])]:
            with self.assertRaises(ValueError):
                weekly_report.check_labels(groups, labels)
        with self.assertRaises(ValueError):
            weekly_report.parse_vector(vector(END, alpha=1) * 2, ("model_name",))

    def test_promql_windows_model_totals_and_latency_units(self):
        calls = []

        def lookup(expression, stamp):
            calls.append((expression, stamp))
            metric = re.search(r"vllm:([a-z0-9_]+)", expression).group(1)
            value = VALUES.get(metric, 1)
            if stamp == END - WEEK:
                value *= 2
            return vector(stamp, alpha=value, beta=value * 3)

        data = weekly_report.report(MONDAY, ("model_name",), {"env": 'gray"1'}, lookup)
        self.assertEqual(sum(stamp == END - WEEK for _, stamp in calls), 3)
        for expression, stamp in calls:
            self.assertIn(stamp, (END, END - WEEK))
            self.assertIn(f"[{WEEK}s] @ {stamp}", expression)
            self.assertIn(r'env="gray\"1"', expression)
            if "_bucket" in expression:
                self.assertRegex(expression, r"histogram_quantile\(0\.95,\s*sum by \(model_name,\s*le\)")
            elif "_total" in expression:
                self.assertIn("sum by (model_name) (increase(", expression)
        current = data["current"]
        self.assertEqual(data["previous"]["totals"]["requests"], 32)
        self.assertEqual(current["totals"]["requests"], 16)
        self.assertEqual(current["totals"]["total_tokens"], 496)
        models = {row["labels"]["model_name"]: row for row in current["models"]}
        self.assertEqual(models["beta"]["requests"], 12)
        expected = dict(requests=4, input_tokens=100, output_tokens=24, total_tokens=124, ttft_ms=250,
                        e2e_ms=2500, itl_ms=25, queue_ms=5, tpot_ms=15, p95_e2e_ms=5000, p95_ttft_ms=400)
        for key, value in expected.items():
            self.assertAlmostEqual(models["alpha"][key], value, msg=key)

    def test_partial_query_failure_and_missing_model_are_not_zero(self):
        def lookup(expression, stamp):
            if "time_to_first_token_seconds_sum" in expression:
                raise ValueError("query failed")
            if "generation_tokens_total" in expression:
                return vector(stamp, alpha=8)
            return vector(stamp, alpha=2, beta=3)

        current = weekly_report.report(MONDAY, ("model_name",), {}, lookup)["current"]
        self.assertTrue(current["issues"])
        models = {row["labels"]["model_name"]: row for row in current["models"]}
        self.assertEqual(models["alpha"]["total_tokens"], 10)
        self.assertIsNone(models["alpha"]["ttft_ms"])
        self.assertIsNone(models["beta"]["output_tokens"])
        self.assertIsNone(models["beta"]["total_tokens"])
        self.assertEqual(current["totals"]["input_tokens"], 5)
        self.assertIsNone(current["totals"]["total_tokens"])

    def test_no_traffic_and_zero_tpot_denominator(self):
        def lookup(expression, stamp):
            return vector(stamp, idle=0, single=1)

        current = weekly_report.report(MONDAY, ("model_name",), {}, lookup)["current"]
        models = {row["labels"]["model_name"]: row for row in current["models"]}
        self.assertEqual(models["idle"]["total_tokens"], 0)
        self.assertIsNone(models["idle"]["e2e_ms"])
        self.assertIsNone(models["idle"]["tpot_ms"])
        self.assertIsNone(models["single"]["tpot_ms"])
        empty = weekly_report.report(MONDAY, ("model_name",), {}, lambda expr, stamp: [])["current"]
        self.assertFalse(empty["models"])
        self.assertIsNone(empty["totals"]["requests"])

    def test_offline_demo_json_and_rendered_files(self):
        def demo(*args):
            command = [sys.executable, "-B", str(SCRIPT), "--demo", "--week", str(MONDAY), *args]
            result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout

        self.assertTrue(json.loads(demo("--format", "json"))["current"]["models"])
        with TemporaryDirectory() as root:
            for suffix, marker in ((".html", "<html"), (".md", "# ")):
                path = Path(root) / ("weekly" + suffix)
                demo("-o", str(path))
                text = path.read_text(encoding="utf-8")
                self.assertIn(marker, text)
                self.assertIn(str(MONDAY), text)
                self.assertIn("模拟", text)
