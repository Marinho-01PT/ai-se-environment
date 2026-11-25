"""P5 workflow: approved code -> test plan -> test files -> run in the project venv -> fix loop.

UI-agnostic. Steps:
- `create_plan` / `replan_with_feedback` / `retry_plan`: one structured call for the test plan.
- `generate_pending`: one call per test file (conftest.py first); valid files are saved at
  once, so an error only stops the loop.
- `setup_environment`: creates/updates workspace/<project>/.venv with the code plan's
  dependencies and pytest. Only on an explicit developer action (it downloads packages).
- `run_tests`: pytest in that venv; the result (with a fingerprint of src/ and tests/) is
  stored in testing.json.
- `auto_fix`: up to MAX_FIX_ROUNDS rounds of triage (one call: code or test wrong?) ->
  regenerate the named files with the fix instructions -> run again. Stops when green.
- `regenerate_test_file`, `save_test_edit`: single test files.
Code fixed during P5 belongs to P5 (P4 stays approved, like design changes in P3); the code
store's status ("fixed") and static check are updated. Changing tests or code after P5 was
approved reopens P5.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

from core import code_store, conversation, design_store, requirements_store, test_store
from core.code_flow import _file_input as code_file_input
from core.conversation import Message
from core.orchestrator import Orchestrator, Phase, PhaseStatus
from core.test_store import FixRound, TestingDocument, summary
from se_agents.code_agent import run_file_agent
from se_agents.test_agent import (
    CONFTEST,
    TestFileInput,
    TestPlanInput,
    TriageInput,
    check_test_file,
    run_test_file_agent,
    run_test_plan_agent,
    run_triage_agent,
)
from tools.ast_parser import interface
from tools.pytest_runner import ensure_venv, requirements_for, run_pytest, venv_ready

Progress = Callable[[str], None]

MAX_FIX_ROUNDS = 3
MAX_FAILURES_IN_PROMPT = 12
MAX_FILE_CHARS = 30_000
STATUS_PLANNING = "Planning the tests..."
STATUS_RUNNING = "Running the tests..."
STATUS_SETUP = "Setting up the test environment..."
DEFAULT_REQUEST = "Plan the tests for the generated code."


class P5State(str, Enum):
    NEEDS_PLAN = "needs_plan"
    PLAN_PENDING = "plan_pending"
    GENERATING = "generating"
    READY_TO_RUN = "ready_to_run"      # all files exist; no current run
    FAILING = "failing"                # current run has failures
    GREEN = "green"                    # current run passed


@dataclass
class StepResult:
    testing: TestingDocument | None = None
    generated: list[str] = field(default_factory=list)
    rounds: list[FixRound] = field(default_factory=list)
    reopened: bool = False
    phase: str = "P5"
    action: str = ""                   # plan | generate | edit | setup | run | fix


def _noop(_: str) -> None:
    pass


# ---------------------------------------------------------------- state
def _p5_messages(project_dir: Path) -> list[Message]:
    return [m for m in conversation.load(project_dir) if m.phase == "P5"]


def _last_index(messages: list[Message], *kinds: str) -> int:
    for i in range(len(messages) - 1, -1, -1):
        if messages[i].kind in kinds:
            return i
    return -1


def p5_state(project_dir: Path) -> P5State:
    messages = _p5_messages(project_dir)
    if _last_index(messages, "request", "feedback") > _last_index(messages, "plan"):
        return P5State.PLAN_PENDING
    doc = test_store.load_document(project_dir)
    if doc is None:
        return P5State.NEEDS_PLAN
    if not doc.complete:
        return P5State.GENERATING
    if not test_store.is_current(project_dir, doc):
        return P5State.READY_TO_RUN
    return P5State.GREEN if doc.last_run.green else P5State.FAILING


def packages(project_dir: Path) -> list[str]:
    codegen = code_store.load_document(project_dir)
    req = code_store.read_file(project_dir, "requirements.txt") or ""
    return requirements_for(req, codegen.plan.framework if codegen else None)


def environment_ready(project_dir: Path) -> bool:
    return venv_ready(project_dir, packages(project_dir))


def _require_p4(project_dir: Path) -> None:
    if Orchestrator(project_dir).status(Phase.P4) is not PhaseStatus.APPROVED:
        raise ValueError("Approve the code (P4) before working on the tests.")


def _reopen_if_approved(project_dir: Path) -> bool:
    orch = Orchestrator(project_dir)
    if orch.status(Phase.P5) is PhaseStatus.APPROVED:
        orch.reopen(Phase.P5)
        return True
    return False


def _context(project_dir: Path):
    reqs = requirements_store.load_document(project_dir)
    design = design_store.load_document(project_dir)
    codegen = code_store.load_document(project_dir)
    if reqs is None or design is None or codegen is None:
        raise ValueError("Requirements, design and code are needed for the tests.")
    return reqs, design, codegen


def _code_interfaces(project_dir: Path, paths: list[str]) -> dict[str, str]:
    out = {}
    for path in paths:
        content = code_store.read_file(project_dir, path)
        if content is not None and path.endswith(".py"):
            out[path] = interface(content)
    return out


def _api_paths(codegen) -> list[str]:
    """App factory and API modules: every acceptance test needs their interfaces."""
    return [f.path for f in codegen.plan.files
            if f.path.endswith(".py") and (f.path.endswith("/app.py") or "/api/" in f.path)]


def _src_python(project_dir: Path) -> dict[str, str]:
    return {p: c for p, c in code_store.sources(project_dir).items() if p.endswith(".py")}


# ---------------------------------------------------------------- plan
def _run_plan(project_dir: Path, progress: Progress) -> StepResult:
    reqs, design, codegen = _context(project_dir)
    messages = _p5_messages(project_dir)
    last_plan = _last_index(messages, "plan")
    previous = test_store.load_document(project_dir)
    inp = TestPlanInput(
        spec=reqs.spec, design_summary=design.summary,
        use_cases=[uc.model_dump() for uc in design.use_cases], code_plan=codegen.plan,
        api_interfaces=_code_interfaces(project_dir, _api_paths(codegen)),
        guidance=[m.payload["guidance"] for m in messages
                  if m.kind == "request" and m.payload.get("guidance")],
        current=previous.plan if previous else None,
        feedback=[m.text for i, m in enumerate(messages) if m.kind == "feedback" and i > last_plan],
    )
    progress(STATUS_PLANNING)
    plan = run_test_plan_agent(inp, project_dir)
    reopened = _reopen_if_approved(project_dir)
    doc = test_store.new_document(project_dir, plan, previous)
    test_store.save_document(project_dir, doc)
    acceptance = sum(1 for f in plan.files if f.kind == "acceptance")
    conversation.append(project_dir, Message(
        role="assistant", kind="plan", phase="P5",
        text=(f"Test plan: {len(plan.files)} files ({acceptance} acceptance, "
              f"{sum(1 for f in plan.files if f.kind == 'unit')} unit, conftest). "
              f"{len(doc.pending())} to generate. See the Tests tab."),
        payload={"files": len(plan.files)}))
    return StepResult(testing=doc, reopened=reopened, action="plan")


def create_plan(project_dir: Path, guidance: str | None = None,
                progress: Progress = _noop) -> StepResult:
    _require_p4(project_dir)
    if p5_state(project_dir) is not P5State.NEEDS_PLAN:
        raise ValueError("A test plan already exists; give feedback to change it.")
    guidance = (guidance or "").strip() or None
    conversation.append(project_dir, Message(role="user", kind="request", phase="P5",
                                             text=guidance or DEFAULT_REQUEST,
                                             payload={"guidance": guidance}))
    return _run_plan(project_dir, progress)


def replan_with_feedback(project_dir: Path, feedback: str, progress: Progress = _noop) -> StepResult:
    _require_p4(project_dir)
    if not feedback.strip():
        raise ValueError("Please describe what should change.")
    conversation.append(project_dir, Message(role="user", kind="feedback", phase="P5",
                                             text=feedback.strip()))
    return _run_plan(project_dir, progress)


def submit_message(project_dir: Path, text: str, progress: Progress = _noop) -> StepResult:
    if p5_state(project_dir) is P5State.NEEDS_PLAN:
        return create_plan(project_dir, text, progress)
    return replan_with_feedback(project_dir, text, progress)


def retry_plan(project_dir: Path, progress: Progress = _noop) -> StepResult:
    _require_p4(project_dir)
    if p5_state(project_dir) is not P5State.PLAN_PENDING:
        raise ValueError("Nothing to retry.")
    return _run_plan(project_dir, progress)


# ---------------------------------------------------------------- test files
def _test_input(project_dir: Path, doc: TestingDocument, path: str, current: str | None = None,
                feedback: list[str] | None = None) -> TestFileInput:
    reqs, _, codegen = _context(project_dir)
    planned = doc.plan.file(path)
    targets = list(dict.fromkeys(planned.targets + (_api_paths(codegen) if planned.kind != "unit" else [])))
    return TestFileInput(
        spec=reqs.spec, code_plan=codegen.plan, test_plan=doc.plan, file=planned,
        interfaces=_code_interfaces(project_dir, targets),
        conftest=test_store.read_file(project_dir, CONFTEST), current=current,
        feedback=feedback or [])


def generate_pending(project_dir: Path, progress: Progress = _noop,
                     limit: int | None = None) -> StepResult:
    _require_p4(project_dir)
    doc = test_store.load_document(project_dir)
    if doc is None:
        raise ValueError("Create the test plan first.")
    pending = doc.pending()
    if not pending:
        raise ValueError("All planned test files are generated.")
    todo = pending[:limit] if limit else pending
    reopened = _reopen_if_approved(project_dir)
    src = _src_python(project_dir)
    generated: list[str] = []
    try:
        for n, path in enumerate(todo, start=1):
            progress(f"Writing test file {n}/{len(todo)}: {path}")
            content = run_test_file_agent(_test_input(project_dir, doc, path), src, project_dir)
            test_store.write_file(project_dir, doc, path, content, "generated")
            test_store.save_document(project_dir, doc)
            generated.append(path)
    finally:
        test_store.save_document(project_dir, doc)
        if generated:
            left = len(doc.pending())
            conversation.append(project_dir, Message(
                role="assistant", kind="code", phase="P5",
                text=(f"Wrote {len(generated)} test file(s)."
                      + (f" {left} still pending." if left else " All test files written; run them.")),
                payload={"files": generated}))
    return StepResult(testing=doc, generated=generated, reopened=reopened, action="generate")


def regenerate_test_file(project_dir: Path, path: str, feedback: str,
                         progress: Progress = _noop) -> StepResult:
    _require_p4(project_dir)
    doc = test_store.load_document(project_dir)
    if doc is None or doc.plan.file(path) is None:
        raise ValueError(f"{path} is not part of the test plan.")
    feedback = feedback.strip()
    conversation.append(project_dir, Message(role="user", kind="note", phase="P5",
                                             text=f"`{path}`: {feedback or 'regenerate'}"))
    progress(f"Rewriting {path}...")
    content = run_test_file_agent(
        _test_input(project_dir, doc, path, test_store.read_file(project_dir, path),
                    [feedback] if feedback else []),
        _src_python(project_dir), project_dir)
    reopened = _reopen_if_approved(project_dir)
    test_store.write_file(project_dir, doc, path, content, "generated")
    test_store.save_document(project_dir, doc)
    return StepResult(testing=doc, generated=[path], reopened=reopened, action="generate")


class TestEditError(ValueError):
    __test__ = False  # not a pytest test class

    def __init__(self, path: str, problems: list[str]):
        self.problems = problems
        super().__init__(f"{path}: " + "; ".join(problems))


def save_test_edit(project_dir: Path, path: str, content: str) -> StepResult:
    doc = test_store.load_document(project_dir)
    if doc is None or doc.plan.file(path) is None:
        raise ValueError(f"{path} is not part of the test plan.")
    codegen = code_store.load_document(project_dir)
    content = content.replace("\r\n", "\n")
    if problems := check_test_file(doc.plan.file(path), content, _src_python(project_dir),
                                   codegen.plan.package):
        raise TestEditError(path, problems)
    reopened = _reopen_if_approved(project_dir)
    test_store.write_file(project_dir, doc, path, content, "edited")
    test_store.save_document(project_dir, doc)
    conversation.append(project_dir, Message(role="user", kind="edit", phase="P5",
                                             text=f"Edited `{path}` manually."))
    return StepResult(testing=doc, reopened=reopened, action="edit")


# ---------------------------------------------------------------- environment and runs
def setup_environment(project_dir: Path, progress: Progress = _noop) -> StepResult:
    """Create/update the project venv (downloads the planned packages from PyPI)."""
    _require_p4(project_dir)
    progress(STATUS_SETUP)
    ensure_venv(project_dir, packages(project_dir), progress)
    return StepResult(testing=test_store.load_document(project_dir), action="setup")


def _run(project_dir: Path, doc: TestingDocument, label: str) -> test_store.RunRecord:
    run = run_pytest(project_dir)
    return test_store.record_run(project_dir, doc, run, label)


def run_tests(project_dir: Path, progress: Progress = _noop, label: str = "manual") -> StepResult:
    _require_p4(project_dir)
    doc = test_store.load_document(project_dir)
    if doc is None or not doc.complete:
        raise ValueError("Generate all planned test files first.")
    if not environment_ready(project_dir):
        raise ValueError("Set up the test environment first (button in the Tests tab).")
    progress(STATUS_RUNNING)
    record = _run(project_dir, doc, label)
    test_store.save_document(project_dir, doc)
    conversation.append(project_dir, Message(
        role="assistant", kind="test_run", phase="P5",
        text=f"Test run: {summary(record)} in {record.duration:.1f} s."
             + ("" if record.green else " Use 'Auto-fix' or fix files in the Tests tab."),
        payload={"passed": record.passed, "failed": record.failed, "errors": record.errors}))
    return StepResult(testing=doc, action="run")


_SRC_IN_TRACE = re.compile(r"src[\\/](?P<path>[\w./\\-]+\.py)")


def _involved_files(project_dir: Path, doc: TestingDocument, codegen) -> dict[str, str]:
    """Failing test files, code files named in their tracebacks and the tests' targets."""
    failures = doc.last_run.failures()
    code_paths = {f.path for f in codegen.plan.files}
    paths: list[str] = []
    for case in failures:
        if doc.plan.file(case.file):
            paths.append(case.file)
            paths += doc.plan.file(case.file).targets
        for m in _SRC_IN_TRACE.finditer(case.details + case.message):
            rel = m.group("path").replace("\\", "/")
            if rel in code_paths:
                paths.append(rel)
    if any(c.file == CONFTEST or "conftest" in c.details for c in failures):
        paths.append(CONFTEST)
    out: dict[str, str] = {}
    for path in dict.fromkeys(paths):
        reader = test_store.read_file if path.startswith("tests/") else code_store.read_file
        content = reader(project_dir, path)
        if content is not None and path.endswith(".py"):
            out[path] = content[:MAX_FILE_CHARS]
    return out


def _apply_fix(project_dir: Path, doc: TestingDocument, codegen, fix, failure_text: str) -> None:
    feedback = [f"Fix from the test triage: {fix.instructions}",
                f"Reason: {fix.reason}", f"Failing tests:\n{failure_text}"]
    if fix.target == "test":
        content = run_test_file_agent(
            _test_input(project_dir, doc, fix.path, test_store.read_file(project_dir, fix.path),
                        feedback), _src_python(project_dir), project_dir)
        test_store.write_file(project_dir, doc, fix.path, content, "fixed")
    else:
        inp = code_file_input(project_dir, codegen, fix.path,
                              current=code_store.read_file(project_dir, fix.path), feedback=feedback)
        content = run_file_agent(inp, project_dir)
        code_store.write_file(project_dir, codegen, fix.path, content, "edited")
        codegen.problems = code_store.check(project_dir, codegen)
        code_store.save_document(project_dir, codegen)


def auto_fix(project_dir: Path, progress: Progress = _noop,
             max_rounds: int = MAX_FIX_ROUNDS, reopen: bool = True) -> StepResult:
    """Triage -> fix -> rerun, at most `max_rounds` times, until the suite is green.
    `reopen=False` when a later phase (P7) owns the changes: P5 then stays approved."""
    _require_p4(project_dir)
    doc = test_store.load_document(project_dir)
    if doc is None or not doc.complete:
        raise ValueError("Generate all planned test files first.")
    if not environment_ready(project_dir):
        raise ValueError("Set up the test environment first (button in the Tests tab).")
    reqs, _, codegen = _context(project_dir)
    if not test_store.is_current(project_dir, doc):
        progress(STATUS_RUNNING)
        _run(project_dir, doc, "before fix")
        test_store.save_document(project_dir, doc)
    reopened = False
    rounds: list[FixRound] = []
    for n in range(1, max_rounds + 1):
        if doc.last_run.green:
            break
        before = summary(doc.last_run)
        failures = doc.last_run.failures()[:MAX_FAILURES_IN_PROMPT]
        failure_dicts = [{"test": c.nodeid, "message": c.message, "details": c.details[-1500:]}
                         for c in failures]
        if not failures:   # crash/collection error without test cases
            failure_dicts = [{"test": "(collection)", "message": "pytest failed before running tests",
                              "details": doc.last_run.output[-3000:]}]
        files = _involved_files(project_dir, doc, codegen)
        if not files:
            files = {CONFTEST: test_store.read_file(project_dir, CONFTEST) or ""}
        allowed = sorted(set(files) | {f.path for f in doc.plan.files}
                         | {f.path for f in codegen.plan.files if f.path.endswith(".py")})
        progress(f"Fix round {n}/{max_rounds}: analysing {len(failure_dicts)} failure(s)...")
        plan = run_triage_agent(TriageInput(reqs.spec, failure_dicts, files, allowed), project_dir)
        if reopen:
            reopened = _reopen_if_approved(project_dir) or reopened
        failure_text = "\n".join(f"- {f['test']}: {f['message'][:200]}" for f in failure_dicts)
        applied = []
        for i, fix in enumerate(plan.fixes, start=1):
            progress(f"Fix round {n}/{max_rounds}: fixing {fix.path} ({i}/{len(plan.fixes)})...")
            _apply_fix(project_dir, doc, codegen, fix, failure_text)
            applied.append(fix.model_dump())
            test_store.save_document(project_dir, doc)
        progress(f"Fix round {n}/{max_rounds}: running the tests...")
        record = _run(project_dir, doc, f"fix round {n}")
        fix_round = FixRound(round=n, at=test_store.now(), analysis=plan.analysis, fixes=applied,
                             before=before, after=summary(record))
        doc.fix_rounds = (doc.fix_rounds + [fix_round])[-10:]
        rounds.append(fix_round)
        test_store.save_document(project_dir, doc)
        conversation.append(project_dir, Message(
            role="assistant", kind="fix", phase="P5",
            text=(f"Fix round {n}: {plan.analysis} Changed "
                  + ", ".join(f"`{f['path']}` ({f['target']})" for f in applied)
                  + f". Tests: {before} → {summary(record)}."),
            payload={"round": n}))
    return StepResult(testing=doc, rounds=rounds, reopened=reopened, action="fix")
