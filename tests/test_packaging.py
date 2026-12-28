"""The built package holds every module of the source tree, and says which Python it needs."""

import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def requires_python() -> str:
    """The package's ``requires-python``, as ``pyproject.toml`` gives it."""
    with open(ROOT / "pyproject.toml", "rb") as file:
        return tomllib.load(file)["project"]["requires-python"]


def source_modules() -> set[str]:
    """Every Python file under ``tenx/``, as a path inside the package."""
    return {
        path.relative_to(ROOT).as_posix()
        for path in (ROOT / "tenx").rglob("*.py")
        if "__pycache__" not in path.parts
    }


class WheelTest(unittest.TestCase):
    def test_wheel_holds_every_module(self):
        with tempfile.TemporaryDirectory() as folder:
            # Built from a copy, so that an earlier build left in the tree cannot
            # add files of its own to the wheel.
            source = Path(folder) / "source"
            source.mkdir()
            for name in ("pyproject.toml", "README.md", "LICENSE"):
                shutil.copy2(ROOT / name, source / name)
            shutil.copytree(
                ROOT / "tenx", source / "tenx", ignore=shutil.ignore_patterns("__pycache__")
            )
            built = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "pip",
                    "wheel",
                    "--no-deps",
                    "-q",
                    "-w",
                    folder,
                    str(source),
                ],
                capture_output=True,
                text=True,
                check=False,
                timeout=300,
            )
            self.assertEqual(built.returncode, 0, built.stderr)
            (wheel,) = Path(folder).glob("tenx-*.whl")
            with zipfile.ZipFile(wheel) as archive:
                packaged = {name for name in archive.namelist() if name.startswith("tenx/")}
                (metadata,) = [n for n in archive.namelist() if n.endswith(".dist-info/METADATA")]
                lines = archive.read(metadata).decode("utf-8").splitlines()
        self.assertIn(f"Requires-Python: {requires_python()}", lines)
        expected = source_modules()
        self.assertIn("tenx/adapters/duckdb.py", expected)
        self.assertEqual(packaged, expected)


class PythonFloorTest(unittest.TestCase):
    """The oldest Python the package supports is the one named everywhere, and CI tests it."""

    def floor(self) -> str:
        found = re.fullmatch(r">=(3\.\d+)", requires_python())
        self.assertIsNotNone(found, requires_python())
        return found.group(1)

    def test_the_floor_is_the_oldest_python_ci_runs_the_tests_on(self):
        workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        named = re.findall(r'^\s*-?\s*python(?:-version)?: "(3\.\d+)"', workflow, re.MULTILINE)
        self.assertIn(self.floor(), named)
        oldest = min(named, key=lambda version: tuple(map(int, version.split("."))))
        self.assertEqual(oldest, self.floor())

    def test_the_readme_and_contributing_guide_name_the_floor(self):
        for name in ("README.md", "CONTRIBUTING.md"):
            text = (ROOT / name).read_text(encoding="utf-8")
            with self.subTest(name):
                self.assertIn(f"Python {self.floor()} or later", text)
                self.assertEqual(len(re.findall(r"Python 3\.\d+ or later", text)), 1)

    def test_the_readme_and_contributing_guide_say_free_threaded_builds_are_refused(self):
        for name in ("README.md", "CONTRIBUTING.md"):
            text = " ".join((ROOT / name).read_text(encoding="utf-8").split())
            with self.subTest(name):
                self.assertIn("Free-threaded builds", text)
                self.assertIn("`python3.14t`) are not supported", text)
                self.assertIn(
                    "`make install` and `make install-oldest` refuse one"
                    if name == "CONTRIBUTING.md"
                    else "`make install` refuses one",
                    text,
                )

    def test_ruff_reads_the_code_as_the_floor_runs_it(self):
        with open(ROOT / "pyproject.toml", "rb") as file:
            target = tomllib.load(file)["tool"]["ruff"]["target-version"]
        self.assertEqual(target, "py" + self.floor().replace(".", ""))


def classified_pythons() -> list[str]:
    """The Python versions the package's classifiers name, such as 3.14."""
    with open(ROOT / "pyproject.toml", "rb") as file:
        classifiers = tomllib.load(file)["project"]["classifiers"]
    prefix = "Programming Language :: Python :: "
    return [
        name.removeprefix(prefix)
        for name in classifiers
        if name.startswith(prefix) and re.fullmatch(r"3\.\d+", name.removeprefix(prefix))
    ]


def minor(version: str) -> int:
    """The minor number of a Python version such as 3.14."""
    major, number = version.split(".")
    assert major == "3", version
    return int(number)


class PythonLegTest(unittest.TestCase):
    """Each Python the package says it supports has one CI leg, which proves it runs on it."""

    def test_the_classifiers_name_the_pythons_ci_tests(self):
        legs = sorted(python for python, *_ in ci_test_legs())
        self.assertEqual(sorted(classified_pythons()), legs)

    def test_each_python_from_the_floor_has_one_leg(self):
        legs = sorted((minor(python) for python, *_ in ci_test_legs()))
        floor = minor(requires_python().removeprefix(">="))
        self.assertEqual(legs, list(range(floor, floor + len(legs))))

    def test_the_main_leg_runs_the_newest_python(self):
        legs = ci_test_legs()
        main = [python for python, check, *_ in legs if check == "test"]
        self.assertEqual(main, [max((python for python, *_ in legs), key=minor)])

    def test_each_leg_requires_its_python(self):
        workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        self.assertIn("python-version: ${{ matrix.python }}", workflow)
        self.assertIn("TENX_REQUIRE_PYTHON: ${{ matrix.python }}", workflow)


def dependencies() -> list[str]:
    """The package's own and its install extras' dependencies, as written."""
    with open(ROOT / "pyproject.toml", "rb") as file:
        project = tomllib.load(file)["project"]
    extras = project["optional-dependencies"]
    return project["dependencies"] + extras["pipeline"] + extras["graph"]


def floor_of(requirement: str) -> tuple[str, str | None]:
    """A requirement's name and the lowest version it allows, or None."""
    name = re.match(r"[A-Za-z0-9_.-]+", requirement).group(0).lower()
    found = re.search(r"(?:>=|~=|==)\s*([0-9][0-9.]*)", requirement)
    return name, found.group(1) if found else None


def floors_on(python: str) -> dict[str, list[str | None]]:
    """Each dependency's floors on one Python (X.Y), from the requirements that apply there."""
    from packaging.requirements import Requirement

    environment = {"python_version": python, "python_full_version": f"{python}.0"}
    floors: dict[str, list[str | None]] = {}
    for requirement in dependencies():
        marker = Requirement(requirement).marker
        if marker is None or marker.evaluate(environment):
            name, floor = floor_of(requirement)
            floors.setdefault(name, []).append(floor)
    return floors


def version_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def ci_test_legs() -> list[tuple[str, str, str, str, str]]:
    """CI's test legs as (python, check, install, runner, machine), as the workflow names them."""
    return [leg[:5] for leg in ci_test_legs_with_bwrap()]


def ci_test_legs_with_bwrap() -> list[tuple[str, str, str, str, str, str]]:
    """CI's test legs as (python, check, install, runner, machine, bwrap)."""
    return [leg[:6] for leg in ci_test_legs_in_full()]


def ci_test_legs_in_full() -> list[tuple[str, str, str, str, str, str, str]]:
    """CI's test legs as (python, check, install, runner, machine, bwrap, var_tmp)."""
    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    return re.findall(
        r'- python: "(3\.\d+)"\n\s+check: (.+)\n\s+install: (\S+)\n'
        r"\s+runner: (\S+)\n\s+machine: (\S+)\n\s+bwrap: (\S+)\n\s+var_tmp: (\S+)\n",
        workflow,
    )


class MachineLegTest(unittest.TestCase):
    """CI runs the whole suite on each machine the sandbox's filter is written for."""

    def test_each_leg_names_the_machine_its_runner_is(self):
        machines = {"ubuntu-latest": "x86_64", "ubuntu-24.04-arm": "aarch64"}
        legs = ci_test_legs()
        self.assertEqual(len(legs), 4)
        for _python, check, _install, runner, machine in legs:
            with self.subTest(check):
                self.assertEqual(machines.get(runner), machine)

    def test_every_machine_with_a_filter_has_a_leg(self):
        from tenx.seccomp import MACHINES

        named = {machine for *_, machine in ci_test_legs()}
        self.assertEqual(named, {"x86_64", "aarch64"})
        self.assertEqual({MACHINES[machine] for machine in named}, set(MACHINES.values()))

    def test_the_arm64_leg_runs_the_whole_suite_on_its_machine(self):
        workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        self.assertIn(
            ("3.12", "test on arm64", "install", "ubuntu-24.04-arm", "aarch64"), ci_test_legs()
        )
        self.assertIn("runs-on: ${{ matrix.runner }}", workflow)
        self.assertIn("TENX_REQUIRE_MACHINE: ${{ matrix.machine }}", workflow)

    def test_one_leg_runs_the_whole_suite_with_setuid_bubblewrap(self):
        workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        legs = ci_test_legs_with_bwrap()
        self.assertEqual(
            [leg for leg in legs if leg[5] != "plain"],
            [
                (
                    "3.13",
                    "test with setuid bubblewrap",
                    "install",
                    "ubuntu-latest",
                    "x86_64",
                    "setuid",
                )
            ],
        )
        self.assertIn(
            "        if: matrix.bwrap == 'setuid'\n        run: sudo chmod u+s /usr/bin/bwrap\n",
            workflow,
        )
        self.assertIn("TENX_REQUIRE_BWRAP: ${{ matrix.bwrap }}", workflow)

    def test_one_leg_runs_the_whole_suite_with_var_tmp_a_link(self):
        workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        legs = ci_test_legs_in_full()
        self.assertEqual(len(legs), 4)
        self.assertEqual(
            [leg[1] for leg in legs if leg[6] != "folder"],
            ["test on arm64"],
        )
        self.assertEqual({leg[6] for leg in legs}, {"folder", "link"})
        step = re.search(
            r"        if: matrix\.var_tmp == 'link'\n        run: \|\n((?:          .*\n)+)",
            workflow,
        )
        self.assertIsNotNone(step)
        lines = step.group(1).split("\n")
        self.assertIn("          sudo ln -s /srv/var-tmp /var/tmp", lines)
        self.assertLess(workflow.index(step.group(0)), workflow.index("run: make test-parallel"))
        self.assertIn("TENX_REQUIRE_VAR_TMP: ${{ matrix.var_tmp }}", workflow)


class DependencyFloorTest(unittest.TestCase):
    """Every dependency names the oldest version it works with."""

    def test_every_dependency_has_a_lower_bound(self):
        # So that the oldest allowed versions can be installed and tested; a
        # dependency without a floor would be installed at its first release.
        for requirement in dependencies():
            with self.subTest(requirement):
                self.assertIsNotNone(floor_of(requirement)[1])

    def test_duckdb_is_at_least_two(self):
        # The contract's counting confines DuckDB with settings older
        # versions lack (allowed_directories from 1.2), and every test
        # runs on 2.0.
        floors = dict(floor_of(requirement) for requirement in dependencies())
        self.assertEqual(floors["duckdb"], "2.0")

    def test_ci_tests_the_oldest_versions_on_the_oldest_python(self):
        workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        legs = ci_test_legs()
        self.assertEqual(
            {(python, install, runner) for python, _check, install, runner, _machine in legs},
            {
                ("3.14", "install", "ubuntu-latest"),
                (requires_python().removeprefix(">="), "install-oldest", "ubuntu-latest"),
                ("3.12", "install", "ubuntu-24.04-arm"),
                ("3.13", "install", "ubuntu-latest"),
            },
        )
        self.assertIn("run: make ${{ matrix.install }}", workflow)
        makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
        target = re.search(r"^install-oldest:.*\n((?:\t.*\n)+)", makefile, re.MULTILINE)
        self.assertIsNotNone(target)
        recipe = target.group(1).replace("\\\n", " ")
        self.assertRegex(recipe, r"uv pip install .*--resolution lowest-direct")
        self.assertIn('-e ".[pipeline,graph]"', recipe)

    def test_the_oldest_versions_install_on_every_other_python_in_ci(self):
        # The oldest leg tests the floors on the oldest Python; a step before
        # its tests installs them on each other Python the package supports
        # and runs the tests of the code that uses Pydantic and LangGraph.
        workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        step = re.search(
            r"- name: Install the oldest versions on the other Pythons\n(?:\s+#.*\n)*"
            r"\s+if: matrix.install == 'install-oldest'\n\s+run: \|\n((?:\s{10}.*\n)+)",
            workflow,
        )
        self.assertIsNotNone(step)
        script = step.group(1)
        listed = re.search(r"for python in ([0-9. ]+); do", script)
        self.assertIsNotNone(listed)
        floor = requires_python().removeprefix(">=")
        others = sorted(set(classified_pythons()) - {floor}, key=version_key)
        self.assertEqual(listed.group(1).split(), others)
        self.assertRegex(script, r"uv pip install .*\\\n\s+--resolution lowest-direct")
        self.assertIn('-e ".[pipeline,graph]"', script)
        self.assertIn('PYTHONPATH=tests "$venv/bin/python" -m unittest', script)
        for module in ("test_domain", "test_graph_state", "test_graph_checkpoints"):
            self.assertIn(f" {module} ", script)
        self.assertLess(workflow.index(step.group(0)), workflow.index("run: make test-parallel"))

    def supported_and_next(self) -> list[str]:
        # Every Python the classifiers name, and the one after the newest,
        # which the package does not refuse either.
        pythons = sorted(classified_pythons(), key=version_key)
        major, newest = version_key(pythons[-1])
        return [*pythons, f"{major}.{newest + 1}"]

    def test_each_dependency_has_one_floor_on_every_python(self):
        # Floors that change with Python are written as one requirement per
        # range of Pythons: on each Python exactly one of them applies.
        names = None
        for python in self.supported_and_next():
            with self.subTest(python):
                floors = floors_on(python)
                for name, found in floors.items():
                    self.assertEqual(len(found), 1, (name, found))
                    self.assertIsNotNone(found[0], name)
                names = names or set(floors)
                self.assertEqual(set(floors), names)

    def test_pydantic_floor_is_its_first_release_with_wheels_for_each_python(self):
        # pydantic-core has no wheels for 3.13 before Pydantic 2.8 or for
        # 3.14 before 2.12, and older ones cannot be built for them, so a
        # lower floor there could not be installed and tested.
        expected = {"3.11": "2.7", "3.12": "2.7", "3.13": "2.8", "3.14": "2.12"}
        for python in self.supported_and_next():
            with self.subTest(python):
                floor = floors_on(python)["pydantic"][0]
                self.assertEqual(floor, expected.get(python, expected["3.14"]))

    def test_no_floor_falls_as_python_rises(self):
        pythons = self.supported_and_next()
        for name in floors_on(pythons[0]):
            found = [floors_on(python)[name][0] for python in pythons]
            with self.subTest(name):
                self.assertEqual(found, sorted(found, key=version_key))

    def test_floors_are_read_as_written(self):
        self.assertEqual(floor_of("duckdb>=2.0"), ("duckdb", "2.0"))
        self.assertEqual(floor_of("pydantic<3; python_version >= '3.14'"), ("pydantic", None))
        self.assertEqual(
            floor_of("pydantic>=2.12,<3; python_version >= '3.14'"), ("pydantic", "2.12")
        )
        self.assertEqual(floor_of("dbt-core~=1.12"), ("dbt-core", "1.12"))
        self.assertEqual(floor_of("langgraph>=1.2.18,<1.3"), ("langgraph", "1.2.18"))
        self.assertEqual(floor_of("pydantic<3"), ("pydantic", None))


if __name__ == "__main__":
    unittest.main()
