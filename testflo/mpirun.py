"""
This is meant to be executed using mpirun.  It is called as a subprocess
to run an MPI test.

"""

def _combine_results(results):
    """Preserve the most significant rank outcome and total memory usage."""
    def priority(result):
        if result.status == "FAIL":
            return 2 if result.expected_fail else 4
        if result.status == "SKIP":
            return 3
        return 1 if getattr(result, "pytest_outcome", None) == "XPASS" else 0

    selected = max(results, key=priority)
    selected.memory_usage = sum(result.memory_usage for result in results)
    return selected


if __name__ == "__main__":
    import sys
    import os
    import traceback

    # when testing OpenMDAO, make sure that MPI is active
    os.environ["OPENMDAO_USE_MPI"] = "1"

    from mpi4py import MPI
    from testflo.test import Test
    from testflo.qman import get_client_queue
    from testflo.options import get_options
    from testflo.cover import setup_coverage

    exitcode = 0  # use 0 for exit code of all ranks != 0 because otherwise,
    # MPI will terminate other processes

    queue = get_client_queue()
    os.environ["TESTFLO_QUEUE"] = ""

    options = get_options()
    test = None

    if options.coverage or options.coveragehtml:
        cov = setup_coverage(options)
    else:
        cov = None

    try:
        try:
            comm = MPI.COMM_WORLD
            test = Test(sys.argv[1], options)
            test.nocapture = True  # so we don't lose stdout
            test.run(cov=cov)
        except:
            print(traceback.format_exc())
            test.status = "FAIL"
            test.err_msg = traceback.format_exc()
        else:
            # collect results
            results = comm.gather(test, root=0)
            if comm.rank == 0:
                if not all([isinstance(r, Test) for r in results]):
                    print(
                        "\nNot all results gathered are Test objects.  "
                        "You may have out-of-sync collective MPI calls.\n"
                    )
                test = _combine_results([r for r in results if isinstance(r, Test)])

    except Exception:
        test.err_msg = traceback.format_exc()
        test.status = "FAIL"

    finally:
        sys.stdout.flush()
        sys.stderr.flush()

        if comm.rank == 0:
            queue.put(test)

        if cov is not None:
            cov.save()
