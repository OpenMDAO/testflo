"""Timeouts must let MPI launchers clean up their ranks."""

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from testflo.test import Test as FloTest


class TestSubprocessCleanup(unittest.TestCase):
    def _run(self, command, timeout):
        test = FloTest.__new__(FloTest)
        test.options = SimpleNamespace(nocapture=False, timeout=timeout)
        queue = SimpleNamespace(
            _token=SimpleNamespace(address=("localhost", 1), id="cleanup-test")
        )
        with mock.patch.dict(os.environ):
            return test._run_subproc(command, queue, dict(os.environ))

    @unittest.skipIf(sys.platform == "win32", "requires a SIGTERM handler")
    def test_timeout_allows_launcher_cleanup(self):
        # A launcher must receive SIGTERM so it can tear down its ranks.
        # subprocess.run(timeout=...) sends SIGKILL and skips this cleanup.
        with tempfile.TemporaryDirectory() as directory:
            cleaned = Path(directory) / "cleaned"
            script = """
import signal
import sys
import time
from pathlib import Path

def cleanup(signum, frame):
    Path(sys.argv[1]).write_text('cleaned')
    raise SystemExit(0)

signal.signal(signal.SIGTERM, cleanup)
time.sleep(60)
"""
            result = self._run([sys.executable, "-c", script, str(cleaned)], timeout=2)
            self.assertEqual(result.status, "FAIL")
            self.assertIn("TimeoutExpired", result.err_msg)
            self.assertTrue(cleaned.exists(), result.err_msg)

    def test_unresponsive_launcher_is_killed(self):
        # An ignored graceful shutdown must not make the suite hang forever.
        command = ["launcher"]
        proc = mock.MagicMock()
        proc.__enter__.return_value = proc
        proc.communicate.side_effect = [
            subprocess.TimeoutExpired(command, 2),
            subprocess.TimeoutExpired(command, 10),
            (None, ""),
        ]
        with mock.patch("testflo.test.subprocess.Popen", return_value=proc):
            result = self._run(command, timeout=2)
        self.assertEqual(result.status, "FAIL")
        self.assertIn("TimeoutExpired", result.err_msg)
        proc.terminate.assert_called_once_with()
        proc.kill.assert_called_once_with()
        self.assertEqual(
            proc.communicate.call_args_list,
            [mock.call(timeout=2), mock.call(timeout=10), mock.call()],
        )
