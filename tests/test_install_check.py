"""`make install` refuses a free-threaded build of Python before installing anything.

DuckDB and dbt publish no releases for free-threaded Python, so pip would
compile DuckDB for many minutes and then fail to build dbt's parser. The
stand-in interpreter here answers the check as either kind of build and
records every other call, so the tests can see that pip never ran.
"""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REFUSAL = "is a free-threaded build of Python, which tenx does not support"

STAND_IN = """#!{python}
import sys, sysconfig
if sys.argv[1:2] == ["-c"]:
    sysconfig.get_config_vars()["Py_GIL_DISABLED"] = {flag}
    exec(compile(sys.argv[2], "<string>", "exec"), {{"__name__": "__main__"}})
else:
    with open({log!r}, "a") as file:
        file.write(" ".join(sys.argv[1:]) + "\\n")
"""


def make(target: str, python: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["make", "-s", "-C", str(ROOT), target, f"PYTHON={python}"],
        capture_output=True,
        check=False,
        text=True,
        timeout=60,
    )


@unittest.skipUnless(shutil.which("make"), "make is not installed")
class InstallCheckTest(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.folder)
        self.log = self.folder / "calls.txt"

    def stand_in(self, flag: int | None) -> str:
        path = self.folder / f"python-{flag}"
        path.write_text(STAND_IN.format(python=sys.executable, flag=flag, log=str(self.log)))
        path.chmod(0o755)
        return str(path)

    def calls(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []

    def test_both_installs_refuse_a_free_threaded_python_before_pip(self):
        python = self.stand_in(1)
        for target in ("install", "install-oldest"):
            with self.subTest(target):
                result = make(target, python)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(REFUSAL, result.stderr)
                self.assertIn("make install PYTHON=python3.14", result.stderr)
                self.assertEqual(self.calls(), [])

    def test_both_installs_go_on_to_pip_with_a_standard_python(self):
        for flag in (0, None):
            python = self.stand_in(flag)
            for target in ("install", "install-oldest"):
                with self.subTest(flag=flag, target=target):
                    self.log.unlink(missing_ok=True)
                    result = make(target, python)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertNotIn(REFUSAL, result.stderr)
                    self.assertTrue(self.calls()[0].startswith("-m pip install"), self.calls())

    def test_the_python_running_the_tests_passes(self):
        result = make("python-check", sys.executable)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")


def free_threaded_python() -> str | None:
    """A free-threaded Python on this computer: ``TENX_FREE_THREADED_PYTHON``, or uv's."""
    named = os.environ.get("TENX_FREE_THREADED_PYTHON")
    if named:
        return named
    uv = shutil.which("uv")
    if uv is None:
        return None
    found = subprocess.run(
        [uv, "python", "find", "--no-python-downloads", "3.14t"],
        capture_output=True,
        check=False,
        text=True,
        timeout=60,
    )
    if found.returncode != 0:
        return None
    return found.stdout.strip() or None


@unittest.skipUnless(shutil.which("make"), "make is not installed")
class RealFreeThreadedPythonTest(unittest.TestCase):
    def test_a_real_free_threaded_python_is_refused(self):
        python = free_threaded_python()
        if python is None:
            self.skipTest("no free-threaded Python found")
        result = make("python-check", python)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"{python} {REFUSAL}", result.stderr)


if __name__ == "__main__":
    unittest.main()
