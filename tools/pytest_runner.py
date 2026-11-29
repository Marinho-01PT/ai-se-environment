"""Run the generated tests of a project in its own virtual environment.

- `ensure_venv`: creates workspace/<project>/.venv (gitignored) and installs
  src/requirements.txt plus pytest. A stamp file skips the install while the requirements
  are unchanged. Only ever called on an explicit developer action, because it downloads
  the packages the code plan names from PyPI.
- `run_pytest`: runs pytest on tests/ as a subprocess (cwd = project, PYTHONPATH = src,
  timeout) and returns a structured `TestRun` parsed from a JUnit XML report.
Generated code runs locally with the developer's permissions; it is never imported into
the tool's own process.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

VENV_DIR = ".venv"
STAMP_FILE = ".aise-requirements.sha256"
REPORT_DIR = ".aise"
INSTALL_TIMEOUT_S = 900
TEST_TIMEOUT_S = 300
MAX_OUTPUT_CHARS = 20_000
TEST_EXTRAS = ["pytest>=8,<10"]
FRAMEWORK_EXTRAS = {"fastapi": ["httpx>=0.27"]}   # FastAPI's TestClient needs httpx


class EnvironmentSetupError(RuntimeError):
    """Creating the venv or installing packages failed."""

    def __init__(self, message: str, output: str = ""):
        super().__init__(message)
        self.output = output


@dataclass
class TestCase:
    __test__ = False  # not a pytest test class
    nodeid: str                 # tests/test_x.py::test_name
    file: str                   # tests/test_x.py
    name: str
    outcome: str                # passed | failed | error | skipped
    message: str = ""
    details: str = ""           # traceback (short)
    duration: float = 0.0


@dataclass
class TestRun:
    __test__ = False  # not a pytest test class
    passed: int = 0
    failed: int = 0
    errors: int = 0
    skipped: int = 0
    duration: float = 0.0
    exit_code: int | None = None
    timed_out: bool = False
    output: str = ""
    cases: list[TestCase] = field(default_factory=list)

    @property
    def total(self) -> int:
        return self.passed + self.failed + self.errors + self.skipped

    @property
    def green(self) -> bool:
        """All collected tests passed (and at least one ran)."""
        return (not self.timed_out and self.failed == 0 and self.errors == 0
                and self.passed > 0 and self.exit_code == 0)

    def failures(self) -> list[TestCase]:
        return [c for c in self.cases if c.outcome in ("failed", "error")]


# ---------------------------------------------------------------- environment
def venv_python(project_dir: Path) -> Path:
    base = Path(project_dir) / VENV_DIR
    return base / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def requirements_for(requirements_text: str, framework: str | None) -> list[str]:
    lines = [ln.strip() for ln in requirements_text.splitlines()
             if ln.strip() and not ln.strip().startswith("#")]
    return lines + TEST_EXTRAS + FRAMEWORK_EXTRAS.get(framework or "", [])


def _stamp(packages: list[str]) -> str:
    return hashlib.sha256("\n".join(sorted(packages)).encode()).hexdigest()


def venv_ready(project_dir: Path, packages: list[str]) -> bool:
    stamp = Path(project_dir) / VENV_DIR / STAMP_FILE
    return (venv_python(project_dir).exists() and stamp.exists()
            and stamp.read_text(encoding="utf-8").strip() == _stamp(packages))


def _run(cmd: list[str], cwd: Path, timeout: int) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout,
                          encoding="utf-8", errors="replace")


def ensure_venv(project_dir: Path, packages: list[str], progress=lambda _: None) -> Path:
    """Create/update the project venv so `packages` are installed. Returns its python."""
    project_dir = Path(project_dir)
    python = venv_python(project_dir)
    if venv_ready(project_dir, packages):
        return python
    try:
        if not python.exists():
            progress("Creating the virtual environment...")
            res = _run([sys.executable, "-m", "venv", VENV_DIR], project_dir, INSTALL_TIMEOUT_S)
            if res.returncode != 0:
                raise EnvironmentSetupError("Creating the virtual environment failed.",
                                            res.stdout + res.stderr)
        progress(f"Installing {len(packages)} package(s)...")
        res = _run([str(python), "-m", "pip", "install", "--disable-pip-version-check",
                    "-q", *packages], project_dir, INSTALL_TIMEOUT_S)
        if res.returncode != 0:
            raise EnvironmentSetupError("Installing the packages failed (see the output).",
                                        (res.stdout + res.stderr)[-MAX_OUTPUT_CHARS:])
    except subprocess.TimeoutExpired as exc:
        raise EnvironmentSetupError("Setting up the environment timed out.") from exc
    (project_dir / VENV_DIR / STAMP_FILE).write_text(_stamp(packages), encoding="utf-8")
    return python


# ---------------------------------------------------------------- running tests
def _text(node: ET.Element | None) -> str:
    if node is None:
        return ""
    return (node.text or "").strip()


def parse_junit(xml_text: str) -> list[TestCase]:
    cases: list[TestCase] = []
    root = ET.fromstring(xml_text)
    for tc in root.iter("testcase"):
        classname = tc.get("classname", "")
        name = tc.get("name", "")
        file = tc.get("file") or (classname.split(".")[0] + ".py" if classname else "")
        parts = classname.split(".")
        module_parts = [p for p in parts if not p[:1].isupper()]   # drop test classes
        if module_parts:
            file = "/".join(module_parts) + ".py"
        cls = [p for p in parts if p[:1].isupper()]
        nodeid = f"{file}::{'::'.join(cls + [name])}"
        outcome, message, details = "passed", "", ""
        for tag in ("failure", "error", "skipped"):
            node = tc.find(tag)
            if node is not None:
                outcome = {"failure": "failed", "error": "error", "skipped": "skipped"}[tag]
                message = node.get("message", "")[:500]
                details = _text(node)[-3000:]
                break
        cases.append(TestCase(nodeid, file, name, outcome, message, details,
                              float(tc.get("time", 0) or 0)))
    return cases


def run_pytest(project_dir: Path, python: Path | str | None = None,
               timeout: int = TEST_TIMEOUT_S) -> TestRun:
    """Run tests/ of the project with `python` (default: the project venv)."""
    project_dir = Path(project_dir)
    python = str(python or venv_python(project_dir))
    report = project_dir / REPORT_DIR / "junit.xml"
    report.parent.mkdir(exist_ok=True)
    report.unlink(missing_ok=True)
    # Own empty config and rootdir: otherwise pytest finds the tool's pytest.ini above the
    # project, and the reported test paths no longer match the test plan.
    config = report.parent / "pytest.ini"
    config.write_text("[pytest]\n", encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": str(project_dir / "src"), "PYTHONDONTWRITEBYTECODE": "1",
           "PYTHONIOENCODING": "utf-8"}
    cmd = [python, "-m", "pytest", "tests", "-q", "-rfE", "--tb=short", "-p", "no:cacheprovider",
           "-c", str(config), f"--rootdir={project_dir}", f"--junitxml={report}", "-o", "junit_family=xunit1"]
    start = time.monotonic()
    try:
        res = subprocess.run(cmd, cwd=project_dir, env=env, capture_output=True, text=True,
                             timeout=timeout, encoding="utf-8", errors="replace")
    except subprocess.TimeoutExpired as exc:
        out = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
        return TestRun(timed_out=True, duration=time.monotonic() - start,
                       output=(out + f"\n[timed out after {timeout} s]")[-MAX_OUTPUT_CHARS:])
    run = TestRun(exit_code=res.returncode, duration=time.monotonic() - start,
                  output=(res.stdout + res.stderr)[-MAX_OUTPUT_CHARS:])
    if report.exists():
        try:
            run.cases = parse_junit(report.read_text(encoding="utf-8"))
        except ET.ParseError:
            run.cases = []
    outcomes = [c.outcome for c in run.cases]
    run.passed, run.failed = outcomes.count("passed"), outcomes.count("failed")
    run.errors, run.skipped = outcomes.count("error"), outcomes.count("skipped")
    if not run.cases and res.returncode not in (0, 5):
        run.errors = 1   # collection error or crash before any test ran
    return run
