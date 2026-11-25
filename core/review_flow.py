"""P3 workflow: review the approved design, decide on each suggestion, apply accepted ones.

1. `run_review`: deterministic checks (tools.design_lint, free) plus one LLM review call
   produce a list of suggestions, stored in design/review.json.
2. `decide`: the developer accepts or rejects each suggestion (no LLM call).
3. `apply_accepted`: one design-agent call applies every accepted suggestion (through
   core.design_flow, so the revision gets phase "P3", the usual retry and history).
P3 can be approved once a review exists and no suggestion is open or accepted-but-unapplied
(enforced by core.orchestrator).
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from core import conversation, design_flow, design_store, requirements_store
from core.conversation import Message
from core.orchestrator import Orchestrator, Phase, PhaseStatus
from se_agents.design_review_agent import ReviewInput, run_review_agent
from tools import file_io
from tools.design_lint import lint_design

Progress = Callable[[str], None]

REVIEW_FILE = "design/review.json"
STATUS_CHECKING = "Running automatic design checks..."
STATUS_REVIEWING = "Reviewing the design..."
STATUS_APPLYING = "Applying the accepted suggestions..."

Status = Literal["open", "accepted", "rejected", "applied"]
SEVERITY_ORDER = {"high": 0, "medium": 1, "low": 2}


class Suggestion(BaseModel):
    id: str                                  # S-01, S-02, ...
    source: Literal["check", "review"]       # deterministic check or LLM review
    category: str
    severity: Literal["high", "medium", "low"]
    title: str
    rationale: str
    proposed_change: str
    affects: list[str] = Field(default_factory=list)
    req_ids: list[str] = Field(default_factory=list)
    status: Status = "open"
    applied_in: int | None = None            # design revision that applied it


class ReviewDocument(BaseModel):
    design_revision: int                     # revision that was reviewed
    created_at: str
    assessment: str
    suggestions: list[Suggestion] = Field(default_factory=list)

    def count(self, status: Status) -> int:
        return sum(1 for s in self.suggestions if s.status == status)


def _noop(_: str) -> None:
    pass


# ---------------------------------------------------------------- persistence
def load_review(project_dir: Path) -> ReviewDocument | None:
    raw = file_io.read_text(project_dir, REVIEW_FILE)
    return ReviewDocument.model_validate_json(raw) if raw is not None else None


def save_review(project_dir: Path, review: ReviewDocument) -> None:
    file_io.write_text(project_dir, REVIEW_FILE, review.model_dump_json(indent=2) + "\n")


def is_outdated(project_dir: Path) -> bool:
    """True if the design changed after the review (a new review would see the changes)."""
    review, design = load_review(project_dir), design_store.load_document(project_dir)
    return bool(review and design and review.design_revision != design.revision)


# ---------------------------------------------------------------- steps
def _require_p2(project_dir: Path) -> None:
    if Orchestrator(project_dir).status(Phase.P2) is not PhaseStatus.APPROVED:
        raise ValueError("Approve the design (P2) before reviewing it.")


def _reopen_p3(project_dir: Path) -> bool:
    orch = Orchestrator(project_dir)
    if orch.status(Phase.P3) is PhaseStatus.APPROVED:
        orch.reopen(Phase.P3)
        return True
    return False


def run_review(project_dir: Path, progress: Progress = _noop) -> ReviewDocument:
    """Checks + one LLM review of the current design. Replaces the previous review."""
    _require_p2(project_dir)
    design = design_store.load_document(project_dir)
    reqs = requirements_store.load_document(project_dir)
    if design is None or reqs is None:
        raise ValueError("There is no design to review.")

    progress(STATUS_CHECKING)
    findings = lint_design(design_store.read_diagrams(project_dir),
                           {c.name: c.req_ids for c in design.classes})
    progress(STATUS_REVIEWING)
    reply = run_review_agent(ReviewInput(reqs.spec, design_store.current_reply(project_dir), findings),
                             project_dir)

    items = [dict(source="check", category=f.category, severity=f.severity, title=f.title,
                  rationale=f.detail, proposed_change=f.detail, affects=f.affects) for f in findings]
    items += [dict(source="review", **s.model_dump()) for s in reply.suggestions]
    items.sort(key=lambda i: SEVERITY_ORDER[i["severity"]])
    review = ReviewDocument(
        design_revision=design.revision,
        created_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        assessment=reply.assessment,
        suggestions=[Suggestion(id=f"S-{n:02d}", **i) for n, i in enumerate(items, start=1)],
    )
    _reopen_p3(project_dir)
    save_review(project_dir, review)
    conversation.append(project_dir, Message(
        role="assistant", kind="review", phase="P3",
        text=(f"Review of design revision {design.revision}: {len(review.suggestions)} suggestion(s) "
              f"({len(findings)} from automatic checks). {reply.assessment} "
              "Decide on each one in the Design tab → Review."),
        payload={"design_revision": design.revision},
    ))
    return review


def decide(project_dir: Path, suggestion_id: str, status: Status) -> ReviewDocument:
    """Accept, reject or reopen one suggestion (no LLM call)."""
    if status not in ("open", "accepted", "rejected"):
        raise ValueError(f"Invalid decision: {status}")
    review = load_review(project_dir)
    if review is None:
        raise ValueError("There is no review yet.")
    item = next((s for s in review.suggestions if s.id == suggestion_id), None)
    if item is None:
        raise ValueError(f"Unknown suggestion: {suggestion_id}")
    if item.status == "applied":
        raise ValueError(f"{suggestion_id} has already been applied.")
    if item.status != status:
        item.status = status
        if status != "rejected" and Orchestrator(project_dir).status(Phase.P3) is PhaseStatus.APPROVED:
            _reopen_p3(project_dir)
        save_review(project_dir, review)
    return review


def feedback_for(suggestions: list[Suggestion], note: str = "") -> str:
    lines = ["Apply these accepted review suggestions:"]
    lines += [f"- {s.id} {s.title}: {s.proposed_change}" for s in suggestions]
    if note.strip():
        lines.append(f"Additional note from the developer: {note.strip()}")
    return "\n".join(lines)


def apply_accepted(project_dir: Path, note: str = "",
                   progress: Progress = _noop) -> design_flow.StepResult:
    """One design-agent call that applies all accepted suggestions."""
    _require_p2(project_dir)
    review = load_review(project_dir)
    accepted = [s for s in review.suggestions if s.status == "accepted"] if review else []
    if not accepted:
        raise ValueError("Accept at least one suggestion first.")
    progress(STATUS_APPLYING)
    result = design_flow.regenerate_with_feedback(
        project_dir, feedback_for(accepted, note), progress,
        payload={"suggestions": [s.id for s in accepted]})
    sync_applied(project_dir)
    return result


def sync_applied(project_dir: Path) -> ReviewDocument | None:
    """Mark accepted suggestions as applied once a design revision followed the feedback
    message that carried them (also after a retry of a failed apply call)."""
    review = load_review(project_dir)
    if review is None:
        return None
    messages = [m for m in conversation.load(project_dir) if m.phase == "P3"]
    # ids restart with every review, so only feedback after the latest review counts
    last_review = max((i for i, m in enumerate(messages) if m.kind == "review"), default=-1)
    messages = messages[last_review + 1:]
    changed = False
    for i, m in enumerate(messages):
        ids = m.payload.get("suggestions") if m.kind == "feedback" else None
        if not ids:
            continue
        design_msg = next((d for d in messages[i + 1:] if d.kind == "design"), None)
        if design_msg is None:
            continue
        for s in review.suggestions:
            if s.id in ids and s.status == "accepted":
                s.status, s.applied_in = "applied", design_msg.payload.get("revision")
                changed = True
    if changed:
        save_review(project_dir, review)
    return review
