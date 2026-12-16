"""Interpret pytest outcome markers without requiring pytest as a dependency."""

from dataclasses import dataclass
import os
import platform
import sys

from testflo.procs import iter_marks


class MarkerError(ValueError):
    """A pytest outcome marker cannot be evaluated by testflo."""


@dataclass(frozen=True)
class Xfail:
    reason: str = ""
    run: bool = True
    strict: bool = False
    raises: object = None


def _conditions(marker, func, module):
    """Return whether any condition enables a skipif or xfail marker."""
    conditions = (
        (marker.kwargs["condition"],) if "condition" in marker.kwargs else marker.args
    )
    if not conditions:
        return True, str(marker.kwargs.get("reason", ""))
    for condition in conditions:
        try:
            if isinstance(condition, str):
                namespace = dict(os=os, sys=sys, platform=platform)
                namespace.update(vars(module))
                namespace.update(getattr(func, "__globals__", {}))
                active = bool(
                    eval(
                        compile(condition, f"<{marker.name} condition>", "eval"),
                        namespace,
                    )
                )
            else:
                active = bool(condition)
        except Exception as exc:
            raise MarkerError(
                f"Error evaluating pytest.mark.{marker.name} condition: {exc}"
            ) from exc
        reason = marker.kwargs.get("reason")
        if reason is None:
            if isinstance(condition, str):
                reason = f"condition: {condition}"
            else:
                raise MarkerError(
                    f"pytest.mark.{marker.name} requires reason= when using a boolean condition"
                )
        if active:
            return True, str(reason)
    return False, ""


def skip_reason(func, testcase, module):
    """Return an enabled skip/skipif reason, or None when execution is allowed."""
    for marker in iter_marks("skipif", func, testcase, module):
        active, reason = _conditions(marker, func, module)
        if active:
            return reason
    for marker in iter_marks("skip", func, testcase, module):
        if (
            len(marker.args) > 1
            or set(marker.kwargs) - {"reason"}
            or (marker.args and "reason" in marker.kwargs)
        ):
            raise MarkerError(
                "pytest.mark.skip accepts only a reason; use skipif for conditions"
            )
        return str(
            marker.args[0]
            if marker.args
            else marker.kwargs.get("reason", "unconditional skip")
        )
    return None


def xfail_marker(func, testcase, module):
    """Return the first enabled xfail marker, including exception restrictions."""
    for marker in iter_marks("xfail", func, testcase, module):
        active, reason = _conditions(marker, func, module)
        if active:
            raises = marker.kwargs.get("raises")
            if raises is not None and not callable(getattr(raises, "matches", None)):
                types = raises if isinstance(raises, tuple) else (raises,)
                if not all(
                    isinstance(cls, type) and issubclass(cls, BaseException)
                    for cls in types
                ):
                    raise MarkerError(
                        "pytest.mark.xfail raises= must specify exception types or a pytest exception matcher"
                    )
            return Xfail(
                reason,
                bool(marker.kwargs.get("run", True)),
                bool(marker.kwargs.get("strict", False)),
                raises,
            )
    return None


def outcome_exceptions(name):
    """Recognize pytest's runtime skip/xfail exceptions only when pytest is loaded."""
    pytest = sys.modules.get("pytest")
    exception = getattr(getattr(pytest, name, None), "Exception", None)
    return (
        (exception,)
        if isinstance(exception, type) and issubclass(exception, BaseException)
        else ()
    )


class Outcomes:
    """Classify errors without retaining exception objects or their tracebacks."""

    def __init__(self, xfail=None):
        self.xfail = xfail
        self.matches = True
        self.imperative_reason = None
        self.ordinary_errors = 0

    def error(self, exception):
        if isinstance(exception, outcome_exceptions("xfail")):
            self.imperative_reason = str(exception)
        else:
            self.ordinary_errors += 1
            if self.xfail is not None and self.xfail.raises is not None:
                raises = self.xfail.raises
                matcher = getattr(raises, "matches", None)
                self.matches &= bool(
                    matcher(exception)
                    if callable(matcher)
                    else isinstance(exception, raises)
                )

    def apply(self, test):
        if test.status == "SKIP":
            return
        xfail = self.xfail
        if self.imperative_reason is not None:
            if self.ordinary_errors:
                return  # A runtime xfail must not hide a separate teardown error.
            xfail = Xfail(reason=self.imperative_reason)
        if xfail is None:
            return
        if test.status == "FAIL":
            if self.imperative_reason is None and (
                not self.ordinary_errors or not self.matches
            ):
                return  # Only recorded test errors can become expected failures.
            test.expected_fail = True
            test.pytest_outcome = "XFAIL"
        elif test.status == "OK":
            test.expected_fail = False
            test.pytest_outcome = "XPASS(strict)" if xfail.strict else "XPASS"
            if xfail.strict:
                test.status = "FAIL"
        else:
            return
        prefix = f"[{test.pytest_outcome}] {xfail.reason}"
        test.err_msg = f"{prefix}\n{test.err_msg}" if test.err_msg else prefix
