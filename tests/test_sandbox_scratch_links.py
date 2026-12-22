"""Folders the sandbox empties that are links on the computer.

bubblewrap cannot mount over a link whose target is absolute (it resolves
it from its own root while it sets up), and the runner's look reads an
absolute link through /proc/<pid>/root from its own root. So each such
folder is emptied where it really is. The paths each command line should
name are written out by hand below, not worked out by resolving.
"""

import os
import tempfile
import unittest
from pathlib import Path

from test_sandbox import mounted

from tenx.sandbox import Bubblewrap, Mounts, SandboxError


class ScratchLinkCommandTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "home"
        self.work = self.root / "work"
        self.target = self.root / "real-var-tmp"
        self.tmp = self.root / "tmp"
        for folder in (self.home, self.work, self.target, self.tmp):
            folder.mkdir()

    def link(self, name: str, value: str) -> Path:
        path = self.root / name
        os.symlink(value, path)
        return path

    def command(self, scratch=(), covered=(), **mounts) -> list[str]:
        sandbox = Bubblewrap("bwrap", home=self.home, scratch=scratch, covered=covered, sockets=())
        return sandbox.command(["true"], Mounts(workspace=self.work, **mounts))

    def emptied(self, arguments: list[str]) -> list[str]:
        return [item[1] for item in mounted(arguments) if item[0] == "--tmpfs"]

    def test_an_absolute_link_is_emptied_where_it_leads(self):
        var_tmp = self.link("var-tmp", str(self.target))
        found = self.emptied(self.command(scratch=(self.tmp, var_tmp)))
        self.assertIn(str(self.root) + "/real-var-tmp", found)
        self.assertNotIn(str(var_tmp), found)

    def test_a_relative_link_is_emptied_where_it_leads(self):
        var_tmp = self.link("var-tmp", "real-var-tmp")
        found = self.emptied(self.command(scratch=(var_tmp,)))
        self.assertIn(str(self.root) + "/real-var-tmp", found)
        self.assertNotIn(str(var_tmp), found)

    def test_a_link_to_a_folder_already_emptied_gives_one_mount(self):
        # /var/tmp -> /tmp, as some computers have it.
        var_tmp = self.link("var-tmp", str(self.tmp))
        arguments = self.command(scratch=(self.tmp, var_tmp))
        self.assertEqual(self.emptied(arguments).count(str(self.root) + "/tmp"), 1)
        self.assertNotIn(str(var_tmp), self.emptied(arguments))

    def test_an_emptied_link_stays_writable_and_sized(self):
        var_tmp = self.link("var-tmp", str(self.target))
        sandbox = Bubblewrap(
            "bwrap",
            home=self.home,
            scratch=(var_tmp,),
            covered=(),
            sockets=(),
            memory_folder_size=4096,
        )
        found = mounted(sandbox.command(["true"], Mounts(workspace=self.work)))
        at = found.index(("--tmpfs", str(self.root) + "/real-var-tmp"))
        self.assertEqual(found[at - 1], ("--size", "4096"))
        self.assertNotIn(("--remount-ro", str(self.root) + "/real-var-tmp"), found)

    def test_a_covered_link_is_emptied_and_made_read_only_where_it_leads(self):
        covered = self.link("run-user", str(self.target))
        found = mounted(self.command(covered=(covered,)))
        self.assertIn(("--tmpfs", str(self.root) + "/real-var-tmp"), found)
        self.assertIn(("--remount-ro", str(self.root) + "/real-var-tmp"), found)
        self.assertNotIn(("--tmpfs", str(covered)), found)

    def test_a_link_that_leads_nowhere_is_left_alone(self):
        var_tmp = self.link("var-tmp", str(self.root / "missing"))
        arguments = self.command(scratch=(var_tmp,))
        self.assertNotIn(str(var_tmp), self.emptied(arguments))
        self.assertNotIn(str(self.root) + "/missing", self.emptied(arguments))

    def test_a_shown_folder_that_holds_where_the_link_leads_is_refused(self):
        # Mounted after the emptied folders, it would show the computer's
        # own scratch folder again.
        data = self.root / "data"
        (data / "tmp").mkdir(parents=True)
        var_tmp = self.link("var-tmp", str(data / "tmp"))
        with self.assertRaisesRegex(SandboxError, "which the agent must not see"):
            self.command(scratch=(var_tmp,), read_only=(data,))


class ScratchLinkMemoryFoldersTest(unittest.TestCase):
    def test_each_folder_is_named_where_it_leads_and_once(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            for name in ("home", "tmp", "real-var-tmp"):
                (root / name).mkdir()
            os.symlink(str(root / "real-var-tmp"), root / "var-tmp")
            os.symlink("tmp", root / "tmp-again")
            sandbox = Bubblewrap(
                "bwrap",
                home=root / "home",
                scratch=(root / "tmp", root / "var-tmp", root / "tmp-again"),
            )
            self.assertEqual(
                sandbox.memory_folders(),
                (
                    Path(folder).resolve() / "home",
                    Path(folder).resolve() / "tmp",
                    Path(folder).resolve() / "real-var-tmp",
                    Path("/dev/shm"),
                ),
            )


if __name__ == "__main__":
    unittest.main()
