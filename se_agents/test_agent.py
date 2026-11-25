"""P5 Test agent: derives pytest tests from the requirements and fixes failures.

Three kinds of calls:
1. `run_test_plan_agent` (structured): which test files to write: tests/conftest.py
   (fixtures, e.g. an app/test client on a temporary database), acceptance tests per use
   case (from the Given/When/Then criteria, through the framework's test client) and unit
   tests for domain/service classes. Every functional requirement must be covered by an
   acceptance test file.
2. `run_test_file_agent` (plain text, one call per file): the complete test module. Checked
   in code: syntax, at least one test, every planned requirement id referenced, imports of
   the project package resolve. One repair call, then TestGenerationError.
3. `run_triage_agent` (structured): for failing tests, decides per failure whether the code
   or the test is wrong and gives concrete fix instructions for at most 5 files.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from core.llm import LLMError, make_agent, run_structured_sync, run_text_sync
from se_agents.code_agent import CodePlan, code_spec, extract_code
from se_agents.requirements_agent import RequirementsReply
from tools.ast_parser import REQ_REF, internal_import_problems, syntax_error

MAX_TEST_FILES = 20
MAX_FIXES = 5
CONFTEST = "tests/conftest.py"
_TEST_PATH = re.compile(r"^tests/(test_[a-z0-9_]+|conftest)\.py$")

Text = Annotated[str, Field(min_length=1)]


class TestGenerationError(LLMError):
    """The model did not produce a valid test file after one repair attempt."""


    __test__ = False  # not a pytest test class


class _Model(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="ignore")


# ---------------------------------------------------------------- plan
class PlannedTest(_Model):
    __test__ = False  # not a pytest test class
    path: str = Field(description="tests/test_<topic>.py, or tests/conftest.py for fixtures.")
    kind: Literal["fixtures", "acceptance", "unit"]
    purpose: Text
    req_ids: list[str] = Field(default_factory=list, description="REQ-/NFR- ids tested here.")
    use_cases: list[str] = Field(default_factory=list)
    targets: list[str] = Field(default_factory=list,
                               description="Code files (paths relative to src/) under test.")


class TestPlan(_Model):


    __test__ = False  # not a pytest test class
    files: list[PlannedTest] = Field(min_length=2, max_length=MAX_TEST_FILES)

    def file(self, path: str) -> PlannedTest | None:
        return next((f for f in self.files if f.path == path), None)

    def order(self) -> list[PlannedTest]:
        """conftest.py first (every other file uses its fixtures)."""
        return sorted(self.files, key=lambda f: (f.path != CONFTEST, f.path))

    def _extra_problems(self) -> list[str]:
        return []

    @model_validator(mode="after")
    def _check(self) -> TestPlan:
        problems: list[str] = []
        paths = [f.path for f in self.files]
        if dupes := sorted({p for p in paths if paths.count(p) > 1}):
            problems.append(f"duplicate paths: {', '.join(dupes)}")
        if bad := [p for p in paths if not _TEST_PATH.match(p)]:
            problems.append(f"invalid test paths {bad} (use tests/test_<topic>.py or tests/conftest.py)")
        fixtures = [f for f in self.files if f.kind == "fixtures"]
        if [f.path for f in fixtures] != [CONFTEST]:
            problems.append(f"exactly one fixtures file is required: {CONFTEST}")
        if problems := problems + self._extra_problems():
            raise ValueError("; ".join(problems))
        return self


def plan_model_for_tests(spec: RequirementsReply, code_paths: list[str]) -> type[TestPlan]:
    known = {r.id for r in spec.functional} | {r.id for r in spec.non_functional}
    functional = [r.id for r in spec.functional]

    class TestPlanForProject(TestPlan):

        __test__ = False  # not a pytest test class
        model_config = ConfigDict(title="TestPlan")

        def _extra_problems(self) -> list[str]:
            problems = []
            ids = [(f.path, r) for f in self.files for r in f.req_ids]
            if unknown := sorted({f"{p}->{r}" for p, r in ids if r not in known}):
                problems.append(f"unknown requirement ids: {', '.join(unknown)}")
            covered = {r for f in self.files if f.kind == "acceptance" for r in f.req_ids}
            if missing := [r for r in functional if r not in covered]:
                problems.append(f"functional requirements without an acceptance test file: "
                                f"{', '.join(missing)}")
            targets = [(f.path, t) for f in self.files for t in f.targets]
            if bad := sorted({f"{p}->{t}" for p, t in targets if t not in code_paths}):
                problems.append(f"targets that are not planned code files: {', '.join(bad)}")
            return problems

    return TestPlanForProject


# ---------------------------------------------------------------- triage
class Fix(_Model):
    path: str = Field(description="tests/... for a test file, or a code path relative to src/.")
    target: Literal["code", "test"]
    reason: Text = Field(description="Why this file is wrong, citing the requirement.")
    instructions: Text = Field(description="Concrete change to make in this file.")


class FixPlan(_Model):
    analysis: Text = Field(description="2-4 sentences: root causes of the failures.")
    fixes: list[Fix] = Field(min_length=1, max_length=MAX_FIXES)

    def _extra_problems(self) -> list[str]:
        return []

    @model_validator(mode="after")
    def _check(self) -> FixPlan:
        problems = [f"{f.path}: target must be 'test' for files under tests/ and 'code' otherwise"
                    for f in self.fixes if (f.path.startswith("tests/")) != (f.target == "test")]
        paths = [f.path for f in self.fixes]
        if dupes := sorted({p for p in paths if paths.count(p) > 1}):
            problems.append(f"one fix per file: {', '.join(dupes)}")
        if problems := problems + self._extra_problems():
            raise ValueError("; ".join(problems))
        return self


def fix_plan_model_for(allowed_paths: list[str]) -> type[FixPlan]:
    class FixPlanForProject(FixPlan):
        model_config = ConfigDict(title="FixPlan")

        def _extra_problems(self) -> list[str]:
            bad = [f.path for f in self.fixes if f.path not in allowed_paths]
            return [f"unknown files {bad}; use only: {', '.join(allowed_paths)}"] if bad else []

    return FixPlanForProject


# ---------------------------------------------------------------- instructions
PLAN_INSTRUCTIONS = """\
You are a senior test engineer planning a pytest suite for generated Python code.

Plan:
- tests/conftest.py (kind "fixtures"): shared fixtures. Build the app with the app factory
  on a temporary database path (pytest's tmp_path) and provide the framework's test client;
  add factories for valid sample data. No tests in it.
- Acceptance test files (kind "acceptance"), one per use case or feature area, e.g.
  tests/test_create_event.py. Together they cover EVERY functional requirement (REQ-xxx),
  derived from its Given/When/Then acceptance criteria, exercised through the HTTP API with
  the test client (not through the browser).
- Unit test files (kind "unit") for domain and service classes with real logic
  (validation, recurrence, search), e.g. tests/test_event_unit.py.
- NFRs only where they can be checked deterministically in a unit test (e.g. the server
  binds to 127.0.0.1, data persists across a new app instance on the same file).
- targets: the code files (paths as in the code plan) each test file exercises.
- Do not plan tests for the JavaScript frontend. At most 12 files are usually enough.
"""

FILE_INSTRUCTIONS = """\
You are a senior test engineer writing ONE complete pytest module for generated Python code.

Rules:
- pytest only, plus the packages in the project's dependencies. Import the project as
  `from <package>.<module> import Name`, using only names shown in the given interfaces.
- Use the fixtures from tests/conftest.py (shown to you) instead of re-creating the app.
- Each test function checks one acceptance criterion or one behaviour. Its name says what
  it checks and its docstring starts with the requirement id(s), e.g.
  def test_rejects_empty_title(client):  \"\"\"REQ-002: an empty title is rejected.\"\"\"
- Assert the exact status codes, payload fields and error messages the requirements and
  the API interface define. Where the requirements are silent, assert only what the code's
  interface clearly promises.
- Deterministic: fixed dates in the future (e.g. 2030-01-07), no sleeping, no network, no
  dependence on the current time or on test order. Every test is independent.
- No test of the JavaScript frontend.
Reply with the module only, in ONE fenced ```python block.
"""

TRIAGE_INSTRUCTIONS = """\
You are a senior developer fixing a failing test suite. The tests were derived from the
requirements; the code was generated from the design. Either can be wrong.

For each failure decide:
- The CODE is wrong if it violates a requirement or acceptance criterion, or crashes.
- The TEST is wrong if it asserts something the requirements do not demand, uses an API the
  interface does not have, or has a setup/fixture mistake.
Group fixes per file (at most 5 files) and give concrete instructions (which function,
what to change, which exact value/message to use). Prefer the smallest change that makes
code and tests agree with the requirements. Never weaken a test so that it checks less than
the requirement demands.
"""


# ---------------------------------------------------------------- prompts
def _spec_subset(spec: RequirementsReply, req_ids: list[str]) -> dict:
    full = code_spec(spec)
    if not req_ids:
        return full
    full["functional"] = [r for r in full["functional"] if r["id"] in req_ids]
    full["non_functional"] = [r for r in full["non_functional"] if r["id"] in req_ids]
    return full


def _code_overview(plan: CodePlan) -> str:
    files = [{"path": f.path, "purpose": f.purpose, "classes": f.classes} for f in plan.files]
    return (f"package: {plan.package}, framework: {plan.framework}, "
            f"dependencies: {', '.join(plan.dependencies)}\n" + json.dumps(files, indent=1))


@dataclass
class TestPlanInput:
    __test__ = False  # not a pytest test class
    spec: RequirementsReply
    design_summary: str
    use_cases: list[dict]
    code_plan: CodePlan
    api_interfaces: dict[str, str] = field(default_factory=dict)
    guidance: list[str] = field(default_factory=list)
    current: TestPlan | None = None
    feedback: list[str] = field(default_factory=list)


def build_plan_prompt(inp: TestPlanInput) -> str:
    parts = ["## Requirements", json.dumps(code_spec(inp.spec), indent=1),
             f"## Design summary\n{inp.design_summary}",
             "## Use cases\n" + json.dumps(inp.use_cases, indent=1),
             "## Code plan\n" + _code_overview(inp.code_plan)]
    for path, text in inp.api_interfaces.items():
        parts.append(f"## Interface of {path}\n```python\n{text}\n```")
    if inp.guidance:
        parts += ["## Developer guidance"] + [f"- {g}" for g in inp.guidance]
    if inp.current is not None:
        parts.append("## Current test plan\n" + inp.current.model_dump_json(indent=1))
    if inp.feedback:
        parts += ["## Developer feedback to apply now"] + [f"- {f}" for f in inp.feedback]
    parts.append("## Task\nReturn the complete test plan.")
    return "\n\n".join(parts)


@dataclass
class TestFileInput:
    __test__ = False  # not a pytest test class
    spec: RequirementsReply
    code_plan: CodePlan
    test_plan: TestPlan
    file: PlannedTest
    interfaces: dict[str, str] = field(default_factory=dict)   # code path -> interface
    conftest: str | None = None
    current: str | None = None
    feedback: list[str] = field(default_factory=list)


def build_file_prompt(inp: TestFileInput) -> str:
    f = inp.file
    overview = [{"path": t.path, "kind": t.kind, "req_ids": t.req_ids} for t in inp.test_plan.files]
    parts = ["## Requirements to test", json.dumps(_spec_subset(inp.spec, f.req_ids), indent=1),
             "## Code plan\n" + _code_overview(inp.code_plan),
             "## Test plan\n" + json.dumps(overview, indent=1)]
    for path, text in inp.interfaces.items():
        parts.append(f"## Interface of src/{path}\n```python\n{text}\n```")
    if inp.conftest is not None and f.path != CONFTEST:
        parts.append(f"## tests/conftest.py (fixtures to use)\n```python\n{inp.conftest}\n```")
    if inp.current is not None:
        parts.append(f"## Current content of {f.path}\n```python\n{inp.current}\n```")
    if inp.feedback:
        parts += ["## Feedback to apply now"] + [f"- {x}" for x in inp.feedback]
    parts.append(f"## Task\nWrite the complete file `{f.path}` ({f.kind}).\nPurpose: {f.purpose}\n"
                 f"Requirements: {', '.join(f.req_ids) or '(none)'}")
    return "\n\n".join(parts)


def check_test_file(file: PlannedTest, content: str, src_files: dict[str, str],
                       package: str) -> list[str]:
    if err := syntax_error(content):
        return [f"Python syntax error at {err}"]
    problems: list[str] = []
    if file.kind != "fixtures" and not re.search(r"^\s*(async\s+)?def test_", content, re.MULTILINE):
        problems.append("the module contains no test function (def test_...)")
    if file.kind != "fixtures":
        refs = set(REQ_REF.findall(content))
        if missing := [r for r in file.req_ids if r not in refs]:
            problems.append(f"requirement ids not referenced in any test docstring: {', '.join(missing)}")
    files = {**src_files, file.path: content}
    problems += [p for p in internal_import_problems(files, package) if p.startswith(file.path)]
    return problems


@dataclass
class TriageInput:
    spec: RequirementsReply
    failures: list[dict]                          # nodeid, message, details
    files: dict[str, str]                         # path -> content (tests/... or code path)
    allowed_paths: list[str]


def build_triage_prompt(inp: TriageInput) -> str:
    parts = ["## Requirements", json.dumps(code_spec(inp.spec), indent=1),
             "## Failing tests\n" + json.dumps(inp.failures, indent=1)]
    for path, text in inp.files.items():
        label = path if path.startswith("tests/") else f"src/{path}"
        parts.append(f"## {label}  (fix path: {path})\n```python\n{text}\n```")
    parts.append("## Task\nReturn the fix plan.")
    return "\n\n".join(parts)


# ---------------------------------------------------------------- run
def run_test_plan_agent(inp: TestPlanInput, project_dir: Path | None = None) -> TestPlan:
    agent = make_agent("Test Planner", PLAN_INSTRUCTIONS)
    model = plan_model_for_tests(inp.spec, [f.path for f in inp.code_plan.files])
    return run_structured_sync(agent, build_plan_prompt(inp), model, project_dir)


def run_test_file_agent(inp: TestFileInput, src_files: dict[str, str],
                        project_dir: Path | None = None) -> str:
    agent = make_agent("Test Writer", FILE_INSTRUCTIONS)
    prompt = build_file_prompt(inp)
    package = inp.code_plan.package
    content = extract_code(run_text_sync(agent, prompt, project_dir), "python")
    if not (problems := check_test_file(inp.file, content, src_files, package)):
        return content
    repair = (f"{prompt}\n\nYour previous version:\n```python\n{content}```\n\n"
              f"It has these problems: {'; '.join(problems)}\n"
              "Return the corrected complete module in one fenced ```python block.")
    content = extract_code(run_text_sync(agent, repair, project_dir), "python")
    if problems := check_test_file(inp.file, content, src_files, package):
        raise TestGenerationError(
            f"The generated {inp.file.path} is still invalid after one repair attempt "
            f"({'; '.join(problems)}). Retry, or give feedback for this file.")
    return content


def run_triage_agent(inp: TriageInput, project_dir: Path | None = None) -> FixPlan:
    agent = make_agent("Test Fixer", TRIAGE_INSTRUCTIONS)
    return run_structured_sync(agent, build_triage_prompt(inp),
                               fix_plan_model_for(inp.allowed_paths), project_dir)
