"""P6 workflow: approved, tested code -> deploy configuration -> rendered container files.

- `create_config` / `revise_with_feedback` / `retry`: one structured call for the
  DeployConfig; the files are rendered by tools.docker_tools and checked statically.
- `save_file_edit`: a manual edit of the Dockerfile or the compose file (checked; the
  configuration stays the reference for the check).
- `run_start_check`: required, no Docker: runs the container's start command (same args and
  environment, free port, temporary data folder) in the project venv and requests the
  health-check path; for a CLI app (`kind="cli"`) it runs the smoke commands instead and
  needs exit code 0 (and smoke_expect in the last output). Runs automatically after every
  configuration change.
- `fix_for_deployment`: when the start check fails because of the code (e.g. it refuses to
  listen on 0.0.0.0): one fix call, the named code files are regenerated, then the P5 test
  suite and the start check run again. P5 stays approved; the P6 gate needs both green.
- `run_smoke_test`: optional, needs a running Docker engine: build, start, HTTP check (CLI:
  build, then each smoke command via `docker run --rm`).
deploy.json (project root) holds the configuration, the static problems and the last smoke
test (with a fingerprint of src/ and deploy/ so an outdated result is recognisable).
Gate: files exist, no static problems, a passed start check of the current files, a green
test run of the current code (code may change in P6), no failed smoke test of the current files.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path

from pydantic import BaseModel, Field

from core import code_store, conversation, design_store, requirements_store, test_flow, test_store
from core.code_flow import _file_input as code_file_input
from core.conversation import Message
from core.orchestrator import Orchestrator, Phase, PhaseStatus
from se_agents.code_agent import run_file_agent
from se_agents.deploy_agent import (
    DeployConfig,
    DeployFixInput,
    DeployInput,
    http_server_modules,
    run_deploy_agent,
    run_deploy_fix_agent,
)
from tools import docker_tools, file_io
from tools.ast_parser import interface
from tools.pytest_runner import venv_python

Progress = Callable[[str], None]

META_FILE = "deploy.json"
STATUS_CONFIG = "Deciding the container configuration..."
STATUS_SMOKE = "Building and smoke-testing the container..."
STATUS_START = "Starting the app with the container's start command..."
DEFAULT_REQUEST = "Containerise the tested application."
EDITABLE = (docker_tools.DOCKERFILE, docker_tools.COMPOSE)


class P6State(str, Enum):
    NEEDS_CONFIG = "needs_config"
    CONFIG_PENDING = "config_pending"
    READY = "ready"


class SmokeRecord(BaseModel):
    at: str
    ok: bool
    stage: str
    message: str
    status_code: int | None = None
    duration: float = 0.0
    build_output: str = ""
    logs: str = ""
    fingerprint: str


class DeployDocument(BaseModel):
    project: str
    config: DeployConfig
    problems: list[str] = Field(default_factory=list)
    edited: list[str] = Field(default_factory=list)      # files changed by hand
    smoke: SmokeRecord | None = None
    start_check: SmokeRecord | None = None
    fixes: list[dict] = Field(default_factory=list)      # deploy fix rounds
    updated_at: str


@dataclass
class StepResult:
    deploy: DeployDocument | None = None
    reopened: bool = False
    phase: str = "P6"
    action: str = ""                                     # config | edit | start | fix | smoke


def _noop(_: str) -> None:
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def fingerprint(project_dir: Path) -> str:
    return file_io.fingerprint(project_dir, ("src", "deploy"))


# ---------------------------------------------------------------- persistence
def load_document(project_dir: Path) -> DeployDocument | None:
    raw = file_io.read_text(project_dir, META_FILE)
    return DeployDocument.model_validate_json(raw) if raw is not None else None


def _save(project_dir: Path, doc: DeployDocument) -> None:
    doc.updated_at = _now()
    file_io.write_text(project_dir, META_FILE, doc.model_dump_json(indent=2) + "\n")


def read_files(project_dir: Path) -> dict[str, str | None]:
    names = (*EDITABLE, docker_tools.README, docker_tools.DOCKERIGNORE)
    return {n: file_io.read_text(project_dir, n) for n in names}


def _check(project_dir: Path, doc: DeployDocument) -> list[str]:
    codegen = code_store.load_document(project_dir)
    src = set(code_store.sources(project_dir))
    return docker_tools.check_files(read_files(project_dir), doc.config, codegen.plan.package, src)


def smoke_is_current(project_dir: Path, doc: DeployDocument | None) -> bool:
    return bool(doc and doc.smoke and doc.smoke.fingerprint == fingerprint(project_dir))


def start_check_is_current(project_dir: Path, doc: DeployDocument | None) -> bool:
    return bool(doc and doc.start_check and doc.start_check.fingerprint == fingerprint(project_dir))


def _record(result) -> dict:
    return {k: v for k, v in asdict(result).items() if k != "steps"}


def _start_check(project_dir: Path, doc: DeployDocument) -> SmokeRecord:
    python = venv_python(project_dir)
    if not Path(python).exists():
        record = SmokeRecord(at=_now(), ok=False, stage="env", fingerprint=fingerprint(project_dir),
                             message="The project venv from P5 is missing; set up the test "
                                     "environment in the Tests tab first.")
    else:
        result = docker_tools.local_start_check(project_dir, doc.config, python)
        record = SmokeRecord(at=_now(), fingerprint=fingerprint(project_dir), **_record(result))
    doc.start_check = record
    return record


# ---------------------------------------------------------------- state
def _p6_messages(project_dir: Path) -> list[Message]:
    return [m for m in conversation.load(project_dir) if m.phase == "P6"]


def _last_index(messages: list[Message], *kinds: str) -> int:
    for i in range(len(messages) - 1, -1, -1):
        if messages[i].kind in kinds:
            return i
    return -1


def p6_state(project_dir: Path) -> P6State:
    messages = _p6_messages(project_dir)
    if _last_index(messages, "request", "feedback") > _last_index(messages, "deploy"):
        return P6State.CONFIG_PENDING
    return P6State.READY if load_document(project_dir) else P6State.NEEDS_CONFIG


def _require_p5(project_dir: Path) -> None:
    if Orchestrator(project_dir).status(Phase.P5) is not PhaseStatus.APPROVED:
        raise ValueError("Approve the tests (P5) before preparing the deployment.")


def _reopen_if_approved(project_dir: Path) -> bool:
    orch = Orchestrator(project_dir)
    if orch.status(Phase.P6) is PhaseStatus.APPROVED:
        orch.reopen(Phase.P6)
        return True
    return False


# ---------------------------------------------------------------- configuration
def _run(project_dir: Path, progress: Progress) -> StepResult:
    reqs = requirements_store.load_document(project_dir)
    design = design_store.current_reply(project_dir)
    codegen = code_store.load_document(project_dir)
    if reqs is None or design is None or codegen is None:
        raise ValueError("Requirements, design and code are needed for the deployment.")
    plan = codegen.plan
    app_path = next((f.path for f in plan.files if f.path.endswith("/app.py")), None)
    messages = _p6_messages(project_dir)
    last = _last_index(messages, "deploy")
    previous = load_document(project_dir)
    inp = DeployInput(
        spec=reqs.spec, deployment_diagram=design.deployment_diagram, code_plan=plan,
        entrypoint_source=code_store.read_file(project_dir, plan.entrypoint) or "",
        app_interface=interface(code_store.read_file(project_dir, app_path) or "") if app_path else "",
        requirements_txt=code_store.read_file(project_dir, "requirements.txt") or "",
        guidance=[m.payload["guidance"] for m in messages
                  if m.kind == "request" and m.payload.get("guidance")],
        http_server=http_server_modules(code_store.sources(project_dir)),
        current=previous.config if previous else None,
        feedback=[m.text for i, m in enumerate(messages) if m.kind == "feedback" and i > last],
    )
    progress(STATUS_CONFIG)
    cfg = run_deploy_agent(inp, project_dir)
    reopened = _reopen_if_approved(project_dir)
    for path, text in docker_tools.render_all(cfg, Path(project_dir).name).items():
        file_io.write_text(project_dir, path, text)
    doc = DeployDocument(project=Path(project_dir).name, config=cfg,
                         smoke=previous.smoke if previous else None, updated_at=_now())
    doc.problems = _check(project_dir, doc)
    progress(STATUS_START)
    start = _start_check(project_dir, doc)
    _save(project_dir, doc)
    conversation.append(project_dir, Message(
        role="assistant", kind="deploy", phase="P6",
        text=(describe(cfg) + ". Wrote deploy/Dockerfile, "
              "deploy/docker-compose.yml and deploy/README.md."
              + (f" Static check: {len(doc.problems)} problem(s)." if doc.problems
                 else " Static check: no problems.")
              + (" Start check passed." if start.ok else f" Start check FAILED: {start.message}")),
        payload={"kind": cfg.kind, "port": cfg.port}))
    return StepResult(deploy=doc, reopened=reopened, action="config")


def describe(cfg: DeployConfig) -> str:
    """One sentence about the configuration (chat message)."""
    if cfg.is_cli:
        text = (f"Container configuration: command-line tool, entrypoint `{' '.join(cfg.start_command)}`"
                + (f", data volume at {cfg.data_dir}" if cfg.data_dir else "")
                + ", smoke commands: " + "; ".join(f"`{' '.join(c)}`" for c in cfg.smoke_commands))
    else:
        text = (f"Container configuration: web service on port {cfg.port}"
                + (" on 127.0.0.1 only" if cfg.local_only else " on all interfaces")
                + (f", data volume at {cfg.data_dir}" if cfg.data_dir else "")
                + f", start: `{' '.join(cfg.start_command)}`")
    return text


def create_config(project_dir: Path, guidance: str | None = None,
                  progress: Progress = _noop) -> StepResult:
    _require_p5(project_dir)
    if p6_state(project_dir) is not P6State.NEEDS_CONFIG:
        raise ValueError("A configuration already exists; give feedback to change it.")
    guidance = (guidance or "").strip() or None
    conversation.append(project_dir, Message(role="user", kind="request", phase="P6",
                                             text=guidance or DEFAULT_REQUEST,
                                             payload={"guidance": guidance}))
    return _run(project_dir, progress)


def revise_with_feedback(project_dir: Path, feedback: str, progress: Progress = _noop) -> StepResult:
    _require_p5(project_dir)
    if not feedback.strip():
        raise ValueError("Please describe what should change.")
    conversation.append(project_dir, Message(role="user", kind="feedback", phase="P6",
                                             text=feedback.strip()))
    return _run(project_dir, progress)


def submit_message(project_dir: Path, text: str, progress: Progress = _noop) -> StepResult:
    if p6_state(project_dir) is P6State.NEEDS_CONFIG:
        return create_config(project_dir, text, progress)
    return revise_with_feedback(project_dir, text, progress)


def retry(project_dir: Path, progress: Progress = _noop) -> StepResult:
    _require_p5(project_dir)
    if p6_state(project_dir) is not P6State.CONFIG_PENDING:
        raise ValueError("Nothing to retry.")
    return _run(project_dir, progress)


class DeployEditError(ValueError):
    def __init__(self, path: str, problems: list[str]):
        self.problems = problems
        super().__init__(f"{path}: " + "; ".join(problems))


def save_file_edit(project_dir: Path, path: str, content: str) -> StepResult:
    """Save an edited Dockerfile/compose file. Raises DeployEditError (nothing written) if
    the edit introduces static problems."""
    if path not in EDITABLE:
        raise ValueError(f"{path} cannot be edited here.")
    doc = load_document(project_dir)
    if doc is None:
        raise ValueError("Create the configuration first.")
    codegen = code_store.load_document(project_dir)
    files = {**read_files(project_dir), path: content.replace("\r\n", "\n")}
    problems = docker_tools.check_files(files, doc.config, codegen.plan.package,
                                        set(code_store.sources(project_dir)))
    if problems:
        raise DeployEditError(path, problems)
    reopened = _reopen_if_approved(project_dir)
    file_io.write_text(project_dir, path, files[path])
    doc.edited = sorted(set(doc.edited) | {path})
    doc.problems = []
    _save(project_dir, doc)
    conversation.append(project_dir, Message(role="user", kind="edit", phase="P6",
                                             text=f"Edited `{path}` manually."))
    return StepResult(deploy=doc, reopened=reopened, action="edit")


# ---------------------------------------------------------------- start check and fix
def run_start_check(project_dir: Path, progress: Progress = _noop) -> StepResult:
    _require_p5(project_dir)
    doc = load_document(project_dir)
    if doc is None:
        raise ValueError("Create the configuration first.")
    progress(STATUS_START)
    record = _start_check(project_dir, doc)
    _save(project_dir, doc)
    conversation.append(project_dir, Message(
        role="assistant", kind="smoke", phase="P6",
        text=("✅ " if record.ok else "❌ ") + f"Start check: {record.message}",
        payload={"ok": record.ok, "stage": record.stage}))
    return StepResult(deploy=doc, action="start")


_SRC_IN_LOG = re.compile(r"src[\\/](?P<path>[\w./\\-]+\.py)")


def _traceback_files(log: str, code_paths: set[str]) -> list[str]:
    found = []
    for m in _SRC_IN_LOG.finditer(log):
        rel = m.group("path").replace("\\", "/")
        if rel in code_paths:
            found.append(rel)
    return found


def fix_for_deployment(project_dir: Path, progress: Progress = _noop) -> StepResult:
    """One fix round for a failed start check: fix call -> regenerate the named code
    files -> rerun the P5 tests -> rerun the start check."""
    _require_p5(project_dir)
    doc = load_document(project_dir)
    if doc is None or doc.start_check is None or doc.start_check.ok:
        raise ValueError("There is no failed start check to fix.")
    reqs = requirements_store.load_document(project_dir)
    codegen = code_store.load_document(project_dir)
    plan = codegen.plan
    code_paths = {f.path for f in plan.files if f.path.endswith(".py")}
    app_path = next((f.path for f in plan.files if f.path.endswith("/app.py")), None)
    involved = list(dict.fromkeys(_traceback_files(doc.start_check.logs, code_paths)
                                  + [plan.entrypoint] + ([app_path] if app_path else [])))
    files = {p: code_store.read_file(project_dir, p) or "" for p in involved}
    progress("Analysing the failed start...")
    fix_plan = run_deploy_fix_agent(DeployFixInput(reqs.spec, doc.config, doc.start_check.logs,
                                                   files, sorted(code_paths)), project_dir)
    reopened = _reopen_if_approved(project_dir)
    applied = []
    for i, fix in enumerate(fix_plan.fixes, start=1):
        progress(f"Fixing {fix.path} ({i}/{len(fix_plan.fixes)})...")
        feedback = [f"Deployment fix: {fix.instructions}", f"Reason: {fix.reason}",
                    f"Start log:\n{doc.start_check.logs[-1500:]}"]
        inp = code_file_input(project_dir, codegen, fix.path,
                              current=code_store.read_file(project_dir, fix.path), feedback=feedback)
        code_store.write_file(project_dir, codegen, fix.path, run_file_agent(inp, project_dir), "edited")
        applied.append(fix.model_dump())
    codegen.problems = code_store.check(project_dir, codegen)
    code_store.save_document(project_dir, codegen)

    progress("Running the test suite again...")
    tests = test_flow.run_tests(project_dir, label="deploy fix").testing.last_run
    progress(STATUS_START)
    start = _start_check(project_dir, doc)
    doc.problems = _check(project_dir, doc)
    doc.fixes = (doc.fixes + [{"at": _now(), "analysis": fix_plan.analysis, "fixes": applied,
                               "tests": test_store.summary(tests), "start_ok": start.ok}])[-10:]
    _save(project_dir, doc)
    conversation.append(project_dir, Message(
        role="assistant", kind="fix", phase="P6",
        text=(f"Deployment fix: {fix_plan.analysis} Changed "
              + ", ".join(f"`{f['path']}`" for f in applied)
              + f". Tests: {test_store.summary(tests)}. Start check: "
              + ("passed." if start.ok else f"still failing ({start.message})")),
        payload={"start_ok": start.ok}))
    return StepResult(deploy=doc, reopened=reopened, action="fix")


# ---------------------------------------------------------------- smoke test
def run_smoke_test(project_dir: Path, progress: Progress = _noop) -> StepResult:
    """docker build + run + HTTP check (explicit developer action; needs Docker)."""
    _require_p5(project_dir)
    doc = load_document(project_dir)
    if doc is None:
        raise ValueError("Create the configuration first.")
    progress(STATUS_SMOKE)
    result = docker_tools.build_and_smoke(project_dir, doc.config, progress)
    doc.smoke = SmokeRecord(at=_now(), fingerprint=fingerprint(project_dir), **_record(result))
    _save(project_dir, doc)
    conversation.append(project_dir, Message(
        role="assistant", kind="smoke", phase="P6",
        text=("✅ " if result.ok else "❌ ") + f"Smoke test: {result.message}"
             + (f" ({result.duration:.0f} s)" if result.duration else ""),
        payload={"ok": result.ok, "stage": result.stage}))
    return StepResult(deploy=doc, action="smoke")
