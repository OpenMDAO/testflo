"""Correctness boundaries for cached module paths and process handles."""

import subprocess
import sys
import textwrap
from types import SimpleNamespace
import unittest
from unittest import mock

from testflo import util


class TestUtilityCaches(unittest.TestCase):
    def test_module_paths_follow_cwd_and_refresh_between_runs(self):
        # Run outside an active testflo test so main() can be invoked twice.
        source = r"""
            from contextlib import chdir, redirect_stdout
            from io import StringIO
            from pathlib import Path
            import tempfile
            from unittest.mock import patch
            from testflo.main import main
            from testflo.util import fpath2modpath

            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                first = root / 'first'
                second = root / 'second'
                for folder in (first, second):
                    (folder / 'cache_package').mkdir(parents=True)
                    (folder / 'cache_package' / 'test_cached.py').write_text(
                        'def test_ok(): pass\n'
                    )
                init = first / 'cache_package' / '__init__.py'
                init.touch()
                relative = 'cache_package/test_cached.py'
                with chdir(first):
                    assert fpath2modpath(relative) == 'cache_package.test_cached'
                    assert fpath2modpath('cache_package/__init__.py') == 'cache_package'
                with chdir(second):
                    assert fpath2modpath(relative) == 'test_cached'
                    args = [relative, '-n1', '--nompi', '--dryrun', '--noreport']
                    with patch('testflo.main.read_config_file'), redirect_stdout(StringIO()):
                        assert main(args) == 0
                        (second / 'cache_package' / '__init__.py').touch()
                        assert main(args) == 0
                    assert fpath2modpath(relative) == 'cache_package.test_cached'

                # Duplicate-module detection must still reject distinct files.
                with chdir(second):
                    from testflo.util import get_module
                    try:
                        get_module(str(first / relative))
                    except RuntimeError as exc:
                        assert 'already imported earlier' in str(exc), str(exc)
                    else:
                        raise AssertionError('duplicate module was accepted')
        """
        result = subprocess.run(
            [sys.executable, "-c", textwrap.dedent(source)],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=20,
        )
        self.assertEqual(result.returncode, 0, result.stdout)

    def test_memory_samples_are_fresh_and_follow_pid(self):
        # Simulate a fork and changing RSS without depending on psutil being
        # installed or on the test process's own allocation behavior.
        first = SimpleNamespace(
            memory_info=mock.Mock(
                side_effect=[
                    SimpleNamespace(rss=1024**2),
                    SimpleNamespace(rss=2 * 1024**2),
                ]
            )
        )
        second = SimpleNamespace(
            memory_info=mock.Mock(return_value=SimpleNamespace(rss=3 * 1024**2))
        )
        psutil = SimpleNamespace(Process=mock.Mock(side_effect=[first, second]))
        util._memory_process.cache_clear()
        try:
            with (
                mock.patch.dict(sys.modules, psutil=psutil),
                mock.patch("testflo.util.os.getpid", side_effect=[101, 101, 202]),
            ):
                self.assertEqual(util.get_memory_usage(), 1.0)
                self.assertEqual(util.get_memory_usage(), 2.0)
                self.assertEqual(util.get_memory_usage(), 3.0)
                self.assertEqual(
                    psutil.Process.call_args_list,
                    [
                        mock.call(101),
                        mock.call(202),
                    ],
                )
        finally:
            util._memory_process.cache_clear()

        # Keep the optional-dependency fallback and platform-specific units.
        resource = SimpleNamespace(
            RUSAGE_SELF=0,
            getrusage=lambda who: SimpleNamespace(ru_maxrss=1024**2),
        )
        with mock.patch.dict(sys.modules, psutil=None, resource=resource):
            for platform, expected in [("darwin", 1.0), ("linux", 1024.0)]:
                with (
                    self.subTest(platform=platform),
                    mock.patch.object(sys, "platform", platform),
                ):
                    self.assertEqual(util.get_memory_usage(), expected)
