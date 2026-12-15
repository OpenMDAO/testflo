"""How many processes a test will use, and which of those can run together.

MPI size comes from ``N_PROCS`` on a ``TestCase`` or from ``pytest.mark.mpi``.
``pytest.mark.multiprocessing(M)`` declares a pool the test starts itself.
The two are independent: a test with both uses ``N * M`` processes, because
each MPI rank starts its own pool. A test with neither uses one process.

Marker forms match the om4 pytest plugin:

* ``@pytest.mark.mpi``, ``mpi(N)``, ``mpi(nprocs=N)``, ``mpi([N1, N2])``
* ``@pytest.mark.multiprocessing(M)`` (``M`` is required)

``mpi([N1, N2])`` is one test per size. The spec of each copy ends with
``[nprocs=N]`` so the runs stay distinct.
"""

from __future__ import print_function

import collections.abc
import importlib.util
import numbers
import os
import re

from functools import lru_cache


# Same default as the om4 pytest plugin: a bare ``@pytest.mark.mpi``.
DEFAULT_NPROCS = 2

_NPROCS_SUFFIX = re.compile(r"\[nprocs=(\d+)\]$")

_BAD_MPI_MARKER_MSG = (
    "Bad arguments given to mpi marker; expected mpi(N), mpi(nprocs=N) "
    "or mpi([N1, N2, ...])"
)

_BAD_MP_MARKER_MSG = (
    "Bad arguments given to multiprocessing marker; expected "
    "multiprocessing(M) with M a positive int -- unlike mpi, there is no "
    "default pool size"
)


class ProcMarkerError(ValueError):
    """A pytest mpi or multiprocessing marker could not be interpreted."""


def split_nprocs_suffix(spec):
    """Split a ``[nprocs=N]`` suffix off a test spec.

    Returns ``(spec_without_suffix, N)`` or ``(spec, None)``.
    """
    match = _NPROCS_SUFFIX.search(spec)
    if not match:
        return spec, None
    return spec[: match.start()], int(match.group(1))


def with_nprocs_suffix(spec, nprocs):
    """Return ``spec`` tagged so it runs as an MPI test of size ``nprocs``."""
    base, _ = split_nprocs_suffix(spec)
    return f"{base}[nprocs={int(nprocs)}]"


def annotated_spec(test):
    """Test spec plus a comment describing the processes it will use."""
    notes = []
    nprocs = getattr(test, "nprocs", 0) or 0
    mp_procs = getattr(test, "mp_procs", 0) or 0
    try:
        nprocs = int(nprocs)
    except (TypeError, ValueError):
        nprocs = 0
    try:
        mp_procs = int(mp_procs)
    except (TypeError, ValueError):
        mp_procs = 0
    if nprocs > 1:
        notes.append(f"mpi, nprocs={nprocs}")
    if mp_procs > 1:
        notes.append(f"multiprocessing={mp_procs}")
    if not notes:
        return test.spec
    return f"{test.spec}  # {', '.join(notes)}"


@lru_cache(maxsize=None)
def have_mpi4py():
    """True when mpi4py can be imported.

    ``find_spec`` does not import it, so this does not initialize MPI.
    """
    return importlib.util.find_spec("mpi4py") is not None


def parallel_cost(nprocs, mp_procs, launch_mpi):
    """Processes a test occupies while it runs.

    When the test is launched under ``mpirun``, each rank may start its own
    pool, so the cost is ``max(nprocs, 1) * max(mp_procs, 1)``. Otherwise
    only the pool counts, and a test with no pool counts as one process.
    """
    try:
        nprocs = int(nprocs or 0)
    except (TypeError, ValueError):
        nprocs = 0
    try:
        mp_procs = int(mp_procs or 0)
    except (TypeError, ValueError):
        mp_procs = 0
    if launch_mpi and nprocs > 0:
        return max(nprocs, 1) * max(mp_procs, 1)
    return max(mp_procs, 1)


def proc_cost_for_test(test):
    """Process cost of a Test, given whether this run will actually use MPI."""
    nompi = bool(getattr(getattr(test, "options", None), "nompi", False))
    nprocs = getattr(test, "nprocs", 0) or 0
    try:
        nprocs = int(nprocs)
    except (TypeError, ValueError):
        nprocs = 0
    launch = nprocs > 0 and not nompi and have_mpi4py()
    return parallel_cost(nprocs, getattr(test, "mp_procs", 0), launch)


def _as_tuple(arg):
    if isinstance(arg, str) or not isinstance(arg, collections.abc.Iterable):
        return (arg,)
    return tuple(arg)


def _raw_marks(obj):
    """Marks on ``obj``, closest last within a class hierarchy.

    For a class this walks the MRO from the root down to the class, which is
    the order pytest stores on the class node. ``get_closest_marker`` then
    returns the first match, so a base-class mark wins over a subclass mark.
    Function marks are not included here; callers check the function first.
    """
    if obj is None:
        return []
    if isinstance(obj, type):
        sources = [cls.__dict__.get("pytestmark", []) for cls in reversed(obj.__mro__)]
    else:
        sources = [getattr(obj, "pytestmark", [])]
    marks = []
    for item in sources:
        if not item:
            continue
        seq = item if isinstance(item, (list, tuple)) else (item,)
        for mark in seq:
            mark = getattr(mark, "mark", mark)
            if getattr(mark, "name", None):
                marks.append(mark)
    return marks


def closest_mark(name, func, testcase, module):
    """The mark pytest's ``get_closest_marker`` would return.

    Function marks win, then the class (base class before subclass), then
    the module.
    """
    return next(iter_marks(name, func, testcase, module), None)


def iter_marks(name, func, testcase, module):
    """Yield all matching marks, from the function through its class and module."""
    for obj in (func, testcase, module):
        for mark in _raw_marks(obj):
            if mark.name == name:
                yield mark


def _mark_args_kwargs(marker):
    marker = getattr(marker, "mark", marker)
    args = tuple(getattr(marker, "args", None) or ())
    kwargs = dict(getattr(marker, "kwargs", None) or {})
    return args, kwargs


def parse_mpi_marker(marker):
    """Return the MPI sizes requested by an ``mpi`` marker.

    More than one size means the test is run once per size.
    """
    args, kwargs = _mark_args_kwargs(marker)
    nprocs_kw = "nprocs" in kwargs
    if kwargs and set(kwargs) - {"nprocs"}:
        raise ProcMarkerError(_BAD_MPI_MARKER_MSG)
    if len(args) > 1 or (args and nprocs_kw):
        raise ProcMarkerError(_BAD_MPI_MARKER_MSG)

    if args:
        mpi = _as_tuple(args[0])
    elif nprocs_kw:
        mpi = _as_tuple(kwargs["nprocs"])
    else:
        mpi = (DEFAULT_NPROCS,)

    if not mpi or not all(_valid_mpi_size(n) for n in mpi):
        raise ProcMarkerError(_BAD_MPI_MARKER_MSG)
    return tuple(int(n) for n in mpi)


def _valid_mpi_size(n):
    return isinstance(n, numbers.Integral) and not isinstance(n, bool) and n >= 0


def parse_mp_marker(marker):
    """Return the pool size ``M`` from a ``multiprocessing`` marker."""
    args, kwargs = _mark_args_kwargs(marker)
    if not args and not kwargs:
        raise ProcMarkerError(_BAD_MP_MARKER_MSG)
    if kwargs or len(args) != 1:
        raise ProcMarkerError(_BAD_MP_MARKER_MSG)
    mp = args[0]
    if isinstance(mp, bool) or not isinstance(mp, numbers.Integral) or mp < 1:
        raise ProcMarkerError(_BAD_MP_MARKER_MSG)
    return int(mp)


def annotate_parallel_spec(test, func, testcase, module):
    """Set ``nprocs``, ``mp_procs``, and ``_mpi_sizes`` on ``test``.

    An ``mpi`` mark overrides ``N_PROCS``. A multi-valued mark sets
    ``_mpi_sizes`` so discovery can emit one test per size; ``nprocs`` is
    the first size until that happens. A ``[nprocs=N]`` spec suffix selects
    a single size and is not expanded again.

    Raises ``ProcMarkerError`` without modifying ``test`` when a mark is
    present but malformed.
    """
    _base, forced = split_nprocs_suffix(test.spec)
    mpi_marker = closest_mark("mpi", func, testcase, module)
    mp_marker = closest_mark("multiprocessing", func, testcase, module)
    mpi_sizes = parse_mpi_marker(mpi_marker) if mpi_marker is not None else None
    mp_procs = parse_mp_marker(mp_marker) if mp_marker is not None else 0

    nprocs = test.nprocs
    sizes = None
    if forced is not None:
        nprocs = forced
    elif mpi_sizes is not None:
        if len(mpi_sizes) > 1:
            sizes = mpi_sizes
        nprocs = mpi_sizes[0]

    test.nprocs = nprocs
    test.mp_procs = mp_procs
    test._mpi_sizes = sizes


def available_cores():
    """CPU cores available to this process, respecting affinity where supported."""
    try:
        return max(len(os.sched_getaffinity(0)), 1)
    except (AttributeError, OSError, NotImplementedError):
        cpu_count = getattr(os, "process_cpu_count", os.cpu_count)
        return cpu_count() or 1


def job_cost(job):
    """Process cost of one scheduled job.

    A job is a single test or a fixture group. Groups run one after another
    in the same worker, so the reservation is the largest test in the group.
    """
    costs = []
    for test in job:
        try:
            cost = int(getattr(test, "proc_cost", 1) or 1)
        except (TypeError, ValueError):
            cost = 1
        costs.append(max(cost, 1))
    return max(costs) if costs else 1


def first_startable(costs, in_use, budget, allow_backfill=False):
    """Index of the earliest pending job that can start, or None.

    ``budget`` is the automatic process limit. A job starts when the processes
    already in use plus its cost stay within the budget. A job larger than
    the budget starts only when it is the oldest pending job and nothing
    else is running, so the limit is exceeded by that job alone.

    By default the oldest waiting job blocks newer ones. ``allow_backfill``
    permits a younger job that fits in the currently free slots. The caller
    must bound such bypasses to prevent a stream of small jobs starving the
    oldest job. Oversized jobs always wait for exclusive use of the budget.
    """
    if not costs:
        return None
    if budget < 1:
        budget = 1
    for index, cost in enumerate(costs):
        if _can_start(index, int(cost), in_use, budget, costs, allow_backfill):
            return index
    return None


def _can_start(index, cost, in_use, budget, costs, allow_backfill):
    cost = max(int(cost), 1)
    head = max(int(costs[0]), 1)
    if cost > budget:
        return index == 0 and in_use == 0
    if index == 0:
        return in_use + cost <= budget
    if head > budget:
        return False
    return allow_backfill and in_use + cost <= budget
