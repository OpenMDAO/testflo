"""
testflo is a python testing framework that takes an iterator of test
specifier names e.g., <test_module>:<testcase>.<test_method>, and feeds
them through a pipeline of iterators that operate on them and transform them
into Test objects, then pass them on to other objects in the pipeline.

The Discoverer object takes an initial list of directory names, module names,
or test specifier strings and returns an iterator of Test objects representing
all of the tests found.  The rest of the pipeline operates on these Test
objects, which contain a test specifier string, a status indicating
whether the test passed or failed, and captured stderr from the
running of the test.

The only real API function for objects added to the pipline is:

    def get_iter(self, input_iter)

Functions can also be added directly to the pipeline as long as they
take a Test object iterator as an arg and return a Test object iterator.

The get_iter function should expect to receive an iterator over Test objects
and should return an iterator over Test objects.

"""

from __future__ import print_function

import os
import sys
import time

from functools import partial

import testflo
from testflo.runner import ConcurrentTestRunner
from testflo.printer import ResultPrinter
from testflo.benchmark import BenchmarkWriter
from testflo.summary import ResultSummary
from testflo.deprecations import DeprecationsReport
from testflo.duration import DurationSummary
from testflo.discover import make_discoverer, discover_in_subprocess
from testflo.filters import TimeFilter, FailFilter
from testflo.cover import setup_coverage, finalize_coverage

from testflo.util import read_config_file, read_test_file, _cached_fpath2modpath
from testflo.procs import annotated_spec, available_cores
from testflo.options import get_options
from testflo.test import _current_test
from testflo.qman import get_server_queue

try:
    import coverage
except ImportError:
    coverage = None


def dryrun(input_iter):
    """Iterator added to the pipeline when user only wants a dry run, listing specs for all of the
    discovered tests but not actually running them.
    """
    for tests in input_iter:
        for test in tests:
            if test.status is None:
                test.status = "OK"
            print(annotated_spec(test))
            yield test


class DeDuper(object):
    """
    Removes duplicates from the pipeline.
    """

    def get_iter(self, input_iter):
        seen = set()
        for tests in input_iter:
            for test in tests:
                if test.spec not in seen:
                    yield test
                    seen.add(test.spec)


def run_pipeline(source, pipe, disallow_skipped):
    """Run a pipeline of test iteration objects."""

    global _start_time
    _start_time = time.perf_counter()

    iters = [source]

    # give each object the iterator from upstream in the pipeline
    for i, p in enumerate(pipe):
        iters.append(p(iters[i]))

    n_failed = 0
    n_skipped = 0
    # iterate over the last iter in the pipeline and we're done
    for result in iters[-1]:
        if result.status == "FAIL" and not result.expected_fail:
            n_failed += 1
        elif result.status == "SKIP":
            n_skipped += 1

    if n_failed > 0:
        return_code = 1
    elif n_skipped > 0 and disallow_skipped:
        return_code = 2
    else:
        return_code = 0

    return return_code


def main(args=None):
    active_test = _current_test()
    if active_test is not None:
        # Some libraries execute sys.argv[0] with runpy. If that is the testflo
        # launcher, starting another pool would recursively rerun the suite.
        # A subprocess has its own process state and can still run testflo.
        raise RuntimeError(
            f"Cannot start a testflo run while executing test {active_test} in this process. "
            "To run nested testflo commands, use a subprocess."
        )

    if args is None:
        args = sys.argv[1:]

    options = get_options(args)

    if options.version:
        print(f"testflo version {testflo.__version__}")
        return 0

    # Embedded callers can run again after changing the package layout.
    _cached_fpath2modpath.cache_clear()

    nprocs = options.num_procs
    group_by = options.group_by

    # read user prefs from ~/.testflo file.
    # create one if it doesn't exist
    homedir = os.path.expanduser("~")
    rcfile = os.path.join(homedir, ".testflo")
    if os.path.isfile(rcfile):
        read_config_file(rcfile, options)
    if options.cfg:
        read_config_file(options.cfg, options)

    if nprocs is None and options.num_procs is None:
        options.num_procs = available_cores()

    if nprocs is not None:
        options.num_procs = nprocs
    if group_by is not None:
        options.group_by = group_by
    options.group_by = options.group_by or "class"
    if options.num_procs < 1:
        raise ValueError("-n must be a positive integer")
    if options.group_by not in ("class", "module", "test"):
        raise ValueError("group_by must be class, module, or test")

    tests = options.tests
    if options.testfile:
        tests += list(read_test_file(options.testfile))

    if not tests:
        tests = [os.getcwd()]

    # set this so code will know when it's running under testflo
    os.environ["TESTFLO_RUNNING"] = "1"

    if options.coverage or options.coveragehtml:
        cov_dir = options.cover_dir or os.getcwd()
        options.cover_dir = os.path.abspath(cov_dir)
        if options.cover_omits is None:
            options.cover_omits = []
        options.cover_omits.append("*/testflo/*")

        if not coverage:
            raise RuntimeError("coverage has not been installed.")
        if not options.coverpkgs:
            raise RuntimeError(
                "No packages specified for coverage. "
                "Use the --coverpkg option to add a package."
            )

        cov = setup_coverage(options)
    else:
        cov = None

    if options.noreport:
        report_file = open(os.devnull, "a")
    else:
        report_file = open(options.outfile, "w")

    if not options.test_glob:
        options.test_glob = ["test*"]

    if options.benchmark:
        options.num_procs = 1
        options.isolated = True
        benchmark_file = open(options.benchmarkfile, "a")
    else:
        benchmark_file = open(os.devnull, "a")

    if options.pre_announce:
        options.num_procs = 1
    if options.num_procs > 1 and not options.dryrun:
        discover = partial(discover_in_subprocess, options)
    else:
        discover = make_discoverer(options).get_iter

    retval = 0

    if options.isolated or not options.nompi:
        # create a distributed queue and get a proxy to it
        manager, queue = get_server_queue()
    else:
        manager, queue = (None, None)

    with report_file as report, benchmark_file as bdata:
        pipeline = [
            discover,
        ]

        if options.dryrun:
            pipeline.append(dryrun)
        else:
            verbose = -1 if options.compact else int(options.verbose)
            printers = [ResultPrinter(options, verbose=verbose)]
            if not options.noreport:
                printers.append(ResultPrinter(options, report, verbose=1))

            pipeline.append(ConcurrentTestRunner(options, queue, cov=cov).get_iter)

            if options.show_deprecations or options.deprecations_report:
                pipeline.append(DeprecationsReport(options).get_iter)

            if options.benchmark:
                pipeline.append(BenchmarkWriter(stream=bdata).get_iter)

            pipeline.extend(printer.get_iter for printer in printers)

            # prevent subtests from appearing multiple times in summaries
            pipeline.append(DeDuper().get_iter)

            if options.durations:
                pipeline.append(DurationSummary(options).get_iter)
                if not options.noreport:
                    pipeline.append(DurationSummary(options, stream=report).get_iter)

            pipeline.append(ResultSummary(options).get_iter)
            if not options.noreport:
                pipeline.append(ResultSummary(options, stream=report).get_iter)

        if options.maxtime > 0:
            pipeline.append(TimeFilter(options.maxtime).get_iter)

        if options.save_fails or options.failfile:
            if options.failfile is None:  # user must have specified -f
                options.failfile = "failtests.in"
            pipeline.append(FailFilter(options.failfile).get_iter)

        try:
            retval = run_pipeline(tests, pipeline, options.disallow_skipped)
        finally:
            if manager is not None:
                manager.shutdown()

    finalize_coverage(options, cov)

    return retval


def run_tests(args=None):
    """This can be executed from within an "if __name__ == '__main__'" block
    to execute the tests found in that module.
    """
    if args is None:
        args = []
    sys.exit(main(list(args) + [__import__("__main__").__file__]))


if __name__ == "__main__":
    sys.exit(main())
