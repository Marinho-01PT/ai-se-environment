"""P2 workflow: approved requirements -> UML design (four Mermaid diagrams) -> review.

UI-agnostic like core.requirements_flow: each step first persists the developer's input
(phase "P2" in conversation.json), then calls the design agent. After an LLMError the
input is kept, the state becomes READY_TO_GENERATE and `retry()` re-runs the agent.
Once P2 is approved, the same steps are P3 refinement: messages get phase "P3" and a change
reopens P3 (if approved) instead of P2. Changing an approved design reopens its phase.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from core import conversation, design_store, requirements_store
from core.conversation import Message
from core.design_store import DesignDocument
from core.orchestrator import Orchestrator, Phase, PhaseStatus
from se_agents.design_agent import DesignInput, run_design_agent
from tools.diagram_render import validate_mermaid

Progress = Callable[[str], None]

STATUS_GENERATING = "Designing the architecture and diagrams..."
STATUS_REGENERATING = "Revising the design with your feedback..."
STATUS_WRITING = "Writing design/*.mmd..."

DEFAULT_REQUEST = "Generate the UML design from the approved requirements."


class P2State(str, Enum):
    NEEDS_DESIGN = "needs_design"
    READY_TO_GENERATE = "ready_to_generate"   # input pending (e.g. after an LLM error)
    HAS_DESIGN = "has_design"


@dataclass
class StepResult:
    design: DesignDocument | None = None
    reopened: bool = False                      # the design phase was approved and reopened
    phase: str = "P2"                           # phase the change belongs to (P2 or P3)


def _noop(_: str) -> None:
    pass


# ---------------------------------------------------------------- state
DESIGN_PHASES = ("P2", "P3")


def _p2_messages(project_dir: Path) -> list[Message]:
    """Design conversation: P2 (initial design) and P3 (refinement) messages."""
    return [m for m in conversation.load(project_dir) if m.phase in DESIGN_PHASES]


def active_phase(project_dir: Path) -> Phase:
    """Design changes belong to P2 until it is approved, then to P3 (refinement)."""
    return Phase.P3 if Orchestrator(project_dir).status(Phase.P2) is PhaseStatus.APPROVED else Phase.P2


def _last_index(messages: list[Message], *kinds: str) -> int:
    for i in range(len(messages) - 1, -1, -1):
        if messages[i].kind in kinds:
            return i
    return -1


def p1_approved(project_dir: Path) -> bool:
    return Orchestrator(project_dir).status(Phase.P1) is PhaseStatus.APPROVED


def p2_state(project_dir: Path) -> P2State:
    messages = _p2_messages(project_dir)
    if _last_index(messages, "request", "feedback") > _last_index(messages, "design"):
        return P2State.READY_TO_GENERATE
    if design_store.load_document(project_dir) is not None:
        return P2State.HAS_DESIGN
    return P2State.NEEDS_DESIGN


def is_stale(project_dir: Path) -> bool:
    """True if the requirements changed after the design was generated."""
    design = design_store.load_document(project_dir)
    reqs = requirements_store.load_document(project_dir)
    return bool(design and reqs and design.requirements_revision != reqs.revision)


# ---------------------------------------------------------------- agent run
def _require_p1(project_dir: Path) -> None:
    if not p1_approved(project_dir):
        raise ValueError("Approve the requirements (P1) before working on the design.")


def _build_input(project_dir: Path) -> DesignInput:
    reqs = requirements_store.load_document(project_dir)
    if reqs is None:
        raise ValueError("There are no requirements to design from.")
    messages = _p2_messages(project_dir)
    last_design = _last_index(messages, "design")
    guidance = [m.payload["guidance"] for m in messages
                if m.kind == "request" and m.payload.get("guidance")]
    feedback = [m.text for i, m in enumerate(messages) if m.kind == "feedback" and i > last_design]
    return DesignInput(
        spec=reqs.spec,
        requirements_revision=reqs.revision,
        guidance=guidance,
        current=design_store.current_reply(project_dir),
        feedback=feedback,
    )


def _reopen_if_approved(project_dir: Path, phase: Phase) -> bool:
    orch = Orchestrator(project_dir)
    if orch.status(phase) is PhaseStatus.APPROVED:
        orch.reopen(phase)
        return True
    return False


def _run(project_dir: Path, progress: Progress) -> StepResult:
    phase = active_phase(project_dir)
    inp = _build_input(project_dir)
    progress(STATUS_REGENERATING if inp.current is not None else STATUS_GENERATING)
    reply = run_design_agent(inp, project_dir)

    progress(STATUS_WRITING)
    reopened = _reopen_if_approved(project_dir, phase)
    doc = design_store.commit_design(project_dir, reply, inp.requirements_revision)
    conversation.append(project_dir, Message(
        role="assistant", kind="design", phase=phase.value,
        text=(f"Design revision {doc.revision}: {len(doc.use_cases)} use cases, "
              f"{len(doc.classes)} classes, 4 diagrams. {doc.summary} See the Design tab."),
        payload={"revision": doc.revision},
    ))
    return StepResult(design=doc, reopened=reopened, phase=phase.value)


# ---------------------------------------------------------------- public steps
def generate_design(project_dir: Path, guidance: str | None = None,
                    progress: Progress = _noop) -> StepResult:
    """Create the first design (optional guidance, e.g. 'use FastAPI and SQLite')."""
    _require_p1(project_dir)
    if p2_state(project_dir) is not P2State.NEEDS_DESIGN:
        raise ValueError("A design already exists; give feedback to revise it.")
    guidance = (guidance or "").strip() or None
    conversation.append(project_dir, Message(
        role="user", kind="request", phase=active_phase(project_dir).value,
        text=guidance or DEFAULT_REQUEST,
        payload={"guidance": guidance},
    ))
    return _run(project_dir, progress)


def regenerate_with_feedback(project_dir: Path, feedback: str,
                             progress: Progress = _noop, payload: dict | None = None) -> StepResult:
    _require_p1(project_dir)
    if design_store.load_document(project_dir) is None:
        raise ValueError("Nothing to revise yet.")
    if not feedback.strip():
        raise ValueError("Please describe what should change.")
    conversation.append(project_dir, Message(
        role="user", kind="feedback", phase=active_phase(project_dir).value, text=feedback.strip(),
        payload=payload or {}))
    return _run(project_dir, progress)


def submit_message(project_dir: Path, text: str, progress: Progress = _noop) -> StepResult:
    """Free-form chat input, routed by the current P2 state."""
    state = p2_state(project_dir)
    if state is P2State.NEEDS_DESIGN:
        return generate_design(project_dir, text, progress)
    if state is P2State.HAS_DESIGN:
        return regenerate_with_feedback(project_dir, text, progress)
    _require_p1(project_dir)
    conversation.append(project_dir, Message(
        role="user", kind="feedback", phase=active_phase(project_dir).value, text=text.strip()))
    return _run(project_dir, progress)


def retry(project_dir: Path, progress: Progress = _noop) -> StepResult:
    """Re-run the agent on the pending input (after an LLM error)."""
    _require_p1(project_dir)
    if p2_state(project_dir) is not P2State.READY_TO_GENERATE:
        raise ValueError("Nothing to retry.")
    return _run(project_dir, progress)


def save_diagram_edit(project_dir: Path, kind: str, text: str) -> StepResult:
    """Validate and save a manually edited diagram. Raises DiagramError (nothing is
    written, P2 is not reopened) if the Mermaid syntax check fails."""
    validate_mermaid(kind, text)
    if design_store.load_document(project_dir) is None:
        raise ValueError("There is no design to edit yet.")
    phase = active_phase(project_dir)
    reopened = _reopen_if_approved(project_dir, phase)
    doc = design_store.save_diagram(project_dir, kind, text)
    conversation.append(project_dir, Message(
        role="user", kind="edit", phase=phase.value,
        text=f"Edited design/{kind}.mmd manually (design revision {doc.revision}).",
        payload={"revision": doc.revision, "diagram": kind},
    ))
    return StepResult(design=doc, reopened=reopened, phase=phase.value)
