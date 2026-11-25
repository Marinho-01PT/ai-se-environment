"""P7 workflow: change requests propagated through every artefact, and drift detection.

Change requests (CR-001, ...):
1. `analyse_change`: one structured call -> ImpactAnalysis (requirement changes, design
   changes, existing code and test files to update), checked against the project.
2. The developer reviews it and starts `apply_change` (or `discard_change`).
3. `apply_change` runs the steps in order and is resumable after an error:
   requirements (requirements agent, new revision with stable ids) -> design (design agent)
   -> code (one call per named file) -> tests (one call per named test file; new
   requirement ids are added to the first named test file) -> verify (test run + fix loop,
   start check if P6 exists, drift check).
   Earlier phases stay approved: P7 owns these changes (like P3/P5/P6 own theirs).
Drift (class diagram vs code, tools.drift):
- `run_drift_check` (free) -> findings; the developer sets a resolution per finding:
  "diagram" (update the diagram from the code, deterministic), "code" (one call per file),
  or "ignore". `apply_drift` applies them, re-runs the tests if code changed, re-checks.
Gate (core.orchestrator): no open change request, a drift check of the current files with
no open findings, green tests of the current code, a passed start check (if P6 exists).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from core import (
    code_store,
    conversation,
    deploy_flow,
    design_store,
    requirements_store,
    test_flow,
    test_store,
    traceability,
)
from core.code_flow import _file_input as code_file_input
from core.conversation import Message
from core.orchestrator import Orchestrator, Phase, PhaseStatus
from se_agents.code_agent import run_file_agent
from se_agents.design_agent import ClassTrace, DesignInput, run_design_agent
from se_agents.maintenance_agent import ImpactAnalysis, ImpactInput, analysis_model_for, run_impact_agent
from se_agents.requirements_agent import AgentInput, run_requirements_agent
from se_agents.test_agent import run_test_file_agent
from tools import file_io
from tools.ast_parser import REQ_REF
from tools.drift import DriftFinding, apply_to_diagram, detect_drift

Progress = Callable[[str], None]

META_FILE = "maintenance.json"
STEPS = ("requirements", "design", "code", "tests", "verify")
STATUS_ANALYSING = "Analysing the impact of the change..."
STATUS_DRIFT = "Comparing the class diagram with the code..."

CrStatus = Literal["analysed", "applying", "applied", "failed", "discarded"]
Resolution = Literal["open", "diagram", "code", "ignore"]


class ChangeStep(BaseModel):
    name: str
    status: Literal["pending", "done", "failed"] = "pending"
    detail: str = ""


class ChangeRequest(BaseModel):
    id: str
    request: str
    created_at: str
    status: CrStatus = "analysed"
    analysis: ImpactAnalysis
    steps: list[ChangeStep] = Field(default_factory=lambda: [ChangeStep(name=s) for s in STEPS])
    new_req_ids: list[str] = Field(default_factory=list)
    result: str = ""

    def step(self, name: str) -> ChangeStep:
        return next(s for s in self.steps if s.name == name)


class DriftItem(BaseModel):
    id: str
    kind: str
    element: str
    class_name: str
    member: str = ""
    file: str = ""
    detail: str = ""
    label: str = ""
    resolution: Resolution = "open"

    def key(self) -> tuple:
        return (self.kind, self.element, self.class_name, self.member)


class MaintenanceDocument(BaseModel):
    project: str
    changes: list[ChangeRequest] = Field(default_factory=list)
    drift: list[DriftItem] = Field(default_factory=list)
    drift_checked_at: str | None = None
    drift_fingerprint: str | None = None
    updated_at: str

    def change(self, cr_id: str) -> ChangeRequest:
        cr = next((c for c in self.changes if c.id == cr_id), None)
        if cr is None:
            raise ValueError(f"Unknown change request: {cr_id}")
        return cr

    def open_changes(self) -> list[ChangeRequest]:
        return [c for c in self.changes if c.status in ("analysed", "applying", "failed")]


@dataclass
class StepResult:
    maintenance: MaintenanceDocument | None = None
    change: ChangeRequest | None = None
    reopened: bool = False
    phase: str = "P7"
    action: str = ""             # analyse | apply | discard | drift | resolve


def _noop(_: str) -> None:
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def drift_fingerprint(project_dir: Path) -> str:
    return file_io.fingerprint(project_dir, ("src", "design"))


# ---------------------------------------------------------------- persistence
def load_document(project_dir: Path) -> MaintenanceDocument | None:
    raw = file_io.read_text(project_dir, META_FILE)
    return MaintenanceDocument.model_validate_json(raw) if raw is not None else None


def _load_or_new(project_dir: Path) -> MaintenanceDocument:
    return load_document(project_dir) or MaintenanceDocument(project=Path(project_dir).name,
                                                             updated_at=_now())


def _save(project_dir: Path, doc: MaintenanceDocument) -> None:
    doc.updated_at = _now()
    file_io.write_text(project_dir, META_FILE, doc.model_dump_json(indent=2) + "\n")


def _require_p6(project_dir: Path) -> None:
    if Orchestrator(project_dir).status(Phase.P6) is not PhaseStatus.APPROVED:
        raise ValueError("Approve the deployment (P6) before maintenance.")


def _reopen_if_approved(project_dir: Path) -> bool:
    orch = Orchestrator(project_dir)
    if orch.status(Phase.P7) is PhaseStatus.APPROVED:
        orch.reopen(Phase.P7)
        return True
    return False


def drift_is_current(project_dir: Path, doc: MaintenanceDocument | None) -> bool:
    return bool(doc and doc.drift_fingerprint == drift_fingerprint(project_dir))


# ---------------------------------------------------------------- change requests
def analyse_change(project_dir: Path, request: str, progress: Progress = _noop) -> StepResult:
    _require_p6(project_dir)
    request = request.strip()
    if not request:
        raise ValueError("Describe the change.")
    reqs = requirements_store.load_document(project_dir)
    design = design_store.load_document(project_dir)
    codegen = code_store.load_document(project_dir)
    testing = test_store.load_document(project_dir)
    conversation.append(project_dir, Message(role="user", kind="request", phase="P7", text=request))
    rows = traceability.save_matrix(project_dir)
    inp = ImpactInput(
        request=request, spec=reqs.spec,
        design={"summary": design.summary,
                "use_cases": [u.model_dump() for u in design.use_cases],
                "classes": [{"name": c.name, "responsibility": c.responsibility, "req_ids": c.req_ids}
                            for c in design.classes]},
        code_files=[{"path": f.path, "purpose": f.purpose, "classes": f.classes} for f in codegen.plan.files],
        test_files=[{"path": f.path, "kind": f.kind, "req_ids": f.req_ids} for f in testing.plan.files],
        matrix=[{"req": r.req_id, "title": r.title, "classes": r.classes, "code": r.code_files,
                 "tests": r.test_files} for r in rows],
    )
    model = analysis_model_for(
        {r.id for r in reqs.spec.functional} | {r.id for r in reqs.spec.non_functional},
        {c.name for c in design.classes}, {f.path for f in codegen.plan.files},
        {f.path for f in testing.plan.files})
    progress(STATUS_ANALYSING)
    analysis = run_impact_agent(inp, model, project_dir)
    doc = _load_or_new(project_dir)
    cr = ChangeRequest(id=f"CR-{len(doc.changes) + 1:03d}", request=request, created_at=_now(),
                       analysis=ImpactAnalysis.model_validate(analysis.model_dump()))
    doc.changes.append(cr)
    reopened = _reopen_if_approved(project_dir)
    _save(project_dir, doc)
    conversation.append(project_dir, Message(
        role="assistant", kind="impact", phase="P7",
        text=(f"{cr.id} impact analysis: {analysis.summary} "
              f"{len(analysis.requirement_changes)} requirement change(s), "
              f"{len(analysis.code_files)} code file(s), {len(analysis.test_files)} test file(s). "
              "Review it in the Maintenance tab and apply it."),
        payload={"change": cr.id}))
    return StepResult(maintenance=doc, change=cr, reopened=reopened, action="analyse")


def discard_change(project_dir: Path, cr_id: str) -> StepResult:
    doc = load_document(project_dir)
    cr = doc.change(cr_id)
    if cr.status not in ("analysed", "failed"):
        raise ValueError(f"{cr_id} cannot be discarded in status {cr.status}.")
    cr.status = "discarded"
    _save(project_dir, doc)
    return StepResult(maintenance=doc, change=cr, action="discard")


def _change_feedback(cr: ChangeRequest) -> list[str]:
    a = cr.analysis
    lines = [f"Change request {cr.id}: {cr.request}"]
    lines += [f"{c.action.upper()} {c.id or 'new requirement'}: {c.description}"
              for c in a.requirement_changes]
    return lines


def _step_requirements(project_dir: Path, cr: ChangeRequest, progress: Progress) -> str:
    progress(f"{cr.id}: updating the requirements...")
    previous = requirements_store.load_document(project_dir)
    description = next((m.text for m in conversation.load(project_dir)
                        if m.phase == "P1" and m.kind == "description"), previous.spec.summary)
    reply = run_requirements_agent(AgentInput(
        description=description, current_spec=previous.spec, feedback=_change_feedback(cr),
        allow_questions=False), project_dir)
    doc = requirements_store.commit_spec(project_dir, reply, source="agent")
    old_ids = {r.id for r in previous.spec.functional} | {r.id for r in previous.spec.non_functional}
    cr.new_req_ids = [r.id for r in doc.spec.functional + doc.spec.non_functional if r.id not in old_ids]
    return (f"requirements revision {doc.revision}"
            + (f", new: {', '.join(cr.new_req_ids)}" if cr.new_req_ids else ""))


def _step_design(project_dir: Path, cr: ChangeRequest, progress: Progress) -> str:
    progress(f"{cr.id}: updating the design...")
    reqs = requirements_store.load_document(project_dir)
    reply = run_design_agent(DesignInput(
        spec=reqs.spec, requirements_revision=reqs.revision,
        current=design_store.current_reply(project_dir),
        feedback=[f"Change request {cr.id}: {cr.request}", cr.analysis.design_changes]), project_dir)
    doc = design_store.commit_design(project_dir, reply, reqs.revision)
    return f"design revision {doc.revision}"


def _step_code(project_dir: Path, cr: ChangeRequest, progress: Progress) -> str:
    codegen = code_store.load_document(project_dir)
    files = cr.analysis.code_files
    for i, f in enumerate(files, start=1):
        progress(f"{cr.id}: updating code {i}/{len(files)}: {f.path}...")
        inp = code_file_input(project_dir, codegen, f.path, current=code_store.read_file(project_dir, f.path),
                              feedback=[f"Change request {cr.id}: {cr.request}",
                                        f"Instructions: {f.instructions}", f"Reason: {f.reason}"])
        code_store.write_file(project_dir, codegen, f.path, run_file_agent(inp, project_dir), "edited")
        code_store.save_document(project_dir, codegen)
    codegen.design_revision = design_store.load_document(project_dir).revision
    codegen.requirements_revision = requirements_store.load_document(project_dir).revision
    codegen.problems = code_store.check(project_dir, codegen)
    code_store.save_document(project_dir, codegen)
    return f"{len(files)} code file(s)" + (f", {len(codegen.problems)} static problem(s)" if codegen.problems else "")


def _step_tests(project_dir: Path, cr: ChangeRequest, progress: Progress) -> str:
    testing = test_store.load_document(project_dir)
    files = cr.analysis.test_files
    if cr.new_req_ids and files:   # new requirements are covered by the first named test file
        first = testing.plan.file(files[0].path)
        updated = first.model_copy(update={"req_ids": list(dict.fromkeys(first.req_ids + cr.new_req_ids))})
        testing.plan = testing.plan.model_copy(update={
            "files": [updated if f.path == first.path else f for f in testing.plan.files]})
        test_store.save_document(project_dir, testing)
    src = {p: c for p, c in code_store.sources(project_dir).items() if p.endswith(".py")}
    for i, f in enumerate(files, start=1):
        progress(f"{cr.id}: updating tests {i}/{len(files)}: {f.path}...")
        inp = test_flow._test_input(project_dir, testing, f.path, test_store.read_file(project_dir, f.path),
                                    [f"Change request {cr.id}: {cr.request}",
                                     f"Instructions: {f.instructions}", f"Reason: {f.reason}"])
        test_store.write_file(project_dir, testing, f.path, run_test_file_agent(inp, src, project_dir), "edited")
        test_store.save_document(project_dir, testing)
    return f"{len(files)} test file(s)"


def _step_verify(project_dir: Path, cr: ChangeRequest, progress: Progress) -> tuple[bool, str]:
    if not test_flow.environment_ready(project_dir):
        return False, "test environment missing (set it up in the Tests tab)"
    progress(f"{cr.id}: running the tests...")
    run = test_flow.run_tests(project_dir, label=cr.id).testing.last_run
    if not run.green:
        progress(f"{cr.id}: tests failing, starting the fix loop...")
        run = test_flow.auto_fix(project_dir, progress, reopen=False).testing.last_run
    parts = [f"tests: {test_store.summary(run)}"]
    ok = run.green
    if deploy_flow.load_document(project_dir) is not None:
        start = deploy_flow.run_start_check(project_dir, progress).deploy.start_check
        parts.append("start check passed" if start.ok else f"start check failed ({start.message})")
        ok = ok and start.ok
    _drift_check(project_dir, _load_or_new(project_dir))
    return ok, "; ".join(parts)


_STEP_FUNCS = {"requirements": _step_requirements, "design": _step_design,
               "code": _step_code, "tests": _step_tests}


def apply_change(project_dir: Path, cr_id: str, progress: Progress = _noop) -> StepResult:
    """Run the remaining steps of a change request (resumes after an error)."""
    _require_p6(project_dir)
    doc = load_document(project_dir)
    cr = doc.change(cr_id)
    if cr.status not in ("analysed", "applying", "failed"):
        raise ValueError(f"{cr_id} is {cr.status}.")
    reopened = _reopen_if_approved(project_dir)
    cr.status = "applying"
    _save(project_dir, doc)
    try:
        for name in STEPS:
            step = cr.step(name)
            if step.status == "done" and name != "verify":
                continue
            if name == "verify":
                ok, detail = _step_verify(project_dir, cr, progress)
                doc = load_document(project_dir)          # the drift check saved the document
                cr = doc.change(cr_id)
                step = cr.step(name)
                step.status, step.detail = ("done" if ok else "failed"), detail
                cr.status = "applied" if ok else "failed"
                cr.result = detail
            else:
                step.detail = _STEP_FUNCS[name](project_dir, cr, progress)
                step.status = "done"
            _save(project_dir, doc)
    except Exception as exc:
        step.status, step.detail = "failed", str(getattr(exc, "user_message", exc))
        cr.status = "failed"
        _save(project_dir, doc)
        raise
    traceability.save_matrix(project_dir)
    conversation.append(project_dir, Message(
        role="assistant", kind="change", phase="P7",
        text=(f"{'✅' if cr.status == 'applied' else '⚠️'} {cr.id} {cr.status}: "
              + "; ".join(f"{s.name}: {s.detail}" for s in cr.steps if s.detail)),
        payload={"change": cr.id, "status": cr.status}))
    return StepResult(maintenance=doc, change=cr, reopened=reopened, action="apply")


# ---------------------------------------------------------------- drift
def _frontend_classes(codegen) -> set[str]:
    return {c for f in codegen.plan.files if not f.path.endswith(".py") for c in f.classes}


def _drift_check(project_dir: Path, doc: MaintenanceDocument) -> list[DriftItem]:
    codegen = code_store.load_document(project_dir)
    diagram = design_store.read_diagrams(project_dir)["class"] or ""
    files = {p: c for p, c in code_store.sources(project_dir).items() if p.endswith(".py")}
    previous = {item.key(): item.resolution for item in doc.drift}
    items = []
    for f in detect_drift(diagram, files, _frontend_classes(codegen)):
        item = DriftItem(**asdict(f), label=f.label)
        if previous.get(item.key()) == "ignore":     # keep "ignore" decisions across checks
            item.resolution = "ignore"
        items.append(item)
    doc.drift = items
    doc.drift_checked_at = _now()
    doc.drift_fingerprint = drift_fingerprint(project_dir)
    _save(project_dir, doc)
    return items


def run_drift_check(project_dir: Path, progress: Progress = _noop) -> StepResult:
    _require_p6(project_dir)
    progress(STATUS_DRIFT)
    doc = _load_or_new(project_dir)
    items = _drift_check(project_dir, doc)
    conversation.append(project_dir, Message(
        role="assistant", kind="drift", phase="P7",
        text=(f"Drift check: {len(items)} difference(s) between the class diagram and the code."
              if items else "Drift check: the class diagram and the code agree."),
        payload={"findings": len(items)}))
    return StepResult(maintenance=doc, action="drift")


def set_resolution(project_dir: Path, item_id: str, resolution: Resolution) -> MaintenanceDocument:
    doc = load_document(project_dir)
    item = next((d for d in doc.drift if d.id == item_id), None)
    if item is None:
        raise ValueError(f"Unknown drift finding: {item_id}")
    item.resolution = resolution
    _save(project_dir, doc)
    return doc


def set_all_resolutions(project_dir: Path, resolution: Resolution) -> MaintenanceDocument:
    doc = load_document(project_dir)
    for item in doc.drift:
        if item.resolution == "open":
            item.resolution = resolution
    _save(project_dir, doc)
    return doc


def _class_traces_for(project_dir: Path, findings: list[DriftFinding]) -> tuple[list[ClassTrace], list[str]]:
    add, remove = [], []
    for f in findings:
        if f.element != "class":
            continue
        if f.kind == "missing_in_code":
            remove.append(f.class_name)
        else:
            source = code_store.read_file(project_dir, f.file) or ""
            doc = ""
            try:
                import ast
                node = next(n for n in ast.parse(source).body
                            if isinstance(n, ast.ClassDef) and n.name == f.class_name)
                doc = (ast.get_docstring(node) or "").split("\n")[0]
            except (SyntaxError, StopIteration):
                pass
            add.append(ClassTrace(name=f.class_name,
                                  responsibility=doc or f"Defined in src/{f.file} (added from the code).",
                                  req_ids=sorted(set(REQ_REF.findall(source)))))
    return add, remove


def apply_drift(project_dir: Path, progress: Progress = _noop) -> StepResult:
    """Apply the chosen resolutions: update the diagram and/or the code, then re-check."""
    _require_p6(project_dir)
    doc = load_document(project_dir)
    if doc is None or not doc.drift:
        raise ValueError("Run the drift check first.")
    if not drift_is_current(project_dir, doc):
        raise ValueError("The design or code changed since the drift check; run it again.")
    chosen = [d for d in doc.drift if d.resolution in ("diagram", "code")]
    if not chosen:
        raise ValueError("Choose 'update diagram' or 'fix code' for at least one finding.")
    reopened = _reopen_if_approved(project_dir)
    to_finding = lambda d: DriftFinding(d.id, d.kind, d.element, d.class_name, d.member, d.file, d.detail)  # noqa: E731
    diagram_items = [to_finding(d) for d in chosen if d.resolution == "diagram"]
    code_items = [d for d in chosen if d.resolution == "code"]
    summary = []
    if diagram_items:
        progress(f"Updating the class diagram ({len(diagram_items)} change(s))...")
        new_diagram = apply_to_diagram(design_store.read_diagrams(project_dir)["class"], diagram_items)
        add, remove = _class_traces_for(project_dir, diagram_items)
        design_store.save_diagram(project_dir, "class", new_diagram)
        if add or remove:
            design_store.update_classes(project_dir, add, remove)
        summary.append(f"class diagram: {len(diagram_items)} change(s)")
    if code_items:
        codegen = code_store.load_document(project_dir)
        by_file: dict[str, list[DriftItem]] = {}
        for d in code_items:
            path = d.file or next((f.path for f in codegen.plan.files if d.class_name in f.classes), "")
            if path:
                by_file.setdefault(path, []).append(d)
        for i, (path, items) in enumerate(by_file.items(), start=1):
            progress(f"Aligning code with the diagram {i}/{len(by_file)}: {path}...")
            wanted = [("Implement" if d.kind == "missing_in_code" else "Remove (or make private)")
                      + f" {d.element} {d.class_name}{'.' + d.member if d.member else ''}"
                      + " so the code matches the class diagram." for d in items]
            inp = code_file_input(project_dir, codegen, path, current=code_store.read_file(project_dir, path),
                                  feedback=wanted)
            code_store.write_file(project_dir, codegen, path, run_file_agent(inp, project_dir), "edited")
        codegen.problems = code_store.check(project_dir, codegen)
        code_store.save_document(project_dir, codegen)
        summary.append(f"code: {len(by_file)} file(s)")
        if test_flow.environment_ready(project_dir):
            progress("Running the tests...")
            run = test_flow.run_tests(project_dir, label="drift fix").testing.last_run
            summary.append(f"tests: {test_store.summary(run)}")
        if deploy_flow.load_document(project_dir) is not None:
            deploy_flow.run_start_check(project_dir, progress)
    doc = load_document(project_dir)
    remaining = _drift_check(project_dir, doc)
    summary.append(f"{len(remaining)} difference(s) left")
    conversation.append(project_dir, Message(role="assistant", kind="drift", phase="P7",
                                             text="Drift resolved: " + "; ".join(summary) + ".",
                                             payload={"findings": len(remaining)}))
    return StepResult(maintenance=doc, reopened=reopened, action="resolve")


def report(project_dir: Path) -> dict:
    """Small status summary for the UI and the gate."""
    doc = load_document(project_dir)
    return {
        "open_changes": [c.id for c in doc.open_changes()] if doc else [],
        "open_drift": [d.id for d in doc.drift if d.resolution == "open"] if doc else [],
        "drift_current": drift_is_current(project_dir, doc),
    }

