"""Process budget: marks, N_PROCS, and how many tests run at once."""

import os
import subprocess
import sys
import textwrap
import unittest
import uuid
from types import SimpleNamespace
from unittest import mock

from testflo.discover import TestDiscoverer
from testflo.procs import (
    ProcMarkerError,
    annotated_spec,
    available_cores,
    first_startable,
    job_cost,
    parallel_cost,
    parse_mpi_marker,
    parse_mp_marker,
    proc_cost_for_test,
    have_mpi4py,
)


class _Mark(object):
    def __init__(self, name, *args, **kwargs):
        self.name = name
        self.args = args
        self.kwargs = kwargs


def _options(**kw):
    opts = {"nompi": False}
    opts.update(kw)
    return SimpleNamespace(**opts)


def _write(directory, name, source):
    path = os.path.join(directory, name)
    with open(path, "w") as f:
        f.write(textwrap.dedent(source))
    return path


def _collect(path, nompi=False):
    found = []
    discoverer = TestDiscoverer(_options(nompi=nompi, group_by="test"))
    for item in discoverer.get_iter([path]):
        if isinstance(item, (list, tuple)):
            found.append(list(item))
        else:
            found.append(item)
    return found


def _by_func(tests, funcname):
    matches = []
    for test in tests:
        if isinstance(test, list):
            continue
        spec = test.spec
        tail = spec.split(":")[-1]
        name = tail.split(".")[-1]
        name = name.split("[")[0]
        if name == funcname:
            matches.append(test)
    return matches


class TestMarkerParsing(unittest.TestCase):
    def test_mpi_and_multiprocessing_markers(self):
        self.assertEqual(parse_mpi_marker(_Mark("mpi")), (2,))
        self.assertEqual(parse_mpi_marker(_Mark("mpi", 4)), (4,))
        self.assertEqual(parse_mpi_marker(_Mark("mpi", nprocs=5)), (5,))
        self.assertEqual(parse_mpi_marker(_Mark("mpi", [2, 4])), (2, 4))
        self.assertEqual(parse_mpi_marker(_Mark("mpi", nprocs=[1, 3])), (1, 3))
        self.assertEqual(parse_mp_marker(_Mark("multiprocessing", 3)), 3)

        for mark in (
            _Mark("mpi", -1),
            _Mark("mpi", True),
            _Mark("mpi", 1, 2),
            _Mark("mpi", nprocs=1, ranks=2),
            _Mark("multiprocessing"),
            _Mark("multiprocessing", 0),
            _Mark("multiprocessing", nprocs=2),
        ):
            with self.assertRaises(ProcMarkerError):
                if mark.name == "mpi":
                    parse_mpi_marker(mark)
                else:
                    parse_mp_marker(mark)

    def test_parallel_cost(self):
        # ranks * pool when MPI is actually launched; pool only when it is not
        self.assertEqual(parallel_cost(4, 1, True), 4)
        self.assertEqual(parallel_cost(4, 3, True), 12)
        self.assertEqual(parallel_cost(4, 0, True), 4)
        self.assertEqual(parallel_cost(4, 3, False), 3)
        self.assertEqual(parallel_cost(0, 0, False), 1)
        self.assertEqual(parallel_cost(0, 5, False), 5)

        class T(object):
            def __init__(self, cost):
                self.proc_cost = cost

            def __iter__(self):
                yield self

        self.assertEqual(job_cost(T(1)), 1)
        # a fixture group runs sequentially, so it reserves its peak
        self.assertEqual(job_cost([T(1), T(4), T(2)]), 4)


class TestScheduler(unittest.TestCase):
    def test_available_cores_respects_affinity_and_fallbacks(self):
        with mock.patch(
            "testflo.procs.os.sched_getaffinity", create=True, return_value={2, 3}
        ):
            self.assertEqual(available_cores(), 2)
        with mock.patch(
            "testflo.procs.os.sched_getaffinity", create=True, side_effect=OSError
        ):
            with mock.patch(
                "testflo.procs.os.process_cpu_count", create=True, return_value=3
            ):
                self.assertEqual(available_cores(), 3)
            with mock.patch(
                "testflo.procs.os.process_cpu_count", create=True, return_value=None
            ):
                self.assertEqual(available_cores(), 1)

    def test_oversized_job_runs_alone_and_small_jobs_pack(self):
        # nothing running: a 4-proc test starts even though the budget is 2
        self.assertEqual(first_startable([4, 1], 0, 2), 0)
        # something already running: the 4-proc test waits, and so does
        # everything behind it, so small tests cannot crowd it out
        self.assertIsNone(first_startable([4, 1], 1, 2))
        # the oldest job still fits, so it starts ahead of later ones
        self.assertEqual(first_startable([5, 1], 2, 8), 0)
        # oldest needs 5, 4 are in use: a later 1-proc test would steal the
        # room the oldest job is waiting for
        self.assertIsNone(first_startable([5, 1], 4, 8))
        self.assertEqual(first_startable([1], 1, 2), 0)
        self.assertIsNone(first_startable([], 0, 2))

        # 4 serial tests and one 4-proc test, budget of 2.
        # The trace is the set of costs in flight after every start.
        history = _simulate([1, 1, 1, 1, 4], 2)
        self.assertTrue(any(sorted(active) == [1, 1] for active in history))
        self.assertIn([4], history)
        for active in history:
            if any(cost > 2 for cost in active):
                self.assertEqual(active, [4])
            else:
                self.assertLessEqual(sum(active), 2)

    def test_two_wide_tests_do_not_stack(self):
        # budget 8, each test wants 4: two at a time, never three
        history = _simulate([4, 4, 4, 4], 8)
        self.assertTrue(any(sorted(active) == [4, 4] for active in history))
        for active in history:
            self.assertLessEqual(sum(active), 8)
            self.assertLessEqual(len(active), 2)


def _simulate(costs, budget):
    """Replay the runner's fill loop. Each job finishes before the next wave.

    Returns the lists of in-flight costs after every job start.
    """
    incoming = iter(costs)
    pending = []
    running = []
    history = []

    def fill():
        while len(running) < budget and sum(running) < budget:
            choice = first_startable(pending, sum(running), budget)
            if choice is None:
                # The oldest waiting job blocks everything behind it, so
                # reading further ahead cannot start anything.
                if pending:
                    return
                try:
                    pending.append(next(incoming))
                except StopIteration:
                    return
                continue
            running.append(pending.pop(choice))
            history.append(list(running))

    fill()
    guard = 0
    while running or pending:
        guard += 1
        if guard > 10000:
            raise AssertionError(f"scheduler did not finish: {running} {pending}")
        if not running:
            fill()
            if not running:
                break
            continue
        running.pop(0)
        fill()
    return history


class TestDiscovery(unittest.TestCase):
    def setUp(self):
        import tempfile

        self._tmp = tempfile.TemporaryDirectory()
        self.directory = self._tmp.name
        self.token = uuid.uuid4().hex

    def tearDown(self):
        self._tmp.cleanup()

    def test_runner_support_module_is_not_collected(self):
        """Directory discovery must not treat runner helpers as tests."""
        self.assertEqual(_collect("testflo.test", nompi=True), [])

    def test_nprocs_marks_and_groups(self):
        mark_path = _write(
            self.directory,
            f"test_marks_{self.token}.py",
            """
            class _Mark(object):
                def __init__(self, name, *args, **kwargs):
                    self.name = name
                    self.args = args
                    self.kwargs = kwargs

            import unittest

            class TestRanks(unittest.TestCase):
                N_PROCS = 4
                def test_from_nprocs(self):
                    pass

            class TestMarked(unittest.TestCase):
                N_PROCS = 2
                def test_mark_wins(self):
                    pass
                def test_nprocs_and_pool(self):
                    pass

            TestMarked.test_mark_wins.pytestmark = [_Mark("mpi", 8)]
            TestMarked.test_nprocs_and_pool.pytestmark = [_Mark("multiprocessing", 3)]

            class TestPool(unittest.TestCase):
                def test_pool(self):
                    pass
            TestPool.pytestmark = [_Mark("multiprocessing", 3)]

            class TestClassMark(unittest.TestCase):
                N_PROCS = 2
                def test_class_mark(self):
                    pass
            TestClassMark.pytestmark = [_Mark("mpi", 6)]

            def test_bare():
                pass
            test_bare.pytestmark = [_Mark("mpi")]

            def test_kw():
                pass
            test_kw.pytestmark = [_Mark("mpi", nprocs=5)]

            def test_both():
                pass
            test_both.pytestmark = [_Mark("mpi", 2), _Mark("multiprocessing", 3)]

            def test_sizes():
                pass
            test_sizes.pytestmark = [_Mark("mpi", [2, 4])]

            def test_bad():
                pass
            test_bad.pytestmark = [_Mark("multiprocessing")]
        """,
        )

        tests = [t for t in _collect(mark_path) if not isinstance(t, list)]
        launch = have_mpi4py()

        ranks = _by_func(tests, "test_from_nprocs")[0]
        self.assertEqual(ranks.nprocs, 4)
        self.assertEqual(ranks.mp_procs, 0)
        self.assertEqual(ranks.proc_cost, 4 if launch else 1)
        self.assertIn("mpi, nprocs=4", annotated_spec(ranks))

        marked = _by_func(tests, "test_mark_wins")[0]
        self.assertEqual(marked.nprocs, 8)

        pool = _by_func(tests, "test_pool")[0]
        self.assertEqual(pool.nprocs, 0)
        self.assertEqual(pool.mp_procs, 3)
        self.assertEqual(pool.proc_cost, 3)

        # class N_PROCS and a multiprocessing mark combine: each rank has a pool
        mixed = _by_func(tests, "test_nprocs_and_pool")[0]
        self.assertEqual(mixed.nprocs, 2)
        self.assertEqual(mixed.mp_procs, 3)
        self.assertEqual(mixed.proc_cost, 6 if launch else 3)

        class_mark = _by_func(tests, "test_class_mark")[0]
        self.assertEqual(class_mark.nprocs, 6)

        self.assertEqual(_by_func(tests, "test_bare")[0].nprocs, 2)
        self.assertEqual(_by_func(tests, "test_kw")[0].nprocs, 5)

        both = _by_func(tests, "test_both")[0]
        self.assertEqual(both.nprocs, 2)
        self.assertEqual(both.mp_procs, 3)
        self.assertEqual(both.proc_cost, 6 if launch else 3)

        sizes = sorted(_by_func(tests, "test_sizes"), key=lambda t: t.nprocs)
        self.assertEqual([t.nprocs for t in sizes], [2, 4])
        self.assertTrue(all(t._mpi_sizes is None for t in sizes))
        self.assertTrue(sizes[0].spec.endswith("[nprocs=2]"))
        self.assertTrue(sizes[1].spec.endswith("[nprocs=4]"))

        bad = _by_func(tests, "test_bad")[0]
        self.assertEqual(bad.status, "FAIL")
        self.assertIn("multiprocessing", bad.err_msg)

        # --nompi runs the MPI test in this process, so only its own pool counts
        nompi_tests = _collect(mark_path, nompi=True)
        both_nompi = _by_func(nompi_tests, "test_both")[0]
        self.assertEqual(both_nompi.proc_cost, 3)
        self.assertEqual(proc_cost_for_test(both_nompi), 3)

    def test_base_class_mark_wins_like_pytest(self):
        # pytest stores base-class marks before subclass marks and
        # get_closest_marker returns the first one. Match that.
        path = _write(
            self.directory,
            f"test_inherit_{self.token}.py",
            """
            class _Mark(object):
                def __init__(self, name, *args, **kwargs):
                    self.name = name
                    self.args = args
                    self.kwargs = kwargs

            import unittest

            class TestBase(unittest.TestCase):
                def test_base(self):
                    pass
            TestBase.pytestmark = [_Mark("mpi", 2)]

            class TestSub(TestBase):
                def test_sub(self):
                    pass
                def test_method(self):
                    pass
            TestSub.pytestmark = [_Mark("mpi", 5)]
            TestSub.test_method.pytestmark = [_Mark("mpi", 7)]
        """,
        )
        tests = _collect(path)
        self.assertEqual(_by_func(tests, "test_sub")[0].nprocs, 2)
        self.assertEqual(_by_func(tests, "test_method")[0].nprocs, 7)

    def test_module_mark_and_fixture_group_cost(self):
        mod_path = _write(
            self.directory,
            f"test_modmark_{self.token}.py",
            """
            class _Mark(object):
                def __init__(self, name, *args, **kwargs):
                    self.name = name
                    self.args = args
                    self.kwargs = kwargs

            pytestmark = [_Mark("multiprocessing", 4)]

            def test_mod():
                pass
        """,
        )
        mod_tests = _collect(mod_path)
        mod_test = _by_func(mod_tests, "test_mod")[0]
        self.assertEqual(mod_test.mp_procs, 4)
        self.assertEqual(mod_test.proc_cost, 4)

        group_path = _write(
            self.directory,
            f"test_grouped_{self.token}.py",
            """
            class _Mark(object):
                def __init__(self, name, *args, **kwargs):
                    self.name = name
                    self.args = args
                    self.kwargs = kwargs

            import unittest

            class TestGrouped(unittest.TestCase):
                @classmethod
                def setUpClass(cls):
                    pass
                def test_small(self):
                    pass
                def test_big(self):
                    pass
            TestGrouped.test_small.pytestmark = [_Mark("multiprocessing", 2)]
            TestGrouped.test_big.pytestmark = [_Mark("multiprocessing", 5)]
        """,
        )
        items = _collect(group_path)
        groups = [item for item in items if isinstance(item, list)]
        self.assertEqual(len(groups), 1)
        self.assertEqual(sorted(t.mp_procs for t in groups[0]), [2, 5])
        self.assertEqual(job_cost(groups[0]), 5)


class TestRunnerBudget(unittest.TestCase):
    def test_concurrent_runner_honors_budget(self):
        # budget 2: a test that wants 3 processes runs by itself, and
        # single-process tests still share the two slots.
        self._run_budget(budget=2, big=3, n_serial=4, n_big=2, workers=2)

    def test_fewer_workers_can_use_all_available_cores(self):
        self._run_budget(budget=6, big=3, n_serial=4, n_big=2, workers=2)

    def test_default_workers_use_available_cores(self):
        self._run_budget(budget=2, big=3, n_serial=4, n_big=2)

    def test_explicit_workers_can_exceed_available_cores(self):
        self._run_budget(budget=2, big=4, n_serial=6, n_big=2, workers=3)

    def _run_budget(self, budget, big, n_serial, n_big, workers=None):
        import tempfile

        root = os.path.dirname(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        )
        with tempfile.TemporaryDirectory() as directory:
            log_path = os.path.join(directory, "budget.log")
            test_path = _write(
                directory,
                "test_budget_case.py",
                """
                import os
                import time

                LOG = os.environ["TESTFLO_BUDGET_LOG"]

                class _Mark(object):
                    def __init__(self, name, *args, **kwargs):
                        self.name = name
                        self.args = args
                        self.kwargs = kwargs

                def _log(cost, phase):
                    lock = LOG + ".lock"
                    while True:
                        try:
                            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                            os.close(fd)
                            break
                        except FileExistsError:
                            time.sleep(0.005)
                    try:
                        with open(LOG, "a") as handle:
                            handle.write(f"{cost} {phase}\\n")
                    finally:
                        os.remove(lock)

                def _work(cost):
                    _log(cost, "start")
                    time.sleep(0.3)
                    _log(cost, "end")
            """,
            )
            # append the actual tests so each one closes over its cost
            with open(test_path, "a") as handle:
                for i in range(n_serial):
                    handle.write(f"\ndef test_serial_{i}():\n    _work(1)\n")
                for i in range(n_big):
                    handle.write(
                        f"\ndef test_big_{i}():\n    _work({big})\n"
                        f"test_big_{i}.pytestmark = [_Mark('multiprocessing', {big})]\n"
                    )

            env = os.environ.copy()
            env["PYTHONPATH"] = root + os.pathsep + env.get("PYTHONPATH", "")
            env["TESTFLO_BUDGET_LOG"] = log_path
            launcher = (
                "import sys\nfrom unittest.mock import patch\n"
                "from testflo.main import main\n"
                f"with patch('testflo.main.available_cores', return_value={budget}), "
                f"patch('testflo.runner.available_cores', return_value={budget}), "
                "patch('testflo.main.read_config_file'):\n"
                "    raise SystemExit(main(sys.argv[1:]))\n"
            )
            command = [
                sys.executable,
                "-c",
                launcher,
                "--group-by=test",
                "--noreport",
                test_path,
            ]
            if workers is not None:
                command.extend(["-n", str(workers)])
            worker_count = workers if workers is not None else budget
            limit = max(budget, worker_count)
            proc = subprocess.run(
                command,
                cwd=directory,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                universal_newlines=True,
                timeout=20,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout)

            active = []
            peak_serial = 0
            saw_big_overlap = False
            big_starts = 0
            with open(log_path) as handle:
                for line in handle:
                    cost_s, phase = line.split()
                    cost = int(cost_s)
                    if phase == "start":
                        if cost == big:
                            big_starts += 1
                        if cost > limit:
                            self.assertEqual(
                                active,
                                [],
                                "oversized test started while other tests were running",
                            )
                        active.append(cost)
                    else:
                        active.remove(cost)
                    oversized = [c for c in active if c > limit]
                    if oversized:
                        self.assertEqual(active, oversized)
                        self.assertEqual(len(oversized), 1)
                    else:
                        self.assertLessEqual(sum(active), limit, active)
                    self.assertLessEqual(len(active), worker_count)
                    peak_serial = max(peak_serial, active.count(1))
                    saw_big_overlap |= active.count(big) >= 2
            self.assertEqual(active, [])
            self.assertEqual(big_starts, n_big)
            self.assertEqual(peak_serial, min(worker_count, n_serial))
            if limit >= 2 * big:
                self.assertTrue(
                    saw_big_overlap, "-n limited child processes instead of workers"
                )
