"""Load the benchmark with isolated, disposable configuration for unittest discovery."""
import atexit
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

BACKEND = Path(__file__).resolve().parents[1]
_sandbox = tempfile.TemporaryDirectory(prefix="benchmark-tests-")
atexit.register(_sandbox.cleanup)
_root = Path(_sandbox.name)
_test_env = {
    "SPENDLOGS_JSONL": str(_root / "empty.jsonl"),
    "SPENDLOGS_MANIFEST": "",
    "POSTGRES_HOST": "unused.invalid",
    "POSTGRES_PORT": "5432",
    "POSTGRES_DB": "test",
    "POSTGRES_USER": "test",
    "POSTGRES_PASSWORD": "",
    "POSTGRES_DSN": "",
    "LITELLM_URL": "http://unused.invalid",
    "LITELLM_MASTER_KEY": "test-only",
    "BENCHMARK_API_KEY": "test-only",
    "BENCHMARK_PORT": "0",
    "BENCHMARK_HOST": "127.0.0.1",
    "BENCHMARK_MAX_WORKERS": "2",
    "BENCHMARK_RESPONSE_READ_TIMEOUT": "1",
    "BENCHMARK_STATE_DB": str(_root / "state.sqlite"),
}

# core initializes SQLite at import time. Never load local deployment settings.
with patch.dict(os.environ, _test_env, clear=True), patch.object(
    sys, "path", [str(BACKEND), *sys.path]
):
    from app.benchmark import api, core
