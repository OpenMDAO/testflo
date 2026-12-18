"""
Methods and class for running tests.
"""

import gc
import sys
from collections import deque
import traceback
import multiprocessing
from queue import Empty

from testflo.cover import setup_coverage
from testflo.procs import available_cores, first_startable, job_cost
from testflo.util import get_memory_usage


def _worker_memory_limit(count):
    """Allow at most 1 GiB per worker, sharing a quarter of RAM when known."""
    try:
        import psutil
    except ImportError:
        return 1024.0
    return min(1024.0, psutil.virtual_memory().total / (4 * count * 1024**2))


class _MemoryMonitor:
    """Collect large cyclic allocations; retire caches only at scope boundaries."""

    def __init__(self, limit=None):
        self.limit = limit
        self.last_collected = get_memory_usage()

    def check(self, scope_end=False):
        memory = get_memory_usage()
        over_limit = scope_end and self.limit is not None and memory > self.limit
        if memory - self.last_collected >= 64.0 or over_limit:
            # Run outside Test.run(), after its TestCase, result, traceback, and
            # fixture locals have gone out of scope. Native buffers in reference
            # cycles need not trigger Python's allocation-count-based collector.
            gc.collect()
            self.last_collected = memory = get_memory_usage()
        return scope_end and self.limit is not None and memory > self.limit


def worker(test_queue, done_queue, subproc_queue, worker_id, options, memory_limit):
    """This is used by concurrent test processes. It takes a test off of
    the test_queue, runs it, then puts the result on the done_queue.

    The controller reserves a test's process cost before sending it here.
    Results are returned immediately, including within a fixture scope.
    """

    cov = setup_coverage(options)
    memory = _MemoryMonitor(memory_limit)

    try:
        for test, scope_end in iter(test_queue.get, "STOP"):
            try:
                result = test.run(subproc_queue, cov=cov)
            except:
                # Report unexpected errors so the controller can release the
                # reservation and continue the rest of this fixture scope.
                test.status = "FAIL"
                test.err_msg = traceback.format_exc()
                result = test
            retire = memory.check(scope_end)
            done_queue.put((worker_id, result, retire))
            if retire:
                return
    finally:
        if cov:
            cov.save()


class TestRunner(object):
    def __init__(self, options, subproc_queue, cov):
        self.stop = options.stop
        self.pre_announce = options.pre_announce
        self._queue = subproc_queue
        self.cov = cov

    def get_iter(self, input_iter):
        """Run tests serially."""

        memory = _MemoryMonitor()
        for tests in input_iter:
            stop = False
            for test in tests:
                if self.pre_announce:
                    print(f"    about to run {test.short_name()} ", end="")
                    sys.stdout.flush()
                result = test.run(self._queue, cov=self.cov)
                memory.check()
                yield result
                if self.stop:
                    if (result.status == "FAIL" and not result.expected_fail) or (
                        result.status == "OK" and result.expected_fail
                    ):
                        stop = True
                        break
            if stop:
                break


class ConcurrentTestRunner(TestRunner):
    """TestRunner that uses the multiprocessing package
    to execute tests concurrently.

    ``options.num_procs`` (``-n``) controls the number of runner workers.
    An automatic process limit uses the available cores, or the worker count
    if the user explicitly requests more workers than cores. Each test reserves
    ``proc_cost`` slots: 1 for an ordinary test,
    ``N_PROCS`` (or ``pytest.mark.mpi``) for an MPI test, ``M`` for
    ``pytest.mark.multiprocessing(M)``, and ``N * M`` when a test has both.
    The controller reserves each test's cost before dispatching it, considering
    both the next tests in active scopes and scopes still waiting for a worker.
    A test that by itself needs more than the budget runs with nothing else
    in flight, so the budget is exceeded only by that test.
    """

    def __init__(self, options, subproc_queue, cov):
        super(ConcurrentTestRunner, self).__init__(options, subproc_queue, cov)
        self.num_procs = options.num_procs
        self.proc_budget = max(available_cores(), self.num_procs)

        if self.num_procs > 1:
            self.get_iter = self.run_concurrent_tests

        self.options = options

    def _get_results(self):
        """Do not leave surviving workers blocked on a dead worker's reservation."""
        while True:
            try:
                return self.done_queue.get(timeout=0.2)
            except Empty:
                for proc in self.procs:
                    if proc is not None and proc.exitcode is not None:
                        raise RuntimeError(
                            f"testflo worker {proc.pid} exited unexpectedly (code {proc.exitcode})"
                        )

    def run_concurrent_tests(self, input_iter):
        """Run tests concurrently within the process budget."""

        # Discovery finishes (and its imports are released) before any test
        # workers start. Like xdist's loadscope scheduler, start larger scopes
        # early so one long class does not become a serial tail of the run.
        jobs = sorted(
            (list(job) for job in input_iter),
            key=lambda job: (len(job), job_cost(job)),
            reverse=True,
        )
        if not jobs:
            return
        ctx = multiprocessing.get_context("spawn")
        self.done_queue = ctx.Queue()
        count = min(self.num_procs, len(jobs))
        self.task_queues = [ctx.Queue() for _ in range(count)]
        memory_limit = _worker_memory_limit(count)

        def new_worker(worker_id):
            return ctx.Process(
                target=worker,
                args=(
                    self.task_queues[worker_id],
                    self.done_queue,
                    self._queue,
                    worker_id,
                    self.options,
                    memory_limit,
                ),
            )

        self.procs = [new_worker(i) for i in range(count)]
        # Entries are (worker_id, next_test, remaining_scope, cost). An unassigned
        # scope has no worker yet; once assigned it keeps that worker until its
        # last test, preserving imports, compilation caches, and fixtures.
        pending = []
        for job in jobs:
            remaining = deque(job)
            first = remaining.popleft()
            pending.append((None, first, remaining, job_cost(first)))
        scopes = {}
        idle = list(range(count))
        held = [0] * count
        oldest = None
        bypasses = 0
        completed = False

        def _stop_result(result):
            # run() returns a list when a test has subtests.
            if isinstance(result, (list, tuple)):
                return any(_stop_result(item) for item in result)
            return (result.status == "FAIL" and not result.expected_fail) or (
                result.status == "OK" and result.expected_fail
            )

        try:
            for proc in self.procs:
                proc.start()
            stop = False
            while pending or any(held):
                # Only dispatch tests that fit. In particular, do not occupy
                # every worker with a wide scope waiting for slots while a
                # smaller, unassigned scope could fill the unused capacity.
                while pending:
                    candidates = (
                        (index, entry)
                        for index, entry in enumerate(pending)
                        if entry[0] is not None or idle
                    )
                    candidate = next(candidates, None)
                    if candidate is None:
                        break
                    index, entry = candidate
                    head = entry[1]
                    if head is not oldest:
                        oldest, bypasses = head, 0
                    in_use = sum(held)
                    if first_startable([entry[3]], in_use, self.proc_budget) is None:
                        if bypasses or entry[3] > self.proc_budget:
                            break
                        candidate = next(
                            (
                                (index, entry)
                                for index, entry in candidates
                                if in_use + entry[3] <= self.proc_budget
                            ),
                            None,
                        )
                        if candidate is None:
                            break
                        index, entry = candidate
                        bypasses += 1
                    pending.pop(index)
                    worker_id, test, remaining, cost = entry
                    if worker_id is None:
                        worker_id = idle.pop(0)
                        scopes[worker_id] = remaining
                        if self.procs[worker_id] is None:
                            self.procs[worker_id] = new_worker(worker_id)
                            self.procs[worker_id].start()
                    held[worker_id] = cost
                    self.task_queues[worker_id].put((test, not remaining))

                if not any(held):
                    break
                worker_id, result, retire = self._get_results()
                held[worker_id] = 0
                remaining = scopes[worker_id]
                following = remaining.popleft() if remaining else None
                if following is None:
                    del scopes[worker_id]
                    idle.append(worker_id)
                else:
                    pending.append(
                        (worker_id, following, remaining, job_cost(following))
                    )
                if self.stop and _stop_result(result):
                    stop = True
                if stop:
                    # Finish scopes already started so their fixtures run, but
                    # stop admitting new scopes as soon as a failure arrives.
                    pending = [entry for entry in pending if entry[0] is not None]
                if retire or (following is None and not any(
                    entry[0] is None for entry in pending
                )):
                    # Release depleted workers as xdist does, rather than keep
                    # their caches resident while the final scopes finish.
                    if not retire:
                        self.task_queues[worker_id].put("STOP")
                    # Normal exit saves coverage and never interrupts fixtures.
                    proc = self.procs[worker_id]
                    proc.join()
                    self.procs[worker_id] = None
                    proc.close()
                yield result
            completed = True
        finally:
            if completed:
                for proc, queue in zip(self.procs, self.task_queues):
                    if proc is not None:
                        queue.put("STOP")
            else:
                for proc in self.procs:
                    if proc is not None and proc.pid is not None and proc.is_alive():
                        proc.terminate()
            for proc in self.procs:
                if proc is not None and proc.pid is not None:
                    proc.join()
            for queue in self.task_queues:
                queue.close()
            self.done_queue.close()
