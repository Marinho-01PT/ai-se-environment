"""P1 workflow: description -> clarifying questions <-> answers -> requirements.

UI-agnostic: the Streamlit app calls these functions; tests call them with the LLM mocked.
Each step first persists the developer's message, then calls the agent. If the LLM call
fails (LLMError), the developer's input is kept and the step can be retried with `retry()`.
"""

from __future__ import annotations

import difflib
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from core import conversation, requirements_store
from core.conversation import Message
from core.orchestrator import Orchestrator, Phase, PhaseStatus
from core.requirements_store import RequirementsDocument
from se_agents.requirements_agent import (
    MAX_QUESTION_ROUNDS,
    AgentInput,
    Assumption,
    ClarificationRound,
    QuestionsReply,
    RequirementsReply,
    run_requirements_agent,
)

Progress = Callable[[str], None]

ASSUMPTION_MATCH_MIN_SIMILARITY = 0.5

STATUS_ANALYSING = "Analysing description..."
STATUS_QUESTIONS = "Asking clarifying questions..."
STATUS_GENERATING = "Generating requirements..."
STATUS_REGENERATING = "Regenerating requirements with feedback..."
STATUS_WRITING = "Writing requirements.md..."


class P1State(str, Enum):
    NEEDS_DESCRIPTION = "needs_description"
    AWAITING_ANSWERS = "awaiting_answers"
    READY_TO_GENERATE = "ready_to_generate"   # input pending (e.g. after an LLM error)
    HAS_REQUIREMENTS = "has_requirements"


@dataclass
class StepResult:
    questions: QuestionsReply | None = None
    document: RequirementsDocument | None = None
    reopened: bool = False                      # P1 was approved and has been reopened


def _noop(_: str) -> None:
    pass


# ---------------------------------------------------------------- state
def _p1_messages(project_dir: Path) -> list[Message]:
    return [m for m in conversation.load(project_dir) if m.phase == "P1"]


def _last_index(messages: list[Message], *kinds: str) -> int:
    for i in range(len(messages) - 1, -1, -1):
        if messages[i].kind in kinds:
            return i
    return -1


def pending_questions(project_dir: Path) -> QuestionsReply | None:
    """The latest question round, if it has not been answered yet."""
    messages = _p1_messages(project_dir)
    i = _last_index(messages, "questions", "requirements")
    if i == -1 or messages[i].kind != "questions":
        return None
    if any(m.kind == "answers" for m in messages[i + 1 :]):
        return None
    return QuestionsReply.model_validate(messages[i].payload)


def question_rounds_used(project_dir: Path) -> int:
    """Question rounds since the last generated specification."""
    messages = _p1_messages(project_dir)
    start = _last_index(messages, "requirements") + 1
    return sum(1 for m in messages[start:] if m.kind == "questions")


def p1_state(project_dir: Path) -> P1State:
    messages = _p1_messages(project_dir)
    if not any(m.kind == "description" for m in messages):
        return P1State.NEEDS_DESCRIPTION
    if pending_questions(project_dir) is not None:
        return P1State.AWAITING_ANSWERS
    last_agent = _last_index(messages, "questions", "requirements")
    last_user = _last_index(messages, "description", "answers", "note", "feedback")
    if last_user > last_agent:
        return P1State.READY_TO_GENERATE
    if requirements_store.load_document(project_dir) is not None:
        return P1State.HAS_REQUIREMENTS
    return P1State.READY_TO_GENERATE


# ---------------------------------------------------------------- agent input
def _build_input(project_dir: Path, allow_questions: bool) -> AgentInput:
    messages = _p1_messages(project_dir)
    description = next(m.text for m in messages if m.kind == "description")
    last_req = _last_index(messages, "requirements")

    rounds: list[ClarificationRound] = []
    notes: list[str] = []
    feedback: list[str] = []
    for i, m in enumerate(messages):
        if m.kind == "questions":
            rounds.append(ClarificationRound(QuestionsReply.model_validate(m.payload).questions))
        elif m.kind == "answers" and rounds:
            rounds[-1].answers = list(m.payload.get("answers", []))
            rounds[-1].free_text = m.payload.get("free_text")
        elif m.kind == "note":
            notes.append(m.text)
        elif m.kind == "feedback" and i > last_req:
            feedback.append(m.text)  # earlier feedback is already reflected in the spec

    doc = requirements_store.load_document(project_dir)
    return AgentInput(
        description=description,
        rounds=rounds,
        notes=notes,
        current_spec=doc.spec if doc else None,
        feedback=feedback,
        allow_questions=allow_questions,
    )


def _unanswered_defaults(project_dir: Path) -> list[str]:
    """Default assumptions of questions left blank since the last specification."""
    messages = _p1_messages(project_dir)
    start = _last_index(messages, "requirements") + 1
    defaults: list[str] = []
    current: QuestionsReply | None = None
    for m in messages[start:]:
        if m.kind == "questions":
            current = QuestionsReply.model_validate(m.payload)
        elif m.kind == "answers" and current is not None:
            if m.payload.get("free_text") is None:
                answers = m.payload.get("answers", [])
                for i, q in enumerate(current.questions):
                    if i >= len(answers) or not answers[i]:
                        defaults.append(q.default_assumption)
            current = None
    return defaults


def _text_similarity(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, a.casefold().strip(" ."), b.casefold().strip(" .")).ratio()


def _ensure_assumptions(spec: RequirementsReply, defaults: list[str]) -> RequirementsReply:
    """Never invent silently: every unanswered question's default must be a recorded
    assumption. Adds those the model forgot."""
    added = list(spec.assumptions)
    for default in defaults:
        if not any(_text_similarity(default, a.text) >= ASSUMPTION_MATCH_MIN_SIMILARITY
                   for a in added):
            added.append(Assumption(text=default, source="unanswered_question"))
    return spec.model_copy(update={"assumptions": added})


# ---------------------------------------------------------------- core step
def _reopen_if_approved(project_dir: Path) -> bool:
    orch = Orchestrator(project_dir)
    if orch.status(Phase.P1) is PhaseStatus.APPROVED:
        orch.reopen(Phase.P1)
        return True
    return False


def _run(project_dir: Path, force_requirements: bool, progress: Progress) -> StepResult:
    allow_questions = not force_requirements and question_rounds_used(project_dir) < MAX_QUESTION_ROUNDS
    inp = _build_input(project_dir, allow_questions)
    if inp.feedback:
        progress(STATUS_REGENERATING)
    elif inp.rounds and not allow_questions:
        progress(STATUS_GENERATING)
    else:
        progress(STATUS_ANALYSING)

    reply = run_requirements_agent(inp, project_dir)

    if isinstance(reply, QuestionsReply):
        progress(STATUS_QUESTIONS)
        conversation.append(project_dir, Message(
            role="assistant", kind="questions", text=reply.understanding,
            payload=reply.model_dump(mode="json"),
        ))
        return StepResult(questions=reply)

    progress(STATUS_WRITING)
    spec = _ensure_assumptions(reply, _unanswered_defaults(project_dir))
    reopened = _reopen_if_approved(project_dir)
    doc = requirements_store.commit_spec(project_dir, spec, source="agent")
    conversation.append(project_dir, Message(
        role="assistant", kind="requirements",
        text=(f"Requirements revision {doc.revision}: {len(doc.spec.functional)} functional, "
              f"{len(doc.spec.non_functional)} non-functional, "
              f"{len(doc.spec.assumptions)} assumptions. See the Requirements tab."),
        payload={"revision": doc.revision},
    ))
    return StepResult(document=doc, reopened=reopened)


# ---------------------------------------------------------------- public steps
def submit_description(project_dir: Path, text: str, progress: Progress = _noop) -> StepResult:
    if p1_state(project_dir) is not P1State.NEEDS_DESCRIPTION:
        raise ValueError("A description already exists; send answers, notes or feedback instead.")
    conversation.append(project_dir, Message(role="user", kind="description", text=text.strip()))
    return _run(project_dir, force_requirements=False, progress=progress)


def submit_answers(
    project_dir: Path, answers: list[str | None], progress: Progress = _noop,
    force_requirements: bool = False,
) -> StepResult:
    """Answer the pending questions (None/blank = use the default assumption)."""
    pending = pending_questions(project_dir)
    if pending is None:
        raise ValueError("There are no pending questions.")
    cleaned = [(a or "").strip() or None for a in answers]
    cleaned += [None] * (len(pending.questions) - len(cleaned))
    lines = []
    for i, (q, a) in enumerate(zip(pending.questions, cleaned), start=1):
        lines.append(f"**Q{i}. {q.question}**  \n{a or f'_(no answer, assume: {q.default_assumption})_'}")
    conversation.append(project_dir, Message(
        role="user", kind="answers", text="\n\n".join(lines),
        payload={"answers": cleaned[: len(pending.questions)]},
    ))
    return _run(project_dir, force_requirements=force_requirements, progress=progress)


def generate_now(project_dir: Path, progress: Progress = _noop) -> StepResult:
    """Skip remaining questions: blank answers become assumptions; no more questions."""
    if pending_questions(project_dir) is not None:
        return submit_answers(project_dir, [], progress, force_requirements=True)
    return _run(project_dir, force_requirements=True, progress=progress)


def regenerate_with_feedback(project_dir: Path, feedback: str, progress: Progress = _noop) -> StepResult:
    if requirements_store.load_document(project_dir) is None:
        raise ValueError("Nothing to regenerate yet.")
    conversation.append(project_dir, Message(role="user", kind="feedback", text=feedback.strip()))
    return _run(project_dir, force_requirements=True, progress=progress)


def submit_message(project_dir: Path, text: str, progress: Progress = _noop) -> StepResult:
    """Free-form chat input, routed by the current P1 state."""
    text = text.strip()
    state = p1_state(project_dir)
    if state is P1State.NEEDS_DESCRIPTION:
        return submit_description(project_dir, text, progress)
    if state is P1State.AWAITING_ANSWERS:
        conversation.append(project_dir, Message(
            role="user", kind="answers", text=text, payload={"free_text": text}))
        return _run(project_dir, force_requirements=False, progress=progress)
    if state is P1State.HAS_REQUIREMENTS:
        return regenerate_with_feedback(project_dir, text, progress)
    conversation.append(project_dir, Message(role="user", kind="note", text=text))
    return _run(project_dir, force_requirements=False, progress=progress)


def retry(project_dir: Path, progress: Progress = _noop) -> StepResult:
    """Re-run the agent on the pending input (after an LLM error)."""
    if p1_state(project_dir) is not P1State.READY_TO_GENERATE:
        raise ValueError("Nothing to retry.")
    messages = _p1_messages(project_dir)
    force = messages[-1].kind == "feedback"
    return _run(project_dir, force_requirements=force, progress=progress)


def save_markdown_edit(project_dir: Path, markdown: str) -> StepResult:
    """Validate the developer's edited requirements.md and fold it into requirements.json.
    Raises RequirementsParseError (nothing is written) if the structure is invalid."""
    spec = requirements_store.parse_markdown(markdown)
    reopened = _reopen_if_approved(project_dir)
    doc = requirements_store.commit_spec(project_dir, spec, source="edit")
    conversation.append(project_dir, Message(
        role="user", kind="edit",
        text=f"Edited requirements.md manually (revision {doc.revision}).",
        payload={"revision": doc.revision},
    ))
    return StepResult(document=doc, reopened=reopened)
