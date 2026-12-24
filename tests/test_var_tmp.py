"""The sandbox on a computer whose /var/tmp is a link.

Some computers have /var/tmp (or /tmp) as a link to a folder elsewhere, and
before the sandbox resolved its scratch folders such a link refused every
sandboxed run at start-up. CI makes the real /var/tmp a link on one leg and
sets ``TENX_REQUIRE_VAR_TMP`` to ``link`` there (``folder`` on the others),
so the whole suite runs through the link and this module fails if the leg
does not have it. The real-sandbox test uses the computer's own /var/tmp
and the sandbox exactly as the runner makes it.
"""

import os
import subprocess
import tempfile
import unittest
import uuid
from pathlib import Path

from tenx.sandbox import Bubblewrap, Mounts, SandboxError, check, default_sandbox

REQUIRE = "TENX_REQUIRE_VAR_TMP"
VAR_TMP = Path("/var/tmp")


def var_tmp_problems(required: str, folder: Path = VAR_TMP, tmp: Path = Path("/tmp")) -> list[str]:
    """Why ``folder`` is not what ``required`` asks for; empty if it is.

    ``link`` asks for the case that refused every run: an absolute link to
    a folder that is neither ``tmp`` nor inside it (the sandbox empties
    ``tmp`` anyway, and bubblewrap followed a relative link even before).
    """
    if required not in ("folder", "link"):
        return [f"{REQUIRE} is {required!r}, not folder or link"]
    if required == "folder":
        if folder.is_symlink():
            return [f"{folder} is a link to {os.readlink(folder)}"]
        if not folder.is_dir():
            return [f"{folder} is not a folder"]
        return []
    if not folder.is_symlink():
        return [f"{folder} is not a link"]
    value = os.readlink(folder)
    if not os.path.isabs(value):
        return [f"{folder} is a relative link ({value})"]
    target = folder.resolve()
    real_tmp = tmp.resolve()
    if not target.is_dir():
        return [f"{folder} leads to {target}, which is not a folder"]
    if target == real_tmp or real_tmp in target.parents:
        return [f"{folder} leads to {target}, which the sandbox empties as {tmp}"]
    return []


class VarTmpProblemsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.tmp = self.root / "tmp"
        self.elsewhere = self.root / "srv" / "var-tmp"
        self.tmp.mkdir()
        self.elsewhere.mkdir(parents=True)
        self.var_tmp = self.root / "var-tmp"

    def problems(self, required: str) -> list[str]:
        return var_tmp_problems(required, self.var_tmp, self.tmp)

    def test_a_folder_is_a_folder_and_not_a_link(self):
        self.var_tmp.mkdir()
        self.assertEqual(self.problems("folder"), [])
        self.assertEqual(self.problems("link"), [f"{self.var_tmp} is not a link"])

    def test_an_absolute_link_elsewhere_is_a_link_and_not_a_folder(self):
        self.var_tmp.symlink_to(self.elsewhere)
        self.assertEqual(self.problems("link"), [])
        self.assertEqual(self.problems("folder"), [f"{self.var_tmp} is a link to {self.elsewhere}"])

    def test_a_relative_link_is_named(self):
        self.var_tmp.symlink_to("srv/var-tmp")
        self.assertEqual(
            self.problems("link"), [f"{self.var_tmp} is a relative link (srv/var-tmp)"]
        )

    def test_a_link_to_tmp_or_inside_it_is_named(self):
        inside = self.tmp / "var"
        inside.mkdir()
        for target in (self.tmp, inside):
            with self.subTest(str(target)):
                self.var_tmp.unlink(missing_ok=True)
                self.var_tmp.symlink_to(target)
                self.assertEqual(
                    self.problems("link"),
                    [f"{self.var_tmp} leads to {target}, which the sandbox empties as {self.tmp}"],
                )

    def test_a_dangling_link_or_a_missing_folder_is_named(self):
        self.assertEqual(self.problems("folder"), [f"{self.var_tmp} is not a folder"])
        self.var_tmp.symlink_to(self.root / "gone")
        self.assertEqual(
            self.problems("link"),
            [f"{self.var_tmp} leads to {self.root / 'gone'}, which is not a folder"],
        )

    def test_another_word_is_named(self):
        self.assertEqual(self.problems("symlink"), [f"{REQUIRE} is 'symlink', not folder or link"])


class VarTmpTest(unittest.TestCase):
    def test_var_tmp_is_what_was_asked_for(self):
        required = os.environ.get(REQUIRE)
        if not required:
            self.skipTest(f"{REQUIRE} is not set")
        self.assertEqual(var_tmp_problems(required), [])


class VarTmpLinkRealTest(unittest.TestCase):
    """The runner's own sandbox on this computer's /var/tmp, when it is a link."""

    def setUp(self):
        if not VAR_TMP.is_symlink():
            if os.environ.get(REQUIRE) == "link":
                self.fail(f"{VAR_TMP} is not a link")
            self.skipTest(f"{VAR_TMP} is not a link here")
        try:
            self.sandbox = default_sandbox()
        except SandboxError:
            if os.environ.get("TENX_REQUIRE_SANDBOX"):
                raise
            self.skipTest("bubblewrap is not available here")
        self.assertIsInstance(self.sandbox, Bubblewrap)
        self.target = VAR_TMP.resolve()
        name = f"tenx-var-tmp-{uuid.uuid4().hex}"
        self.computers = self.target / name
        self.computers.write_text("kept\n", encoding="utf-8")
        self.addCleanup(self.computers.unlink)
        self.made = self.target / f"{name}-made"
        self.addCleanup(self.made.unlink, missing_ok=True)
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.work = Path(work.name)

    def run_in(self, script: str) -> str:
        command = self.sandbox.command(["sh", "-c", script], Mounts(workspace=self.work))
        finished = subprocess.run(command, capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(finished.returncode, 0, finished.stderr)
        return finished.stdout

    def test_the_start_up_check_passes(self):
        check(self.sandbox)

    def test_var_tmp_is_an_empty_writable_folder_kept_apart(self):
        seen = self.run_in(
            f"ls -A {VAR_TMP}; echo made > {VAR_TMP}/{self.made.name} && "
            f"cat {VAR_TMP}/{self.made.name}"
        )
        self.assertEqual(seen, "made\n")
        self.assertEqual(self.computers.read_text(encoding="utf-8"), "kept\n")
        self.assertFalse(self.made.exists())

    def test_the_look_watches_where_the_link_leads(self):
        self.assertIn(self.target, self.sandbox.memory_folders())
        self.assertNotIn(VAR_TMP, self.sandbox.memory_folders())


if __name__ == "__main__":
    unittest.main()
