"""Exercise pytest outcomes through the installed runner and real decorators."""

import importlib.util
from pathlib import Path
import re
import shutil
import tempfile
from types import SimpleNamespace
import unittest

from testflo import mpirun
from testflo.procs import have_mpi4py
from testflo.tests import test_scheduling


@unittest.skipUnless(
    importlib.util.find_spec("pytest"),
    "install testflo[test] for pytest integration tests",
)
class TestPytestSupport(unittest.TestCase):
    def _run(self, source, *args, **kwargs):
        return test_scheduling.TestScopeScheduling._run(
            self, "import pytest\n" + source, "-v", *args, **kwargs
        )

    def _statuses(self, output):
        return dict(re.findall(r"test_scope_case.py:([^\s]+)\s+\.\.\. (\S+)", output))

    def test_skip_marks_conditions_and_scopes(self):
        source = """
ENABLED = True

def forbidden():
    record('unexpected')
    raise AssertionError('skipped body or fixture executed')

@pytest.mark.skip(reason='unconditional')
def test_skip(): forbidden()

@pytest.mark.skipif(True, reason='boolean')
def test_true(): forbidden()

@pytest.mark.skipif('ENABLED and sys.version_info.major == 3')
def test_string(): forbidden()

@pytest.mark.skipif(condition=True, reason='keyword condition')
def test_keyword(): forbidden()

@pytest.mark.skipif(False, True, reason='multiple conditions')
def test_multiple(): forbidden()

@pytest.mark.skipif(False, reason='inactive')
def test_false(): record('allowed')

@pytest.mark.skipif(False, reason='inactive outer')
@pytest.mark.skipif(True, reason='active inner')
def test_stacked(): forbidden()

@pytest.mark.skip('class reason')
class TestSkipped(unittest.TestCase):
    @classmethod
    def setUpClass(cls): forbidden()
    def test_case(self): forbidden()

class TestInherited(TestSkipped):
    @pytest.mark.skipif(False, reason='does not override inherited skip')
    def test_method(self): forbidden()

@pytest.mark.skipif(True, reason='class skipif')
class TestClassCondition(unittest.TestCase):
    @pytest.mark.skipif(False, reason='does not override class skipif')
    def test_method(self): forbidden()
"""
        for workers in (1, 2):
            for module_skip in (False, True):
                with self.subTest(workers=workers, module_skip=module_skip):
                    suffix = (
                        "\npytestmark = pytest.mark.skipif(True, reason='module condition')\n"
                        if module_skip
                        else ""
                    )
                    result, events, _ = self._run(
                        source + suffix, f"-n{workers}", "--nompi"
                    )
                    self.assertEqual(result.returncode, 0, result.stdout)
                    statuses = self._statuses(result.stdout)
                    self.assertEqual(len(statuses), 11, result.stdout)
                    for name, status in statuses.items():
                        self.assertEqual(
                            status,
                            "OK"
                            if name == "test_false" and not module_skip
                            else "SKIP",
                        )
                    self.assertEqual(
                        [e["kind"] for e in events if e["kind"] != "import"],
                        [] if module_skip else ["allowed"],
                    )

    def test_xfail_conditions_strictness_and_exception_filters(self):
        source = """
ACTIVE = True

@pytest.mark.xfail(reason='known')
def test_expected(): raise ValueError('known')

@pytest.mark.xfail(reason='fixed')
def test_pass(): pass

@pytest.mark.xfail(reason='fixed', strict=True)
def test_strict_pass(): pass

@pytest.mark.xfail(reason='matching', raises=ValueError)
def test_matching(): raise ValueError('matching')

@pytest.mark.xfail(reason='wrong type', raises=ValueError)
def test_mismatch(): raise TypeError('wrong type')

@pytest.mark.xfail(False, reason='inactive')
def test_inactive(): raise AssertionError('ordinary failure')

@pytest.mark.xfail('ACTIVE', reason='string')
def test_string(): raise AssertionError('expected')

@pytest.mark.xfail(condition=False, reason='inactive outer')
@pytest.mark.xfail(True, reason='active inner')
def test_stacked(): raise AssertionError('expected')

@pytest.mark.xfail(reason='not safe to run', run=False)
class TestNotRun(unittest.TestCase):
    @classmethod
    def setUpClass(cls): record('unexpected'); raise AssertionError()
    def test_case(self): record('unexpected'); raise AssertionError()

@pytest.mark.xfail(reason='class reason')
class TestMarked(unittest.TestCase):
    def test_fail(self): self.fail('expected')
    def test_pass(self): pass
    @pytest.mark.xfail(raises=ValueError, reason='wrong method exception')
    def test_mismatch(self): raise TypeError('wrong')

class TestSubtest(unittest.TestCase):
    @pytest.mark.xfail(raises=ValueError, reason='subtest exception')
    def test_subtest(self):
        with self.subTest(case=1): raise ValueError('expected')
"""
        expected = {
            "test_expected": "XFAIL",
            "test_pass": "XPASS",
            "test_strict_pass": "XPASS(strict)",
            "test_matching": "XFAIL",
            "test_mismatch": "FAIL",
            "test_inactive": "FAIL",
            "test_string": "XFAIL",
            "test_stacked": "XFAIL",
            "TestNotRun.test_case": "XFAIL",
            "TestMarked.test_fail": "XFAIL",
            "TestMarked.test_pass": "XPASS",
            "TestMarked.test_mismatch": "FAIL",
        }
        for workers in (1, 2):
            with self.subTest(workers=workers):
                result, events, _ = self._run(source, f"-n{workers}", "--nompi")
                self.assertEqual(result.returncode, 1, result.stdout)
                statuses = self._statuses(result.stdout)
                for name, status in expected.items():
                    self.assertEqual(statuses.get(name), status, result.stdout)
                self.assertIn("subtest exception", result.stdout)
                self.assertNotIn("unexpected", {e["kind"] for e in events})
                self.assertIn("Failed:  4", result.stdout)

    def test_runtime_skip_xfail_and_setup(self):
        source = """
def test_skip(): pytest.skip('runtime function skip')
def test_xfail(): pytest.xfail('runtime function xfail')
class TestMethods(unittest.TestCase):
    def test_skip(self): pytest.skip('runtime method skip')
    def test_xfail(self): pytest.xfail('runtime method xfail')
class TestSetupSkip(unittest.TestCase):
    @classmethod
    def setUpClass(cls): pytest.skip('setup skip')
    def test_body(self): record('unexpected')
class TestSetupXfail(unittest.TestCase):
    @classmethod
    def setUpClass(cls): pytest.xfail('setup xfail')
    def test_body(self): record('unexpected')
class TestCleanupSkip(unittest.TestCase):
    def test_fail(self): self.fail('body failure preserved')
    def tearDown(self): pytest.skip('cleanup skip must not hide failure')
class TestCleanupError(unittest.TestCase):
    def test_xfail(self): pytest.xfail('expected body failure')
    def tearDown(self): raise RuntimeError('unexpected cleanup failure')
@pytest.mark.xfail(raises=ValueError, reason='expected value error')
class TestMarkedCleanupError(unittest.TestCase):
    def test_xfail(self): pytest.xfail('expected body failure')
    def tearDown(self): raise TypeError('unexpected cleanup failure')
"""
        for workers in (1, 2):
            with self.subTest(workers=workers):
                result, events, _ = self._run(source, f"-n{workers}", "--nompi")
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertEqual(
                    self._statuses(result.stdout),
                    {
                        "test_skip": "SKIP",
                        "test_xfail": "XFAIL",
                        "TestMethods.test_skip": "SKIP",
                        "TestMethods.test_xfail": "XFAIL",
                        "TestSetupSkip.test_body": "SKIP",
                        "TestSetupXfail.test_body": "XFAIL",
                        "TestCleanupSkip.test_fail": "FAIL",
                        "TestCleanupError.test_xfail": "FAIL",
                        "TestMarkedCleanupError.test_xfail": "FAIL",
                    },
                    result.stdout,
                )
                self.assertNotIn("unexpected", {e["kind"] for e in events})

    def test_coroutines_skip_and_isolated_asyncio_runs(self):
        source = """
from functools import wraps

@pytest.mark.asyncio
async def test_marked(): record('unexpected')
async def test_plain(): record('unexpected')
async def test_async_generator():
    record('unexpected')
    yield 1

def wrapper(func):
    @wraps(func)
    def call(): return func()
    return call
@wrapper
async def test_wrapped(): record('unexpected')

def test_dynamic_awaitable():
    async def inner(): record('unexpected')
    return inner()

class TestPlain(unittest.TestCase):
    async def test_method(self): record('unexpected')

class TestIsolated(unittest.IsolatedAsyncioTestCase):
    async def test_runs(self): record('async_ran')
    @pytest.mark.xfail(reason='async expected failure')
    async def test_xfail(self): self.fail('expected')
"""
        for workers in (1, 2):
            with self.subTest(workers=workers):
                result, events, _ = self._run(source, f"-n{workers}", "--nompi")
                self.assertEqual(result.returncode, 0, result.stdout)
                statuses = self._statuses(result.stdout)
                self.assertEqual(statuses.pop("TestIsolated.test_runs"), "OK")
                self.assertEqual(statuses.pop("TestIsolated.test_xfail"), "XFAIL")
                self.assertEqual(set(statuses.values()), {"SKIP"}, result.stdout)
                self.assertEqual(len(statuses), 6, result.stdout)
                self.assertEqual(
                    [e["kind"] for e in events if e["kind"] != "import"], ["async_ran"]
                )
                self.assertNotIn("was never awaited", result.stdout)

    def test_failure_files_exit_codes_and_bad_conditions(self):
        source = """
@pytest.mark.xfail(reason='known')
def test_a_expected(): raise AssertionError()
@pytest.mark.xfail(reason='fixed')
def test_b_pass(): pass
@pytest.mark.xfail(reason='fixed', strict=True)
def test_c_strict(): pass
@pytest.mark.xfail(reason='wrong', raises=ValueError)
def test_d_mismatch(): raise TypeError()
@pytest.mark.skipif('unknown_name', reason='bad expression')
def test_e_bad_condition(): pass
@pytest.mark.skipif(True)
def test_f_missing_reason(): pass
"""
        for workers in (1, 2):
            with (
                self.subTest(workers=workers),
                tempfile.TemporaryDirectory() as directory,
            ):
                failures = Path(directory) / "failed.in"
                result, _, _ = self._run(
                    source, f"-n{workers}", "--nompi", "--fail", str(failures)
                )
                self.assertEqual(result.returncode, 1, result.stdout)
                names = {
                    line.split(":")[-1].strip()
                    for line in failures.read_text().splitlines()
                }
                self.assertEqual(
                    names,
                    {
                        "test_c_strict",
                        "test_d_mismatch",
                        "test_e_bad_condition",
                        "test_f_missing_reason",
                    },
                )
                self.assertIn(
                    "Error evaluating pytest.mark.skipif condition", result.stdout
                )
                self.assertIn("requires reason=", result.stdout)
        for source in [
            "@pytest.mark.xfail(reason='known')\ndef test_expected(): raise AssertionError()\ndef test_after(): record('after')\n",
            "@pytest.mark.xfail(reason='fixed')\ndef test_fixed(): pass\ndef test_after(): record('after')\n",
        ]:
            result, events, _ = self._run(source, "-n1", "--nompi", "-x")
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertIn("after", {e["kind"] for e in events})

    def test_mpi_rank_outcomes_preserve_unexpected_failures(self):
        def outcome(status, expected=False, label=None, memory=1):
            return SimpleNamespace(
                status=status,
                expected_fail=expected,
                pytest_outcome=label,
                memory_usage=memory,
            )

        xfail = outcome("FAIL", True, "XFAIL")
        mismatch = outcome("FAIL")
        selected = mpirun._combine_results([xfail, mismatch])
        self.assertIs(selected, mismatch)
        self.assertEqual(selected.memory_usage, 2)
        self.assertIs(
            mpirun._combine_results([outcome("OK", label="XPASS"), xfail]), xfail
        )
        # CI without MPI still covers aggregation; use real ranks when available.
        if not (have_mpi4py() and (shutil.which("mpirun") or shutil.which("mpiexec"))):
            return
        source = """
from mpi4py import MPI
@pytest.mark.mpi(2)
@pytest.mark.xfail(reason='expected on one rank')
def test_expected():
    if MPI.COMM_WORLD.rank == 1: raise ValueError('expected')
@pytest.mark.mpi(2)
@pytest.mark.xfail(reason='wrong type on rank one', raises=ValueError)
def test_mismatch():
    if MPI.COMM_WORLD.rank == 0: raise ValueError('expected')
    raise TypeError('unexpected')
@pytest.mark.mpi(2)
@pytest.mark.xfail(reason='strict pass on rank one', strict=True)
def test_strict():
    if MPI.COMM_WORLD.rank == 0: raise ValueError('expected')
"""
        result, _, _ = self._run(source, "-n1")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertEqual(
            self._statuses(result.stdout),
            {
                "test_expected": "XFAIL",
                "test_mismatch": "FAIL",
                "test_strict": "XPASS(strict)",
            },
            result.stdout,
        )
        self.assertIn("Failed:  2", result.stdout)
