"""Early Test.run() failures must keep the original traceback."""

import sys
import tempfile
import uuid
from pathlib import Path
import unittest
from unittest.mock import patch

from testflo import test as testflo_test
from testflo.util import _get_parser


_SOURCE = """\
import unittest
body_executed = False
class TestExample(unittest.TestCase):
    def test_ok(self):
        global body_executed
        body_executed = True
"""


class TestEarlyRunFailure(unittest.TestCase):
    def _descriptor(self, directory):
        path = Path(directory) / f"test_early_failure_{uuid.uuid4().hex}.py"
        path.write_text(_SOURCE)
        options = _get_parser().parse_args(["-n", "1", "--nompi", "--noreport"])
        test = testflo_test.Test(f"{path}:TestExample.test_ok", options)
        self.assertIsNone(test.status, test.err_msg)
        return test, sys.modules[test.modpath]

    def _assert_original_failure(self, test, module, needle):
        result = test.run()
        self.assertIs(result, test)
        self.assertEqual(test.status, "FAIL")
        self.assertIn(needle, test.err_msg)
        self.assertNotIn("UnboundLocalError", test.err_msg)
        self.assertNotIn("local variable 'subs'", test.err_msg)
        self.assertFalse(module.body_executed)

    def test_import_failure_during_run_keeps_original_traceback(self):
        with tempfile.TemporaryDirectory() as directory:
            test, module = self._descriptor(directory)
            injected = ImportError("ORIGINAL_IMPORT_FAILURE")
            with patch.object(testflo_test, "get_module", side_effect=injected):
                self._assert_original_failure(test, module, "ORIGINAL_IMPORT_FAILURE")
            self.assertIn("ImportError", test.err_msg)

    def test_testcase_constructor_failure_keeps_original_traceback(self):
        with tempfile.TemporaryDirectory() as directory:
            test, module = self._descriptor(directory)
            injected = RuntimeError("ORIGINAL_CONSTRUCTOR_FAILURE")
            with patch.object(module.TestExample, "__init__", side_effect=injected):
                self._assert_original_failure(
                    test, module, "ORIGINAL_CONSTRUCTOR_FAILURE"
                )
            self.assertIn("RuntimeError", test.err_msg)
