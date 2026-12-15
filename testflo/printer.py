import sys

from testflo.util import elapsed_str

_result_map = {
    ("FAIL", False): "F",
    ("FAIL", True): "X",  # expected failure
    ("SKIP", False): "S",
    ("SKIP", True): "S",
    ("OK", False): ".",
    ("OK", True): "U",  # unexpected success
}


class ResultPrinter(object):
    """Prints the status and error message (if any) of each Test object
    after its test has been run if verbose is True.  If verbose is False,
    it displays a dot for each successful test, but skips or failures are
    still displayed in verbose form.
    """

    def __init__(self, options, stream=sys.stdout, verbose=0):
        self.stream = stream
        self.options = options
        self.verbose = verbose

    def get_iter(self, input_iter):
        for tests in input_iter:
            for test in tests:
                self._print_result(test)
                yield test

    def _print_result(self, result):
        stream = self.stream

        stats = elapsed_str(result.elapsed())
        outcome = getattr(result, "pytest_outcome", None)
        display_status = outcome or result.status

        if (result.expected_fail and result.status != "FAIL") or (
            not result.expected_fail and result.status == "FAIL"
        ):
            show_msg = True
        else:
            show_msg = False

        if (self.verbose == 0 and (result.err_msg and show_msg)) or self.verbose > 0:
            mp_procs = getattr(result, "mp_procs", 0) or 0
            if result.mpi and result.nprocs > 0:
                if mp_procs > 1:
                    run_type = f"(mpi {result.nprocs} x mp {mp_procs}) "
                else:
                    run_type = f"(mpi {result.nprocs}) "
            elif mp_procs > 1:
                run_type = f"(mp {mp_procs}) "
            elif result.isolated:
                run_type = "(isolated) "
            else:
                run_type = ""

            submsg = result.submsg if hasattr(result, "submsg") else ""
            if result.err_msg:
                stream.write(
                    f"{run_type}{result.spec} {submsg} ... {display_status} "
                    f"({stats}, {int(result.memory_usage)} MB)\n{result.err_msg}\n"
                )
            else:
                stream.write(
                    f"{run_type}{result.spec} ... {display_status} "
                    f"({stats}, {int(result.memory_usage)} MB)\n"
                )
        else:
            stream.write("U" if outcome == "XPASS" else _result_map[(result.status, result.expected_fail)])
            if self.options.pre_announce:
                stream.write("\n")

        stream.flush()
