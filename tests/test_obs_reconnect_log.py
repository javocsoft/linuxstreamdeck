"""Retrying a closed OBS must not flood the log.

The monitor retries every few seconds for as long as OBS is closed, and the
library logs a full traceback each time. These tests use the real library
against a port nobody listens on, because the noise comes from the library.
"""

from __future__ import annotations

import logging
import socket
import unittest
from unittest import mock

from linuxstreamdeck.core.events import EventBus
from linuxstreamdeck.obs import client as obs_client
from linuxstreamdeck.obs.client import OBSClient


class ReconnectLogTests(unittest.TestCase):
    def setUp(self) -> None:
        # Bound but never listening: connections are refused, and nothing else
        # can take the port while the test runs.
        self.socket = socket.socket()
        self.addCleanup(self.socket.close)
        self.socket.bind(("127.0.0.1", 0))
        self.port = self.socket.getsockname()[1]
        self.client = OBSClient(EventBus())
        self.client.configure("127.0.0.1", self.port, "")

    def test_repeated_refusals_are_reported_once_without_traceback(self) -> None:
        with self.assertLogs(level=logging.INFO) as captured:
            for _ in range(5):
                self.client._try_connect()
        self.assertEqual(len(captured.records), 1, captured.output)
        record = captured.records[0]
        self.assertEqual(record.name, obs_client.__name__)
        self.assertIsNone(record.exc_info)
        self.assertIn("ConnectionRefusedError", record.getMessage())

    def test_a_different_failure_is_reported(self) -> None:
        with self.assertLogs(level=logging.INFO) as captured:
            self.client._try_connect()
            with mock.patch.object(
                obs_client.obsws, "ReqClient", side_effect=RuntimeError("bad login")
            ):
                self.client._try_connect()
                self.client._try_connect()
        self.assertEqual(len(captured.records), 2, captured.output)
        self.assertIn("bad login", captured.records[1].getMessage())

    def test_new_settings_report_the_failure_again(self) -> None:
        with self.assertLogs(level=logging.INFO) as captured:
            self.client._try_connect()
            self.client.configure("127.0.0.1", self.port, "")
            self.client._try_connect()
        self.assertEqual(len(captured.records), 2, captured.output)

    def test_a_successful_connection_resets_the_report(self) -> None:
        with self.assertLogs(level=logging.INFO) as captured:
            self.client._try_connect()
            with mock.patch.object(obs_client.obsws, "ReqClient"), \
                    mock.patch.object(obs_client.obsws, "EventClient"), \
                    mock.patch.object(self.client, "_prime_state"):
                self.client._try_connect()
            self.client._teardown(emit=False)
            self.client._try_connect()
        refusals = [r for r in captured.records if "unavailable" in r.getMessage()]
        self.assertEqual(len(refusals), 2, captured.output)

    def test_errors_after_connecting_are_still_logged(self) -> None:
        logger = logging.getLogger("obsws_python.reqs.ReqClient")

        def send() -> None:
            logger.error("request failed")

        with self.assertLogs(logger, level=logging.ERROR) as captured:
            send()
        self.assertEqual(len(captured.records), 1)


if __name__ == "__main__":
    unittest.main()
