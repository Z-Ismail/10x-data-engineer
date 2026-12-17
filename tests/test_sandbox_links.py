"""Links on the way to this Python, made again inside the sandbox.

uv points a virtual environment's python at a link named for the minor
version, kept under the home folder, which the sandbox empties. The chains
below and the command lines they give are worked out by hand.
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tenx.sandbox import Bubblewrap, Mounts, path_links


class PathLinksTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        (self.root / "real" / "bin").mkdir(parents=True)
        (self.root / "real" / "bin" / "python3").write_text("", encoding="utf-8")

    def link(self, name: str, value: str) -> Path:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(value, path)
        return path

    def test_a_path_with_no_link_has_none(self):
        self.assertEqual(path_links(self.root / "real" / "bin" / "python3"), ())

    def test_an_absolute_link_to_a_file(self):
        target = str(self.root / "real" / "bin" / "python3")
        python = self.link("venv/bin/python", target)
        self.assertEqual(path_links(python), ((python, target),))

    def test_a_relative_link_then_a_folder_link_on_the_way(self):
        # venv/bin/python -> python3.11 -> <root>/minor/bin/python3, and
        # minor -> real, a link to a folder met part way along the path.
        python = self.link("venv/bin/python", "python3.11")
        exact = self.link("venv/bin/python3.11", str(self.root / "minor" / "bin" / "python3"))
        minor = self.link("minor", "real")
        self.assertEqual(
            path_links(python),
            (
                (python, "python3.11"),
                (exact, str(self.root / "minor" / "bin" / "python3")),
                (minor, "real"),
            ),
        )

    def test_a_link_to_a_link_and_a_parent_step(self):
        # a -> ../up/b, up/b -> c, up/c -> <root>/real
        first = self.link("here/a", "../up/b")
        second = self.link("up/b", "c")
        third = self.link("up/c", str(self.root / "real"))
        self.assertEqual(
            path_links(first / "bin" / "python3"),
            ((first, "../up/b"), (second, "c"), (third, str(self.root / "real"))),
        )
        self.assertTrue((first / "bin" / "python3").is_file())

    def test_a_loop_stops_after_forty_links(self):
        one = self.link("one", "two")
        self.link("two", "one")
        found = path_links(one)
        self.assertEqual(len(found), 40)
        self.assertEqual(found[:2], ((one, "two"), (self.root / "two", "one")))


class SymlinkInCommandTest(unittest.TestCase):
    """uv's layout under the sandbox's home folder: venv -> minor link -> patch folder."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "home"
        self.project = self.root / "work" / "project"
        self.project.mkdir(parents=True)
        pythons = self.home / ".local" / "share" / "uv" / "python"
        self.patch = pythons / "cpython-3.11.15-linux"
        (self.patch / "bin").mkdir(parents=True)
        (self.patch / "bin" / "python3.11").write_text("", encoding="utf-8")
        self.minor = pythons / "cpython-3.11-linux"
        os.symlink(self.patch, self.minor)
        self.venv = self.home / "venv"
        (self.venv / "bin").mkdir(parents=True)
        os.symlink("python3.11", self.venv / "bin" / "python")
        os.symlink(self.minor / "bin" / "python3.11", self.venv / "bin" / "python3.11")
        self.sandbox = Bubblewrap("bwrap", home=self.home, sockets=())

    def command(self, read_only: tuple[Path, ...]) -> list[str]:
        mounts = Mounts(workspace=self.project, read_only=read_only, hidden=())
        executable = str(self.venv / "bin" / "python")
        with mock.patch.object(sys, "executable", executable):
            return self.sandbox.command(["true"], mounts)

    def symlinks(self, arguments: list[str]) -> list[tuple[str, str]]:
        return [
            (arguments[i + 1], arguments[i + 2])
            for i, item in enumerate(arguments)
            if item == "--symlink"
        ]

    def test_the_minor_version_link_is_made_again_after_the_folders_put_back(self):
        arguments = self.command((self.venv, self.patch))
        self.assertEqual(self.symlinks(arguments), [(str(self.patch), str(self.minor))])
        at = arguments.index("--symlink")
        binds = [i for i, item in enumerate(arguments) if item == "--ro-bind" and i < at]
        self.assertEqual(arguments[binds[-1] + 1], str(self.patch))
        self.assertLess(at, arguments.index("--"))

    def test_no_link_when_what_it_leads_to_is_not_shown(self):
        self.assertEqual(self.symlinks(self.command((self.venv,))), [])

    def test_no_link_inside_a_folder_put_back(self):
        # The whole folder of Pythons is shown, so its link is there already;
        # the environment's own links are inside the environment.
        arguments = self.command((self.venv, self.minor.parent))
        self.assertEqual(self.symlinks(arguments), [])

    def test_no_link_outside_every_emptied_folder(self):
        # The test's files are under /tmp, itself emptied by default.
        sandbox = Bubblewrap(
            "bwrap", home=self.root / "elsewhere", scratch=(), covered=(), sockets=()
        )
        (self.root / "elsewhere").mkdir()
        mounts = Mounts(workspace=self.project, read_only=(self.venv, self.patch), hidden=())
        with mock.patch.object(sys, "executable", str(self.venv / "bin" / "python")):
            arguments = sandbox.command(["true"], mounts)
        self.assertNotIn("--symlink", arguments)


if __name__ == "__main__":
    unittest.main()
