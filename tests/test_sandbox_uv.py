"""A uv-style virtual environment under the real home folder, in the real sandbox.

uv points an environment's python at a link named for the minor version,
under the home folder, that leads to the installed Python. The test makes
the same layout from the Python running it: a link in a folder under the
home folder to this Python's installation, and an environment made through
that link. A script run with the environment's python starts the sandbox
and runs that python inside it. The real home folder matters: the sandbox
empties it, which is what hid the link.

These tests are skipped when the sandbox cannot run here, unless
TENX_REQUIRE_SANDBOX is set, as it is in CI; then they fail instead.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tenx.sandbox import SandboxError, default_sandbox

ROOT = Path(__file__).resolve().parent.parent

SCRIPT = """\
import json, subprocess, sys, tempfile
from pathlib import Path
import tenx.sandbox as sandbox

if sys.argv[1] == "without links":
    sandbox.python_links = lambda: ()
try:
    box = sandbox.default_sandbox()
except sandbox.SandboxError as error:
    print(json.dumps({"refused": str(error)}))
    sys.exit(0)
with tempfile.TemporaryDirectory() as work:
    mounts = sandbox.Mounts(workspace=Path(work), read_only=sandbox.python_folders())
    code = "import sys; print(sys.prefix)"
    ran = subprocess.run(
        box.command([sys.executable, "-I", "-c", code], mounts),
        capture_output=True, text=True, timeout=60,
    )
print(json.dumps({"prefix": ran.stdout.strip(), "error": ran.stderr, "code": ran.returncode}))
"""


def _sandbox_problem() -> str:
    try:
        default_sandbox()
    except SandboxError as error:
        return str(error)
    return ""


SANDBOX_PROBLEM = _sandbox_problem()


@unittest.skipIf(
    SANDBOX_PROBLEM and not os.environ.get("TENX_REQUIRE_SANDBOX"), "no working sandbox"
)
class UvEnvironmentTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = Path(tempfile.mkdtemp(prefix=".tenx-uv-", dir=Path.home()))
        version = f"python{sys.version_info.major}.{sys.version_info.minor}"
        minor = cls.folder / "python" / f"cpython-{sys.version_info.major}.{sys.version_info.minor}"
        minor.parent.mkdir()
        os.symlink(Path(sys.base_prefix).resolve(), minor)
        cls.venv = cls.folder / "venv"
        subprocess.run(
            [str(minor / "bin" / version), "-m", "venv", "--without-pip", str(cls.venv)],
            check=True,
            timeout=120,
        )
        cls.python = cls.venv / "bin" / "python"

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.folder, ignore_errors=True)

    def run_script(self, mode: str) -> dict:
        environment = {**os.environ, "PYTHONPATH": str(ROOT)}
        done = subprocess.run(
            [str(self.python), "-c", SCRIPT, mode],
            capture_output=True,
            text=True,
            env=environment,
            timeout=180,
            check=False,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def test_the_layout_goes_through_a_link_under_the_home_folder(self):
        target = os.readlink(
            self.venv / "bin" / f"python{sys.version_info.major}.{sys.version_info.minor}"
        )
        self.assertTrue(target.startswith(str(self.folder / "python")), target)

    def test_the_environments_python_runs_in_the_sandbox_as_the_environment(self):
        found = self.run_script("as built")
        self.assertNotIn("refused", found)
        self.assertEqual(found["code"], 0, found["error"])
        self.assertEqual(Path(found["prefix"]), self.venv.resolve())

    def test_without_the_links_the_sandbox_is_refused(self):
        # Positive control: the layout really hits the hidden link.
        found = self.run_script("without links")
        self.assertIn("refused", found)
        self.assertIn("No such file or directory", found["refused"])


if __name__ == "__main__":
    unittest.main()
