"""Exercise process startup/shutdown and database configuration at their IO boundaries."""
import runpy
import sys
import unittest
from unittest.mock import Mock, patch

from support import BACKEND, api, core


class RuntimeTests(unittest.TestCase):
    def test_server_closes_on_interrupt(self):
        with patch("http.server.ThreadingHTTPServer") as server, patch("logging.basicConfig"), \
             patch.object(sys, "path", [str(BACKEND), *sys.path]):
            server.return_value.serve_forever.side_effect = KeyboardInterrupt
            runpy.run_module("app.benchmark.app", run_name="__main__")
        server.assert_called_once_with((core.HOST, core.PORT), api.Handler)
        server.return_value.server_close.assert_called_once_with()

    def test_database_dsn_is_passed_to_primary_driver(self):
        driver = Mock()
        with patch.dict(sys.modules, {"psycopg": driver}), \
             patch.object(core, "POSTGRES_DSN", "dbname=test"):
            self.assertIs(core.postgres_connect(), driver.connect.return_value)
        driver.connect.assert_called_once_with("dbname=test", connect_timeout=10)

    def test_fallback_driver_receives_connection_fields(self):
        driver = Mock()
        with patch.dict(sys.modules, {"psycopg": None, "psycopg2": driver}):
            self.assertIs(core.postgres_connect(), driver.connect.return_value)
        driver.connect.assert_called_once_with(host=core.POSTGRES_HOST, port=core.POSTGRES_PORT,
                                               dbname=core.POSTGRES_DB, user=core.POSTGRES_USER,
                                               password=None, connect_timeout=10)

    def test_missing_drivers_report_configuration_error(self):
        with patch.dict(sys.modules, {"psycopg": None, "psycopg2": None}):
            with self.assertRaisesRegex(RuntimeError, "no driver is installed"):
                core.postgres_connect()
