import os
import sys
import shutil
import time
import warnings
import traceback
from inspect import isclass, iscoroutinefunction, isasyncgenfunction, unwrap, isawaitable, iscoroutine
import subprocess
from contextlib import ExitStack, contextmanager, nullcontext

from types import FunctionType
from io import StringIO

from unittest import TestCase, SkipTest, IsolatedAsyncioTestCase
from unittest.case import _UnexpectedSuccess

from testflo.util import (
    get_module,
    ismethod,
    get_memory_usage,
    get_testpath,
    _options2args,
    _testing_path,
)
from testflo.utresult import UnitTestResult
from testflo.devnull import DevNull
from testflo.pytest_support import (
    MarkerError, Outcomes, skip_reason, xfail_marker, outcome_exceptions,
)
from testflo.procs import (
    annotate_parallel_spec,
    closest_mark,
    proc_cost_for_test,
    split_nprocs_suffix,
    ProcMarkerError,
    have_mpi4py,
)


_running_test = None


def _current_test():
    """Return the active test only in the process actually executing it."""
    if _running_test is not None and _running_test[0] == os.getpid():
        return _running_test[1]
    return None


@contextmanager
def _nicegui_test_context():
    """Enable NiceGUI's testing behavior without claiming to run under pytest."""
    # NiceGUI uses is_pytest() as its test-mode switch, including in the reset
    # used by user_simulation(). Without it, clearing storage creates a script
    # client and ui.run(root) replaces root with a re-execution of sys.argv[0].
    # Only adapt an already imported optional dependency, for this test's scope.
    helpers = sys.modules.get("nicegui.helpers")
    if helpers is None:
        yield
        return
    original = helpers.is_pytest
    helpers.is_pytest = lambda: True
    try:
        yield
    finally:
        helpers.is_pytest = original


mpirun_exe = None
if shutil.which("mpirun") is not None:
    mpirun_exe = "mpirun"
elif shutil.which("mpiexec") is not None:
    mpirun_exe = "mpiexec"


def add_queue_to_env(queue):
    """Store enough info in the env to be able to create a proxy to
    the queue in a subprocess.
    """
    addr = queue._token.address
    os.environ["TESTFLO_QUEUE"] = f"{addr[0]}:{addr[1]}:{queue._token.id}"


class FakeComm(object):
    def __init__(self):
        self.rank = 0
        self.size = 1


@contextmanager
def _test_context(test, cov):
    if cov is not None:
        cov.start()
        if test.options.dyn_contexts:
            cov.switch_context(test.spec)

    global _testing_path, _running_test
    old_sys_path = sys.path
    old_running_test = _running_test
    old_spec = os.environ.get("TESTFLO_SPEC")
    _running_test = (os.getpid(), test.spec)

    os.environ["TESTFLO_SPEC"] = test.spec

    _testing_path[0] = test.test_dir
    sys.path = _testing_path

    try:
        with ExitStack() as contexts:
            yield contexts
    except Exception:
        test.status = "FAIL"
        test.err_msg = traceback.format_exc()
    finally:
        if cov is not None:
            cov.stop()
        sys.path = old_sys_path
        _running_test = old_running_test
        if old_spec is None:
            os.environ.pop("TESTFLO_SPEC", None)
        else:
            os.environ["TESTFLO_SPEC"] = old_spec


class Test(object):
    """Contains the path to the test function/method, status
    of the test (if finished), error and stdout messages (if any),
    start/end times and resource usage data.
    """

    def __init__(self, testspec, options):
        self.spec = testspec
        self.options = options

        testpath, rest = get_testpath(testspec)
        self.test_dir = os.path.dirname(testpath)

        self.status = None
        self.err_msg = ""
        self.mpi = False

        self.memory_usage = 0
        self.nprocs = 0
        # Pool size from pytest.mark.multiprocessing. 0 means the test does
        # not start its own worker processes.
        self.mp_procs = 0
        # Processes this test occupies while running. At least 1.
        self.proc_cost = 1
        # Set when an mpi mark lists several sizes. Discovery expands it
        # into one test per size; those copies do not set this again.
        self._mpi_sizes = None
        self.isolated = False
        self.start_time = 0
        self.end_time = 0
        self.modpath = None
        self.tcasename = None
        self.funcname = None
        self.load = (0.0, 0.0, 0.0)
        self.expected_fail = False
        self.pytest_outcome = None
        self._mod_fixture_first = False
        self._mod_fixture_last = False
        self._tcase_fixture_first = False
        self._tcase_fixture_last = False

        self.deprecations = {}

        self._get_test_info()

    def __iter__(self):
        """Allows Test to be iterated over so we don't have to check later
        for Test vs. iter of Tests.
        """
        return iter((self,))

    def _get_test_info(self):
        """Get the test's module, testcase (if any), function name,
        N_PROCS (for mpi tests) and ISOLATED and set our attributes.
        """
        with _test_context(self, None):
            try:
                mod, self.tcasename, self.funcname = _parse_test_path(self.spec)
                self.modpath = mod.__name__
            except Exception:
                self.status = "FAIL"
                self.err_msg = traceback.format_exc()
            else:
                if self.funcname is None:
                    self.status = "FAIL"
                    self.err_msg = "ERROR: test function not specified."
                else:
                    testcase = None
                    if self.tcasename is not None:
                        testcase = getattr(mod, self.tcasename)
                        self.nprocs = getattr(testcase, "N_PROCS", 0)
                        self.isolated = getattr(testcase, "ISOLATED", False)
                    try:
                        func = getattr(
                            testcase if testcase is not None else mod, self.funcname
                        )
                    except Exception:
                        func = None
                    if func is not None:
                        try:
                            reason = skip_reason(func, testcase, mod)
                            if reason is not None:
                                self.status, self.err_msg = "SKIP", reason
                            elif closest_mark("parametrize", func, testcase, mod) is not None:
                                self.status = "SKIP"
                                self.err_msg = (
                                    "pytest.mark.parametrize is not supported by testflo; "
                                    "run this test with pytest."
                                )
                            else:
                                xfail = xfail_marker(func, testcase, mod)
                                target = unwrap(func)
                                if xfail is not None and not xfail.run:
                                    self.status = "FAIL"
                                    self.expected_fail = True
                                    self.pytest_outcome = "XFAIL"
                                    self.err_msg = f"[NOTRUN] {xfail.reason}"
                                elif isasyncgenfunction(target) or (
                                    iscoroutinefunction(target) and not (
                                        testcase is not None
                                        and issubclass(testcase, IsolatedAsyncioTestCase)
                                    )
                                ):
                                    self.status = "SKIP"
                                    self.err_msg = (
                                        "Coroutine and async generator tests require pytest's "
                                        "async plugins or unittest.IsolatedAsyncioTestCase."
                                    )
                                else:
                                    annotate_parallel_spec(self, func, testcase, mod)
                        except (MarkerError, ProcMarkerError) as exc:
                            self.status = "FAIL"
                            self.err_msg = str(exc)
                    if self.status is None:
                        self.proc_cost = proc_cost_for_test(self)

        if self.err_msg:
            self.start_time = self.end_time = time.perf_counter()

    def _run_subproc(self, cmd, queue, env):
        """
        Run a command in a subprocess.
        """
        try:
            add_queue_to_env(queue)

            if self.options.nocapture:
                stdout = subprocess.PIPE
                stderr = subprocess.STDOUT
            else:
                stdout = subprocess.DEVNULL
                stderr = subprocess.PIPE

            with subprocess.Popen(
                cmd, stdout=stdout, stderr=stderr, env=env, universal_newlines=True
            ) as p:
                try:
                    output, errors = p.communicate(timeout=self.options.timeout)
                except subprocess.TimeoutExpired:
                    # Give MPI launchers a chance to terminate their ranks before
                    # releasing this test's process reservation. Killing only the
                    # launcher can leave the ranks running outside the budget.
                    p.terminate()
                    try:
                        p.communicate(timeout=10)
                    except subprocess.TimeoutExpired:
                        p.kill()
                        p.communicate()
                    raise

            if p.returncode != 0:
                self.status = "FAIL"
                self.err_msg = output if self.options.nocapture else errors
                result = self
            else:
                if self.options.nocapture:
                    print(output)
                result = queue.get()
        except:
            # we generally shouldn't get here, but just in case,
            # handle it so that the main process doesn't hang at the
            # end when it tries to join all of the concurrent processes.
            self.status = "FAIL"
            self.err_msg = traceback.format_exc()
            result = self

        return result

    def _run_isolated(self, queue):
        """This runs the test in a subprocess,
        then returns the Test object.
        """

        cmd = [
            sys.executable,
            os.path.join(os.path.dirname(__file__), "isolatedrun.py"),
            self.spec,
        ]

        try:
            result = self._run_subproc(cmd, queue, os.environ)
        except:
            # we generally shouldn't get here, but just in case,
            # handle it so that the main process doesn't hang at the
            # end when it tries to join all of the concurrent processes.
            self.status = "FAIL"
            self.err_msg = traceback.format_exc()
            result = self

        for test in result:
            test.isolated = True

        return result

    def _run_mpi(self, queue):
        """This runs the test using mpirun in a subprocess,
        then returns the Test object.
        """
        try:
            if mpirun_exe is None:
                raise Exception("mpirun or mpiexec was not found in the system path.")

            cmd = [
                mpirun_exe,
                "-n",
                str(self.nprocs),
                sys.executable,
                os.path.join(os.path.dirname(__file__), "mpirun.py"),
                self.spec,
            ] + _options2args(self.options)

            result = self._run_subproc(cmd, queue, os.environ)

        except:
            # we generally shouldn't get here, but just in case,
            # handle it so that the main process doesn't hang at the
            # end when it tries to join all of the concurrent processes.
            self.status = "FAIL"
            self.err_msg = traceback.format_exc()
            result = self

        for test in result:
            test.mpi = True

        return result

    def run(self, queue=None, cov=None):
        """Runs the test, assuming status is not already known."""
        if self.status is not None:
            # premature failure occurred (or dry run), just return
            return self

        MPI = None
        if self.nprocs > 0 and not self.options.nompi:
            if queue is not None and have_mpi4py():
                # Initializing MPI belongs to the ranks, not to their launcher.
                return self._run_mpi(queue)
            try:
                from mpi4py import MPI
            except ImportError:
                pass
        elif self.options.isolated:
            return self._run_isolated(queue)

        outcomes = None
        subs = []  # used after the context, including when setup fails early
        with _test_context(self, cov) as contexts:
            testpath, _ = get_testpath(self.spec)
            _, mod = get_module(testpath)
            contexts.enter_context(_nicegui_test_context())

            testcase = (
                getattr(mod, self.tcasename) if self.tcasename is not None else None
            )
            funcname, nprocs = (self.funcname, self.nprocs)
            func = getattr(testcase if testcase is not None else mod, funcname)
            outcomes = Outcomes(xfail_marker(func, testcase, mod))

            mod_setup = mod_teardown = tcase_setup = tcase_teardown = None

            if self._mod_fixture_first:
                mod_setup = getattr(mod, "setUpModule", None)
            if self._mod_fixture_last:
                mod_teardown = getattr(mod, "tearDownModule", None)

            if testcase is not None:
                if self._tcase_fixture_first:
                    tcase_setup = getattr(testcase, "setUpClass", None)
                if self._tcase_fixture_last:
                    tcase_teardown = getattr(testcase, "tearDownClass", None)

                parent = testcase(methodName=funcname)
                # if we get here and nprocs > 0, we need
                # to set .comm in our TestCase instance.
                if nprocs > 0:
                    if MPI is not None and not self.options.nompi:
                        parent.comm = MPI.COMM_WORLD
                    else:
                        parent.comm = FakeComm()
            else:
                parent = mod

            if self.options.nocapture:
                outstream = sys.stdout
            else:
                outstream = DevNull()
            errstream = StringIO()

            done = False
            expected = expected2 = expected3 = False

            try:
                old_err = sys.stderr
                old_out = sys.stdout
                sys.stdout = outstream
                sys.stderr = errstream

                self.start_time = time.perf_counter()

                catch_deps = (
                    self.options.show_deprecations or self.options.deprecations_report
                )
                raise_deps = self.options.disallow_deprecations

                with (
                    warnings.catch_warnings(record=True)
                    if catch_deps
                    else nullcontext() as w
                ):
                    if raise_deps:
                        # raise deprecation warnings as exceptions
                        warnings.filterwarnings("error", category=DeprecationWarning)
                        warnings.filterwarnings(
                            "error", category=PendingDeprecationWarning
                        )
                    elif catch_deps:
                        # catch all locations where deprecation warning is triggered
                        warnings.filterwarnings("always", category=DeprecationWarning)
                        warnings.filterwarnings(
                            "always", category=PendingDeprecationWarning
                        )

                    # if there's a module setup, run it
                    if mod_setup:
                        status, expected = _try_call(mod_setup, outcomes)
                        if status != "OK":
                            done = True
                            mod_teardown = None  # don't do teardown if setup failed

                    # handle @unittest.skip class decorator
                    if (
                        not done
                        and hasattr(parent, "__unittest_skip__")
                        and parent.__unittest_skip__
                    ):
                        sys.stderr.write(f"{parent.__unittest_skip_why__}\n")
                        status = "SKIP"
                        done = True
                        tcase_setup = None
                        tcase_teardown = None

                    if testcase is None:
                        if not done:
                            status, expected2 = _try_call(getattr(parent, funcname), outcomes)
                        self.err_msg = errstream.getvalue()
                    else:  # use unittest code to run the test and handle subtests
                        if tcase_setup:
                            status, expected = _try_call(tcase_setup, outcomes)
                            if status != "OK":
                                done = True
                                tcase_teardown = None

                        if done:
                            self.err_msg = errstream.getvalue()
                        else:
                            result = UnitTestResult(outcomes=outcomes)
                            parent.run(result)
                            tname, data = result._tests.popitem()
                            tc, status, err, ut_subtests = data
                            stream_val = errstream.getvalue()
                            if stream_val:
                                stream_val += "\n"
                            else:
                                stream_val = ""
                            if ut_subtests:
                                end_time = time.perf_counter()
                                for sub, err in ut_subtests:
                                    subtest = SubTest(
                                        sub._subDescription(), self.spec, self.options
                                    )
                                    subtest.status = status
                                    subtest.err_msg = stream_val + err
                                    subtest.start_time = self.start_time
                                    subtest.end_time = end_time
                                    subtest.memory_usage = get_memory_usage()
                                    subs.append(subtest)
                            else:
                                if err:
                                    self.err_msg = stream_val + err

                    self.end_time = time.perf_counter()
                    self.status = status
                    self.memory_usage = get_memory_usage()
                    self.expected_fail = expected or expected2 or expected3

                    if tcase_teardown:
                        _try_call(tcase_teardown)

                    if mod_teardown:
                        _try_call(mod_teardown)

                    if sys.platform == "win32":
                        self.load = (0.0, 0.0, 0.0)
                    else:
                        self.load = os.getloadavg()

                    if catch_deps and w:
                        deprecations = [
                            wm
                            for wm in w
                            if wm.category is DeprecationWarning
                            or wm.category is PendingDeprecationWarning
                        ]
                        for wm in deprecations:
                            msg = str(wm.message)
                            dep = self.deprecations.get(msg, set())
                            dep.add((wm.filename, wm.lineno, self.spec))
                            self.deprecations[msg] = dep

            finally:
                sys.stderr = old_err
                sys.stdout = old_out

        if outcomes is not None:
            for result in subs or (self,):
                outcomes.apply(result)
        if subs:
            return subs
        return self

    def elapsed(self):
        return self.end_time - self.start_time

    def short_name(self):
        """Returns the testspec with only the file's basename instead
        of its full path.
        """
        testpath, rest = get_testpath(self.spec)
        fname = os.path.basename(testpath)
        return ":".join((fname, rest))

    def __str__(self):
        if self.err_msg:
            return f"{self.spec}: {self.status}\n{self.err_msg}"
        else:
            return f"{self.spec}: {self.status}"


class SubTest(Test):
    """
    Like a normal Test, but includes subtest info when being stringified.

    Attributes
    ----------
    submsg : str
        String indicating which subtests were involved.
    """

    def __init__(self, submsg, testspec, options):
        super().__init__(testspec, options)
        self.submsg = submsg

    def __str__(self):
        return f"{self.spec}: {self.submsg} {self.status}\n{self.err_msg}"


def _parse_test_path(testspec):
    """Return a tuple of the form (module, testcase, func)
    based on the given testspec.

    A ``[nprocs=N]`` suffix, added when one test is run at several MPI
    sizes, is not part of the function name.

    The format of testspec is one of the following:
        <module>
        <module>:<testcase>
        <module>:<testcase>.<method>
        <module>:<function>

    where <module> is either the python module path or the actual
    file system path to the .py file.  A value of None in the tuple
    indicates that that part of the testspec was not present.
    """
    testspec, _ = split_nprocs_suffix(testspec)
    testpath, rest = get_testpath(testspec)
    _, mod = get_module(testpath)

    funcname = tcasename = None

    if rest:
        objname, _, funcname = rest.partition(".")
        obj = getattr(mod, objname)
        if isclass(obj) and issubclass(obj, TestCase):
            tcasename = objname
            if funcname:
                meth = getattr(obj, funcname)
                if not ismethod(meth):
                    raise TypeError(f"'{rest}' is not a method.")
        elif isinstance(obj, FunctionType):
            funcname = obj.__name__
        else:
            raise TypeError(f"'{objname}' is not a TestCase or a function.")

    return (mod, tcasename, funcname)


def _try_call(func, outcomes=None):
    """Calls the given method, captures stdout and stderr,
    and returns the status (OK, SKIP, FAIL).
    """
    status = "OK"
    expected = getattr(func, "__unittest_expecting_failure__", False)

    try:
        returned = func()
        if isawaitable(returned):
            if iscoroutine(returned):
                returned.close()
            status = "SKIP"
            sys.stderr.write("Test returned an unsupported awaitable; use pytest or IsolatedAsyncioTestCase.")
    except (SkipTest, *outcome_exceptions("skip")) as e:
        status = "SKIP"
        sys.stderr.write(str(e))
    except outcome_exceptions("xfail") as e:
        status, expected = "FAIL", True
        if outcomes is not None:
            outcomes.error(e)
        sys.stderr.write(str(e))
    except _UnexpectedSuccess:
        status = "OK"
        expected = True
    except Exception as exc:
        status = "FAIL"
        if outcomes is not None:
            outcomes.error(exc)
        sys.stderr.write(traceback.format_exc())

    return status, expected
