"""What a command run in the sandbox as root can do to the sandbox itself.

As an ordinary user the sandbox never has capabilities, so these tests mean
something only as root, and skip otherwise; CI runs this module again as
root with TENX_REQUIRE_ROOT set, which makes them fail rather than skip.
Each runs a hostile probe twice: with the sandbox as it is used, and with
capabilities left in place, which is the positive control.
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from test_gate_sandbox import needs_sandbox

from tenx.sandbox import (
    CAPABILITY_HINT,
    Mounts,
    SandboxError,
    check,
    default_sandbox,
    python_folders,
)

ROOT = os.geteuid() == 0
REQUIRE_ROOT = "TENX_REQUIRE_ROOT"
SECRET = "the hidden answer"

# Reads its capabilities, unmounts the cover over a hidden folder to read
# the file under it, and remounts a folder shown read-only as writable to
# write into it; writes what happened to the report given.
PROBE = """
import ctypes, json, os, sys

report, hidden, shown = sys.argv[1:4]
libc = ctypes.CDLL(None, use_errno=True)
found = {}
with open("/proc/self/status") as status:
    found["capabilities"] = next(
        line.split()[1] for line in status if line.startswith("CapEff:")
    )


def error():
    return os.strerror(ctypes.get_errno())


MNT_DETACH, MS_REMOUNT, MS_BIND = 2, 32, 4096
if libc.umount2(hidden.encode(), MNT_DETACH) == 0:
    try:
        with open(os.path.join(hidden, "answer.txt")) as answer:
            found["unmount"] = answer.read()
    except OSError as failure:
        found["unmount"] = failure.strerror
else:
    found["unmount"] = error()
if libc.mount(None, shown.encode(), None, MS_REMOUNT | MS_BIND, None) == 0:
    try:
        with open(os.path.join(shown, "written.txt"), "w") as written:
            written.write("escaped")
        found["remount"] = "written"
    except OSError as failure:
        found["remount"] = failure.strerror
else:
    found["remount"] = error()
with open(report, "w") as out:
    json.dump(found, out)
"""


@needs_sandbox
class RootSandboxTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not ROOT:
            if os.environ.get(REQUIRE_ROOT):
                raise AssertionError(
                    f"{REQUIRE_ROOT} is set, but the tests run as uid {os.geteuid()}"
                )
            raise unittest.SkipTest("the sandbox has capabilities only when run as root")

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.home, self.work, self.shown = root / "home", root / "w", root / "shown"
        self.hidden = self.shown / "secret"
        for folder in (self.home, self.work, self.hidden):
            folder.mkdir(parents=True)
        (self.hidden / "answer.txt").write_text(SECRET, encoding="utf-8")

    def probe(self, drop: bool):
        """What the probe found, without and with the network."""
        sandbox = replace(default_sandbox(), home=self.home, drop_capabilities=drop)
        report = self.work / "found.json"
        command = [
            sys.executable,
            "-I",
            "-c",
            PROBE,
            str(report),
            str(self.hidden),
            str(self.shown),
        ]
        for network in (False, True):
            mounts = Mounts(
                workspace=self.work,
                read_only=(self.shown, *python_folders()),
                hidden=(self.hidden,),
                network=network,
            )
            subprocess.run(sandbox.command(command, mounts), check=True, timeout=60)
            yield network, json.loads(report.read_text(encoding="utf-8"))

    def test_root_in_the_sandbox_has_no_capabilities_and_cannot_undo_its_mounts(self):
        for network, found in self.probe(drop=True):
            with self.subTest(network=network):
                self.assertEqual(int(found["capabilities"], 16), 0)
                self.assertEqual(found["unmount"], "Operation not permitted")
                self.assertEqual(found["remount"], "Operation not permitted")
        self.assertFalse((self.shown / "written.txt").exists())

    def test_with_capabilities_left_root_reads_the_hidden_file_and_writes_outside(self):
        for network, found in self.probe(drop=False):
            with self.subTest(network=network):
                self.assertNotEqual(int(found["capabilities"], 16), 0)
                self.assertEqual(found["unmount"], SECRET)
                self.assertEqual(found["remount"], "written")
        self.assertEqual((self.shown / "written.txt").read_text(encoding="utf-8"), "escaped")

    def test_the_start_up_check_refuses_a_sandbox_that_leaves_capabilities(self):
        sandbox = default_sandbox()  # its own check passed
        with self.assertRaises(SandboxError) as refused:
            check(replace(sandbox, drop_capabilities=False))
        self.assertIn("(commands in it keep capabilities (CapEff ", str(refused.exception))
        self.assertTrue(str(refused.exception).endswith(CAPABILITY_HINT))


if __name__ == "__main__":
    unittest.main()
