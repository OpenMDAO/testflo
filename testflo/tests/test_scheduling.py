"""Scope affinity, isolated discovery, and per-test process reservations."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest


_HEADER = """
import json
import os
import time
import unittest
from pathlib import Path

LOG = Path(os.environ['TESTFLO_SCHEDULING_LOG'])

def record(kind, **values):
    with LOG.open('a') as stream:
        stream.write(json.dumps(dict(kind=kind, pid=os.getpid(), **values)) + '\\n')

record('import')

class _Mark:
    name = 'multiprocessing'
    kwargs = {}
    def __init__(self, cost):
        self.args = (cost,)
"""


class TestScopeScheduling(unittest.TestCase):
    def _run(self, source, *args, report=False, cores=2, memory_limit=None):
        root = str(Path(__file__).resolve().parents[2])
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            test_path = directory / "test_scope_case.py"
            test_path.write_text(textwrap.dedent(_HEADER) + textwrap.dedent(source))
            log = directory / "events.jsonl"
            controller = directory / "controller.pid"
            env = dict(
                os.environ,
                TESTFLO_SCHEDULING_LOG=str(log),
                PYTHONPATH=root + os.pathsep + os.environ.get("PYTHONPATH", ""),
            )
            # Record the controller PID without importing the generated test module.
            memory_patch = (
                ", patch('testflo.runner._worker_memory_limit', "
                f"return_value={memory_limit})"
                if memory_limit is not None else ""
            )
            launcher = (
                "import os, sys\nfrom pathlib import Path\n"
                "from unittest.mock import patch\nfrom testflo.main import main\n"
                "Path(sys.argv[1]).write_text(str(os.getpid()))\n"
                f"with patch('testflo.runner.available_cores', return_value={cores}){memory_patch}:\n"
                "    raise SystemExit(main(sys.argv[2:]))\n"
            )
            # Use a real console-style file as argv[0], including the main
            # guard needed by multiprocessing spawn. A -c launcher conceals
            # libraries that re-execute the test runner with runpy.run_path.
            launcher_path = directory / "testflo"
            launcher_path.write_text(
                'if __name__ == "__main__":\n' + textwrap.indent(launcher, "    ")
            )
            result = subprocess.run(
                [
                    sys.executable,
                    str(launcher_path),
                    str(controller),
                    "-n",
                    "2",
                    *([] if report else ["--noreport"]),
                    str(test_path),
                    *args,
                ],
                env=env,
                cwd=directory,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                timeout=20,
            )
            events = [json.loads(line) for line in log.read_text().splitlines()]
            return result, events, int(controller.read_text())

    def test_class_affinity_and_discovery_imports(self):
        result, events, controller = self._run("""
            class TestA(unittest.TestCase):
                def test_a(self):
                    record('test', scope='A')
                def test_b(self):
                    record('test', scope='A')

            class TestB(unittest.TestCase):
                def test_a(self):
                    record('test', scope='B')
                def test_b(self):
                    record('test', scope='B')

            def test_function_a():
                record('test', scope='functions')
            def test_function_b():
                record('test', scope='functions')
        """)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertNotIn(
            controller, {e["pid"] for e in events if e["kind"] == "import"}
        )
        scopes = {}
        for event in events:
            if event["kind"] == "test":
                scopes.setdefault(event["scope"], []).append(event["pid"])
        self.assertEqual(set(scopes), {"A", "B", "functions"})
        for pids in scopes.values():
            self.assertEqual(len(pids), 2)
            self.assertEqual(len(set(pids)), 1)

    def test_parametrized_tests_are_skipped_before_fixtures_and_mpi(self):
        # Use pytest's marker metadata without requiring pytest in this suite.
        source = """
            from types import SimpleNamespace

            def parametrize(*args):
                def decorate(obj):
                    marker = SimpleNamespace(name='parametrize', args=args, kwargs={})
                    obj.pytestmark = [*getattr(obj, 'pytestmark', []), marker]
                    return obj
                return decorate

            def forbidden():
                record('unexpected')
                raise AssertionError('parametrized test or fixture executed')

            @parametrize('workers', [2, 4])
            def test_required(workers):
                forbidden()

            @parametrize('workers', [2, 4])
            def test_default(workers=2):
                forbidden()

            @parametrize('workers', [2, 4])
            @parametrize('mode', ['a', 'b'])
            def test_stacked(workers, mode):
                forbidden()

            @parametrize('workers', [2, 4])
            def test_mpi_and_parametrize(workers):
                forbidden()
            test_mpi_and_parametrize.pytestmark.extend([
                SimpleNamespace(name='mpi', args=([2, 4],), kwargs={}),
                _Mark(3),
            ])

            class TestMethod(unittest.TestCase):
                @classmethod
                def setUpClass(cls):
                    forbidden()
                @parametrize('workers', [2, 4])
                def test_method(self, workers):
                    forbidden()

            @parametrize('workers', [2, 4])
            class TestClass(unittest.TestCase):
                N_PROCS = 4
                @classmethod
                def setUpClass(cls):
                    forbidden()
                def test_class(self, workers):
                    forbidden()

            class TestInherited(TestClass):
                def test_inherited(self, workers=2):
                    forbidden()

            def test_normal():
                record('test')
            test_normal.pytestmark = [SimpleNamespace(name='slow', args=(), kwargs={})]
        """
        for module_mark in (False, True):
            for workers in (1, 2):
                with self.subTest(module_mark=module_mark, workers=workers):
                    suffix = (
                        "\npytestmark = [SimpleNamespace(name='parametrize', "
                        "args=('workers', [2, 4]), kwargs={})]\n"
                        if module_mark else ""
                    )
                    result, events, _ = self._run(
                        textwrap.dedent(source) + suffix,
                        f"-n{workers}", "-v", "--show_skipped", "--nompi",
                        report=True,
                    )
                    self.assertEqual(result.returncode, 0, result.stdout)
                    passed, skipped = (0, 9) if module_mark else (1, 8)
                    self.assertIn(f'Passed:  {passed}', result.stdout)
                    self.assertIn(f'Skipped: {skipped}', result.stdout)
                    self.assertIn('Failed:  0', result.stdout)
                    self.assertIn('Ran 9 tests', result.stdout)
                    self.assertEqual(result.stdout.count(
                        'pytest.mark.parametrize is not supported by testflo; '
                        'run this test with pytest.'
                    ), skipped, result.stdout)
                    self.assertNotIn('[nprocs=', result.stdout)
                    self.assertEqual(
                        [e['kind'] for e in events if e['kind'] != 'import'],
                        [] if module_mark else ['test'],
                    )

    def test_launcher_reentry_does_not_start_another_suite(self):
        source = """
            import runpy
            import subprocess
            import sys

            class TestReentry(unittest.TestCase):
                def test_reentry(self):
                    # If the guard regresses, fail the nested run immediately
                    # rather than allowing this regression test to recurse.
                    self.assertNotIn('TESTFLO_REENTRY_PROBE', os.environ)
                    os.environ['TESTFLO_REENTRY_PROBE'] = '1'
                    try:
                        with self.assertRaisesRegex(RuntimeError, 'while executing test'):
                            runpy.run_path(sys.argv[0], run_name='__main__')
                    finally:
                        os.environ.pop('TESTFLO_REENTRY_PROBE', None)
                    record('test')
                    # Inherited TESTFLO_SPEC must not prohibit a fresh runner.
                    child = subprocess.run(
                        [sys.executable, '-m', 'testflo', '--version'],
                        capture_output=True, text=True, timeout=5,
                    )
                    self.assertEqual(child.returncode, 0, child.stderr)
                    self.assertIn('testflo version', child.stdout)
        """
        for args in (("-n1",), ("-n2",)):
            with self.subTest(args=args):
                result, events, _ = self._run(source, *args)
                self.assertEqual(result.returncode, 0, result.stdout)
                self.assertEqual(len([e for e in events if e['kind'] == 'test']), 1)
                self.assertEqual(result.stdout.count('Ran 1 test using'), 1)

    def test_nicegui_test_mode_is_scoped_and_does_not_set_pytest_environment(self):
        # Model NiceGUI's optional test-mode boundary without requiring NiceGUI
        # as a dependency of testflo's own suite. Real UI coverage lives in OM4.
        source = """
            import atexit
            import sys
            from types import ModuleType

            helpers = ModuleType('nicegui.helpers')
            helpers.is_pytest = lambda: False
            original = helpers.is_pytest
            sys.modules['nicegui.helpers'] = helpers
            pytest_test = os.environ.get('PYTEST_CURRENT_TEST')

            @atexit.register
            def record_restoration():
                record('restored', value=helpers.is_pytest is original)

            class TestSimulation(unittest.TestCase):
                def test_mode(self):
                    self.assertTrue(helpers.is_pytest(), 'simulation entered script mode')
                    self.assertEqual(os.environ.get('PYTEST_CURRENT_TEST'), pytest_test)
                    record('test')
        """
        for args in (("-n1",), ("-n2",)):
            with self.subTest(args=args):
                result, events, _ = self._run(source, *args)
                self.assertEqual(result.returncode, 0, result.stdout)
                restored = [e['value'] for e in events if e['kind'] == 'restored']
                self.assertTrue(restored)
                self.assertTrue(all(restored), events)

    def test_large_cycles_released_between_tests(self):
        source = """
            import gc
            import weakref

            REFS = []

            class TestCycles(unittest.TestCase):
                @classmethod
                def setUpClass(cls):
                    gc.disable()
                @classmethod
                def tearDownClass(cls):
                    gc.enable()
                def test_a_allocate(self):
                    self.payload = bytearray(b'x') * (80 * 1024**2)
                    self.cycle = self
                    REFS.append(weakref.ref(self))
                def test_b_released(self):
                    self.assertIsNone(REFS[0](), 'completed TestCase retained its buffer')
        """
        for args in ((), ("-n1",)):
            with self.subTest(args=args):
                result, _, _ = self._run(source, *args)
                self.assertEqual(result.returncode, 0, result.stdout)

    def test_memory_recycling_preserves_fixture_scopes(self):
        source = """
            class _Fixture:
                @classmethod
                def setUpClass(cls):
                    cls.count = 0
                    record('setup', scope=cls.__name__)
                @classmethod
                def tearDownClass(cls):
                    record('teardown', scope=cls.__name__, count=cls.count)
                def test_a(self):
                    type(self).count += 1
                    record('test', scope=type(self).__name__)
                def test_b(self):
                    type(self).count += 1
                    record('test', scope=type(self).__name__)

            class TestA(_Fixture, unittest.TestCase):
                pass
            class TestB(_Fixture, unittest.TestCase):
                pass
            class TestC(_Fixture, unittest.TestCase):
                pass
        """
        result, events, _ = self._run(source, memory_limit=1)
        self.assertEqual(result.returncode, 0, result.stdout)
        tests = [e for e in events if e['kind'] == 'test']
        self.assertEqual(len({e['pid'] for e in tests}), 3)
        for scope in ('TestA', 'TestB', 'TestC'):
            scoped = [e for e in events if e.get('scope') == scope]
            self.assertEqual(len({e['pid'] for e in scoped}), 1)
            self.assertEqual([e['kind'] for e in scoped],
                             ['setup', 'test', 'test', 'teardown'])
            self.assertEqual(scoped[-1]['count'], 2)

        # A module fixture is one indivisible scope, even across classes.
        source += """
            def setUpModule():
                record('module_setup')
            def tearDownModule():
                record('module_teardown')
        """
        result, events, _ = self._run(source, memory_limit=1)
        self.assertEqual(result.returncode, 0, result.stdout)
        tests = [e for e in events if e['kind'] == 'test']
        self.assertEqual(len({e['pid'] for e in tests}), 1)
        self.assertEqual(events[-1]['kind'], 'module_teardown')

    def test_depleted_worker_exits_before_final_scope_finishes(self):
        result, _, _ = self._run("""
            import atexit

            def on_exit():
                marker = LOG.with_suffix('.peer')
                if marker.exists() and marker.read_text() == str(os.getpid()):
                    LOG.with_suffix('.released').touch()
            atexit.register(on_exit)

            class TestLong(unittest.TestCase):
                def test_a(self):
                    deadline = time.monotonic() + 3
                    while not LOG.with_suffix('.released').exists():
                        if time.monotonic() > deadline:
                            self.fail('depleted worker stayed resident during final scope')
                        time.sleep(0.01)
                def test_b(self):
                    pass
                def test_c(self):
                    pass

            class TestShort(unittest.TestCase):
                def test_a(self):
                    LOG.with_suffix('.peer').write_text(str(os.getpid()))
                def test_b(self):
                    pass
        """)
        self.assertEqual(result.returncode, 0, result.stdout)

    def test_module_affinity(self):
        result, events, _ = self._run(
            """
            class TestA(unittest.TestCase):
                def test_a(self):
                    record('test')
            class TestB(unittest.TestCase):
                def test_b(self):
                    record('test')
            def test_function():
                record('test')
        """,
            "--group-by=module",
        )
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(len({e["pid"] for e in events if e["kind"] == "test"}), 1)

    def test_larger_scopes_start_early(self):
        result, _, _ = self._run("""
            class TestLongSerial(unittest.TestCase):
                def test_a(self):
                    LOG.with_suffix('.ready').touch()
                def test_b(self):
                    pass
                def test_c(self):
                    pass

            class TestWide(unittest.TestCase):
                pytestmark = [_Mark(2)]
                def test_a(self):
                    self.assertTrue(LOG.with_suffix('.ready').exists(),
                                    'wide single-test scope ran before larger scope')
        """)
        self.assertEqual(result.returncode, 0, result.stdout)

    def test_unassigned_small_scope_fills_free_slots(self):
        source = """
            def _wide(self):
                deadline = time.monotonic() + 3
                while not LOG.with_suffix('.ready').exists():
                    if time.monotonic() > deadline:
                        self.fail('all workers occupied by waiting wide scopes')
                    time.sleep(0.01)
        """
        source = textwrap.dedent(source)
        for index in range(4):
            source += (
                f"\nclass TestWide{index}(unittest.TestCase):\n"
                "    pytestmark = [_Mark(3)]\n"
                "    test_a = _wide\n"
                "    test_b = _wide\n"
            )
        source += textwrap.dedent("""
            class TestSmall(unittest.TestCase):
                def test_a(self):
                    LOG.with_suffix('.ready').touch()
                def test_b(self):
                    pass
        """)
        result, _, _ = self._run(source, "-n4", cores=4)
        self.assertEqual(result.returncode, 0, result.stdout)

    def test_results_reported_before_scope_finishes(self):
        result, _, _ = self._run(
            """
            class TestA(unittest.TestCase):
                def test_a(self):
                    pass
                def test_b(self):
                    report = Path('testflo_report.out').read_text()
                    self.assertIn('TestA.test_a ... OK', report,
                                  'first result buffered until class finished')
            """,
            report=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout)

    def test_one_bypass_then_oldest_request_gets_priority(self):
        result, _, _ = self._run(
            """
            class TestA(unittest.TestCase):
                pytestmark = [_Mark(3)]
                def test_a(self):
                    deadline = time.monotonic() + 3
                    while not LOG.with_suffix('.ready').exists():
                        if time.monotonic() > deadline:
                            self.fail('free slots were not backfilled')
                        time.sleep(0.01)
                    LOG.with_suffix('.end').touch()
                def test_b(self):
                    pass

            class TestB(unittest.TestCase):
                pytestmark = [_Mark(4)]
                def test_a(self):
                    pass

            class TestC(unittest.TestCase):
                def test_a(self):
                    LOG.with_suffix('.ready').touch()
                    deadline = time.monotonic() + 3
                    while not LOG.with_suffix('.end').exists():
                        if time.monotonic() > deadline:
                            self.fail('first test did not finish')
                        time.sleep(0.01)

            class TestD(unittest.TestCase):
                def test_a(self):
                    self.assertTrue(LOG.with_suffix('.end').exists(),
                                    'oldest request was bypassed twice')
        """,
            "-n4",
            cores=6,
        )
        self.assertEqual(result.returncode, 0, result.stdout)

    def test_group_reserves_each_test_and_keeps_fixtures(self):
        result, events, _ = self._run("""
            class TestA(unittest.TestCase):
                @classmethod
                def setUpClass(cls):
                    cls.count = 0
                    record('setup')

                @classmethod
                def tearDownClass(cls):
                    record('teardown', count=cls.count)

                def test_a_serial(self):
                    type(self).count += 1
                    record('start', cost=1)
                    deadline = time.monotonic() + 3
                    while not LOG.with_suffix('.ready').exists():
                        if time.monotonic() > deadline:
                            self.fail('serial test reserved the whole class budget')
                        time.sleep(0.01)
                    record('end', cost=1)

                def test_b_wide(self):
                    type(self).count += 1
                    record('start', cost=2)
                    time.sleep(0.03)
                    record('end', cost=2)

            TestA.test_b_wide.pytestmark = [_Mark(2)]

            class TestB(unittest.TestCase):
                def test_serial(self):
                    record('start', cost=1)
                    LOG.with_suffix('.ready').touch()
                    time.sleep(0.03)
                    record('end', cost=1)
        """)
        self.assertEqual(result.returncode, 0, result.stdout)
        held = 0
        peak = 0
        for event in events:
            if event["kind"] == "start":
                held += event["cost"]
                peak = max(peak, held)
            elif event["kind"] == "end":
                held -= event["cost"]
            self.assertLessEqual(held, 2)
            self.assertGreaterEqual(held, 0)
        self.assertEqual((held, peak), (0, 2))
        self.assertEqual(len([e for e in events if e["kind"] == "setup"]), 1)
        teardown = [e for e in events if e["kind"] == "teardown"]
        self.assertEqual([e["count"] for e in teardown], [2])

    def test_failed_test_releases_reservation(self):
        source = """
            class TestA(unittest.TestCase):
                def test_failure(self):
                    self.fail('intentional failure')
                def test_next(self):
                    record('next')
            TestA.test_failure.pytestmark = [_Mark(2)]

            class TestB(unittest.TestCase):
                def test_other_scope(self):
                    record('other')
            TestB.test_other_scope.pytestmark = [_Mark(2)]
        """
        result, events, _ = self._run(source, memory_limit=1)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("Passed:  2", result.stdout)
        self.assertIn("Failed:  1", result.stdout)
        self.assertEqual({e["kind"] for e in events} - {"import"}, {"next", "other"})
        result, events, _ = self._run(source, "-x", memory_limit=1)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("Passed:  1", result.stdout)
        self.assertEqual({e["kind"] for e in events} - {"import"}, {"next"})

    def test_worker_crash_does_not_leave_budget_waiters_hung(self):
        result, _, _ = self._run("""
            class TestA(unittest.TestCase):
                def test_crash(self):
                    os._exit(7)
            TestA.test_crash.pytestmark = [_Mark(2)]

            class TestB(unittest.TestCase):
                def test_waiter(self):
                    record('other')
            TestB.test_waiter.pytestmark = [_Mark(2)]
        """)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("exited unexpectedly (code 7)", result.stdout)
