"""The pytest runner: JUnit parsing, real subprocess runs, venv stamp logic."""

import subprocess
import sys

from tools import pytest_runner as runner

JUNIT = """<?xml version="1.0" encoding="utf-8"?>
<testsuites><testsuite name="pytest" tests="3">
<testcase classname="tests.test_a" name="test_ok" time="0.01"/>
<testcase classname="tests.test_a.TestGroup" name="test_bad" time="0.02">
  <failure message="AssertionError: assert 1 == 2">tests/test_a.py:9: AssertionError</failure>
</testcase>
<testcase classname="tests.test_b" name="test_skip" time="0"><skipped message="later"/></testcase>
</testsuite></testsuites>"""


def test_parse_junit():
    cases = runner.parse_junit(JUNIT)
    assert [(c.nodeid, c.outcome) for c in cases] == [
        ("tests/test_a.py::test_ok", "passed"),
        ("tests/test_a.py::TestGroup::test_bad", "failed"),
        ("tests/test_b.py::test_skip", "skipped")]
    assert cases[1].message == "AssertionError: assert 1 == 2"
    assert "AssertionError" in cases[1].details


def make_project(tmp_path, test_source: str):
    (tmp_path / "src" / "pkg").mkdir(parents=True)
    (tmp_path / "src" / "pkg" / "__init__.py").write_text("")
    (tmp_path / "src" / "pkg" / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_calc.py").write_text(test_source)
    return tmp_path


def test_run_pytest_counts_results_and_uses_src_on_path(tmp_path):
    project = make_project(tmp_path, "from pkg.calc import add\n\ndef test_ok():\n    assert add(1, 2) == 3\n"
                                     "\ndef test_bad():\n    assert add(1, 1) == 3\n")
    run = runner.run_pytest(project, sys.executable)
    assert (run.passed, run.failed, run.errors) == (1, 1, 0)
    assert not run.green and run.failures()[0].nodeid == "tests/test_calc.py::test_bad"
    assert not list(project.rglob("__pycache__"))


def test_collection_error_counts_as_error(tmp_path):
    project = make_project(tmp_path, "import does_not_exist\n\ndef test_x():\n    pass\n")
    run = runner.run_pytest(project, sys.executable)
    assert run.errors >= 1 and not run.green


def test_run_ignores_the_pytest_config_of_a_parent_folder(tmp_path):
    """Projects live below the tool's own pytest.ini; test paths must stay relative to the project."""
    (tmp_path / "pytest.ini").write_text("[pytest]\ntestpaths = tests\npythonpath = .\n")
    (tmp_path / "tool_module.py").write_text("")
    project = make_project(tmp_path / "workspace" / "My-App",
                           "import pytest\n\ndef test_bad():\n    assert False\n"
                           "\ndef test_isolated():\n    with pytest.raises(ImportError):\n"
                           "        import tool_module\n")
    run = runner.run_pytest(project, sys.executable)
    assert [c.file for c in run.cases] == ["tests/test_calc.py"] * 2
    assert [c.nodeid for c in run.failures()] == ["tests/test_calc.py::test_bad"]


def test_timeout_is_reported(tmp_path):
    project = make_project(tmp_path, "import time\n\ndef test_slow():\n    time.sleep(30)\n")
    run = runner.run_pytest(project, sys.executable, timeout=3)
    assert run.timed_out and not run.green


def test_ensure_venv_installs_once_per_requirements(tmp_path, monkeypatch):
    calls = []

    def fake_run(cmd, cwd, timeout):
        calls.append(cmd)
        if "venv" in cmd:
            py = runner.venv_python(tmp_path)
            py.parent.mkdir(parents=True)
            py.write_text("")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(runner, "_run", fake_run)
    pkgs = runner.requirements_for("flask>=3\n# comment\n", "fastapi")
    assert pkgs == ["flask>=3", "pytest>=8,<10", "httpx>=0.27"]
    runner.ensure_venv(tmp_path, pkgs)
    assert len(calls) == 2 and runner.venv_ready(tmp_path, pkgs)
    runner.ensure_venv(tmp_path, pkgs)                     # unchanged -> no new calls
    assert len(calls) == 2
    runner.ensure_venv(tmp_path, pkgs + ["requests"])      # changed -> install again
    assert len(calls) == 3 and "requests" in calls[-1]
