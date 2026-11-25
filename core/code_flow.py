"""P4 workflow: approved design -> file plan -> one generated file per LLM call -> review.

UI-agnostic. Steps:
- `create_plan` / `replan_with_feedback`: one structured call for the file plan.
- `generate_pending`: generates the pending files in dependency order, one call each, and
  saves every file as soon as it is valid, so an LLM error only stops the loop (progress is
  kept; calling it again continues).
- `regenerate_file`: one file again, with developer feedback.
- `save_file_edit`: a manual edit, checked like generated code.
After every change the static check (code_store.check) runs and its problems are stored.
Changing approved code reopens P4.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

from core import code_store, conversation, design_store, requirements_store
from core.code_store import CodegenDocument
from core.conversation import Message
from core.orchestrator import Orchestrator, Phase, PhaseStatus
from se_agents.code_agent import (
    FileInput,
    PlanInput,
    file_problems,
    run_file_agent,
    run_plan_agent,
    wire_frontend,
)
from tools.ast_parser import interface
from tools.frontend_check import html_interface, js_interface

Progress = Callable[[str], None]

STATUS_PLANNING = "Planning the source files..."
STATUS_WRITING = "Writing codegen.json..."
DEFAULT_REQUEST = "Plan the source code for the approved design."
MAX_INTERFACE_CHARS = 6000


class P4State(str, Enum):
    NEEDS_PLAN = "needs_plan"
    PLAN_PENDING = "plan_pending"        # plan input not processed yet (e.g. after an LLM error)
    GENERATING = "generating"            # plan exists, some files still pending
    COMPLETE = "complete"


class CodeEditError(ValueError):
    def __init__(self, path: str, problems: list[str]):
        self.problems = problems
        super().__init__(f"{path}: " + "; ".join(problems))


@dataclass
class StepResult:
    codegen: CodegenDocument | None = None
    generated: list[str] = field(default_factory=list)
    reopened: bool = False
    phase: str = "P4"


def _noop(_: str) -> None:
    pass


# ---------------------------------------------------------------- state
def _p4_messages(project_dir: Path) -> list[Message]:
    return [m for m in conversation.load(project_dir) if m.phase == "P4"]


def _last_index(messages: list[Message], *kinds: str) -> int:
    for i in range(len(messages) - 1, -1, -1):
        if messages[i].kind in kinds:
            return i
    return -1


def p4_state(project_dir: Path) -> P4State:
    messages = _p4_messages(project_dir)
    if _last_index(messages, "request", "feedback") > _last_index(messages, "plan"):
        return P4State.PLAN_PENDING
    doc = code_store.load_document(project_dir)
    if doc is None:
        return P4State.NEEDS_PLAN
    return P4State.COMPLETE if doc.complete else P4State.GENERATING


def is_stale(project_dir: Path) -> bool:
    doc = code_store.load_document(project_dir)
    design = design_store.load_document(project_dir)
    return bool(doc and design and doc.design_revision != design.revision)


def _require_p3(project_dir: Path) -> None:
    if Orchestrator(project_dir).status(Phase.P3) is not PhaseStatus.APPROVED:
        raise ValueError("Approve the design refinement (P3) before generating code.")


def _reopen_if_approved(project_dir: Path) -> bool:
    orch = Orchestrator(project_dir)
    if orch.status(Phase.P4) is PhaseStatus.APPROVED:
        orch.reopen(Phase.P4)
        return True
    return False


def _inputs(project_dir: Path):
    reqs = requirements_store.load_document(project_dir)
    design = design_store.load_document(project_dir)
    if reqs is None or design is None:
        raise ValueError("Requirements and design are needed to generate code.")
    return reqs, design, design_store.current_reply(project_dir)


def _finish(project_dir: Path, doc: CodegenDocument) -> CodegenDocument:
    doc.problems = code_store.check(project_dir, doc)
    code_store.save_document(project_dir, doc)
    return doc


# ---------------------------------------------------------------- plan
def _run_plan(project_dir: Path, progress: Progress) -> StepResult:
    reqs, design, reply = _inputs(project_dir)
    messages = _p4_messages(project_dir)
    last_plan = _last_index(messages, "plan")
    previous = code_store.load_document(project_dir)
    inp = PlanInput(
        spec=reqs.spec, design=reply,
        guidance=[m.payload["guidance"] for m in messages
                  if m.kind == "request" and m.payload.get("guidance")],
        current=previous.plan if previous else None,
        feedback=[m.text for i, m in enumerate(messages) if m.kind == "feedback" and i > last_plan],
    )
    progress(STATUS_PLANNING)
    plan = run_plan_agent(inp, project_dir)

    progress(STATUS_WRITING)
    reopened = _reopen_if_approved(project_dir)
    doc = code_store.new_document(project_dir, plan, design.revision, reqs.revision, previous)
    code_store.write_support_files(project_dir, plan)
    doc = _finish(project_dir, doc)
    conversation.append(project_dir, Message(
        role="assistant", kind="plan", phase="P4",
        text=(f"Code plan: package `{plan.package}`, {plan.framework}, {len(plan.files)} files, "
              f"{len(doc.pending())} to generate. Check the plan in the Code tab, then generate "
              "the files (one LLM call per file)."),
        payload={"files": len(plan.files)},
    ))
    return StepResult(codegen=doc, reopened=reopened)


def create_plan(project_dir: Path, guidance: str | None = None,
                progress: Progress = _noop) -> StepResult:
    _require_p3(project_dir)
    if p4_state(project_dir) is not P4State.NEEDS_PLAN:
        raise ValueError("A plan already exists; give feedback to change it.")
    guidance = (guidance or "").strip() or None
    conversation.append(project_dir, Message(
        role="user", kind="request", phase="P4", text=guidance or DEFAULT_REQUEST,
        payload={"guidance": guidance}))
    return _run_plan(project_dir, progress)


def replan_with_feedback(project_dir: Path, feedback: str, progress: Progress = _noop) -> StepResult:
    _require_p3(project_dir)
    if not feedback.strip():
        raise ValueError("Please describe what should change.")
    conversation.append(project_dir, Message(role="user", kind="feedback", phase="P4",
                                             text=feedback.strip()))
    return _run_plan(project_dir, progress)


def submit_message(project_dir: Path, text: str, progress: Progress = _noop) -> StepResult:
    """Chat input in P4: guidance for the first plan, otherwise feedback on the plan."""
    if p4_state(project_dir) is P4State.NEEDS_PLAN:
        return create_plan(project_dir, text, progress)
    return replan_with_feedback(project_dir, text, progress)


def retry_plan(project_dir: Path, progress: Progress = _noop) -> StepResult:
    _require_p3(project_dir)
    if p4_state(project_dir) is not P4State.PLAN_PENDING:
        raise ValueError("Nothing to retry.")
    return _run_plan(project_dir, progress)


# ---------------------------------------------------------------- files
def _file_input(project_dir: Path, doc: CodegenDocument, path: str,
                current: str | None = None, feedback: list[str] | None = None) -> FileInput:
    reqs, _, reply = _inputs(project_dir)
    planned = wire_frontend(doc.plan).file(path)   # also for plans saved before the wiring rule
    interfaces: dict[str, str] = {}
    for dep in planned.depends_on:
        content = code_store.read_file(project_dir, dep)
        if content is None:
            continue
        if dep.endswith(".py"):
            text = interface(content)
        elif dep.endswith(".js"):
            text = js_interface(content)
        elif dep.endswith(".html"):
            text = html_interface(content)
        else:
            text = content
        interfaces[dep] = text[:MAX_INTERFACE_CHARS]
    return FileInput(spec=reqs.spec, design=reply, plan=doc.plan, file=planned,
                     interfaces=interfaces, current=current, feedback=feedback or [])


def generate_pending(project_dir: Path, progress: Progress = _noop,
                     limit: int | None = None) -> StepResult:
    """Generate pending files in dependency order (at most `limit`). Each valid file is saved
    immediately; an error stops the loop and is raised after saving the progress."""
    _require_p3(project_dir)
    doc = code_store.load_document(project_dir)
    if doc is None:
        raise ValueError("Create the code plan first.")
    pending = doc.pending()
    if not pending:
        raise ValueError("All planned files are generated.")
    todo = pending[:limit] if limit else pending
    reopened = _reopen_if_approved(project_dir)
    generated: list[str] = []
    try:
        for n, path in enumerate(todo, start=1):
            progress(f"Generating file {n}/{len(todo)}: {path}")
            content = run_file_agent(_file_input(project_dir, doc, path), project_dir)
            code_store.write_file(project_dir, doc, path, content, "generated")
            code_store.save_document(project_dir, doc)
            generated.append(path)
    finally:
        doc = _finish(project_dir, doc)
        if generated:
            left = len(doc.pending())
            conversation.append(project_dir, Message(
                role="assistant", kind="code", phase="P4",
                text=(f"Generated {len(generated)} file(s): "
                      + ", ".join(f"`{p}`" for p in generated)
                      + (f". {left} file(s) still pending." if left else ". All files generated.")
                      + (f" Static check: {len(doc.problems)} problem(s)." if doc.problems
                         else " Static check: no problems.")),
                payload={"files": generated},
            ))
    return StepResult(codegen=doc, generated=generated, reopened=reopened)


def regenerate_file(project_dir: Path, path: str, feedback: str,
                    progress: Progress = _noop) -> StepResult:
    _require_p3(project_dir)
    doc = code_store.load_document(project_dir)
    if doc is None or doc.plan.file(path) is None:
        raise ValueError(f"{path} is not part of the plan.")
    feedback = feedback.strip()
    # kind "note", not "feedback": file feedback must not mark the plan as pending
    conversation.append(project_dir, Message(
        role="user", kind="note", phase="P4", text=f"`{path}`: {feedback or 'regenerate'}",
        payload={"file": path}))
    progress(f"Regenerating {path}...")
    inp = _file_input(project_dir, doc, path, current=code_store.read_file(project_dir, path),
                      feedback=[feedback] if feedback else [])
    content = run_file_agent(inp, project_dir)
    reopened = _reopen_if_approved(project_dir)
    code_store.write_file(project_dir, doc, path, content, "generated")
    doc = _finish(project_dir, doc)
    conversation.append(project_dir, Message(
        role="assistant", kind="code", phase="P4", text=f"Regenerated `{path}`.",
        payload={"files": [path]}))
    return StepResult(codegen=doc, generated=[path], reopened=reopened)


def save_file_edit(project_dir: Path, path: str, content: str) -> StepResult:
    """Save a manual edit. Raises CodeEditError (nothing written) if the file is invalid."""
    doc = code_store.load_document(project_dir)
    if doc is None or doc.plan.file(path) is None:
        raise ValueError(f"{path} is not part of the plan.")
    content = content.replace("\r\n", "\n")
    if problems := file_problems(doc.plan.file(path), content, doc.plan):
        raise CodeEditError(path, problems)
    reopened = _reopen_if_approved(project_dir)
    code_store.write_file(project_dir, doc, path, content, "edited")
    doc = _finish(project_dir, doc)
    conversation.append(project_dir, Message(
        role="user", kind="edit", phase="P4", text=f"Edited `src/{path}` manually.",
        payload={"file": path}))
    return StepResult(codegen=doc, reopened=reopened)
