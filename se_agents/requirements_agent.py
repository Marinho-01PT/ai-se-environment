"""P1 Requirements agent.

Turns a developer's description (plus clarification rounds and feedback) into either
clarifying questions or a structured requirements specification.

All LLM access goes through core.llm (make_agent + run_structured_sync), which handles
prompt-based JSON, validation with one repair retry, backoff retries and caching.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    RootModel,
    model_validator,
)

from core.llm import make_agent, run_structured_sync

MAX_QUESTIONS = 5
MAX_QUESTION_ROUNDS = 3

REQ_ID_PATTERN = r"^REQ-\d{3}$"
NFR_ID_PATTERN = r"^NFR-\d{3}$"

Text = Annotated[str, Field(min_length=1)]
Priority = Literal["must", "should", "could"]
NfrCategory = Literal[
    "performance", "security", "usability", "reliability", "availability",
    "maintainability", "portability", "compliance", "other",
]
QuestionTopic = Literal[
    "users_roles", "data", "persistence", "ui", "integrations",
    "constraints", "edge_cases", "scope", "other",
]


class _Model(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="ignore")


# ---------------------------------------------------------------- output models
class ClarifyingQuestion(_Model):
    topic: QuestionTopic
    question: Text
    reason: Text = Field(description="Why the answer changes the requirements.")
    default_assumption: Text = Field(
        description="What will be assumed (and recorded as an assumption) if unanswered."
    )


class AcceptanceCriterion(_Model):
    given: Text
    when: Text
    then: Text = Field(description="Observable, testable outcome.")


class FunctionalRequirement(_Model):
    id: str | None = Field(None, pattern=REQ_ID_PATTERN)
    title: Text
    statement: Text = Field(description='One behaviour, phrased "The system shall ...".')
    actors: list[Text] = Field(min_length=1)
    priority: Priority
    rationale: Text
    acceptance_criteria: list[AcceptanceCriterion] = Field(min_length=1)


class NonFunctionalRequirement(_Model):
    id: str | None = Field(None, pattern=NFR_ID_PATTERN)
    title: Text
    category: NfrCategory
    statement: Text = Field(description="Must contain a measurable threshold.")
    acceptance_criteria: list[AcceptanceCriterion] = Field(min_length=1)


class Actor(_Model):
    name: Text
    description: Text


class Assumption(_Model):
    text: Text
    source: Literal["unanswered_question", "inferred"]
    related: list[str] = Field(default_factory=list, description="REQ-/NFR- ids it affects.")


class QuestionsReply(_Model):
    status: Literal["questions"]
    understanding: Text = Field(description="What is already understood, 1-3 sentences.")
    questions: list[ClarifyingQuestion] = Field(min_length=1, max_length=MAX_QUESTIONS)


class RequirementsReply(_Model):
    status: Literal["requirements"]
    summary: Text
    actors: list[Actor] = Field(min_length=1)
    functional: list[FunctionalRequirement] = Field(min_length=1)
    non_functional: list[NonFunctionalRequirement] = Field(default_factory=list)
    assumptions: list[Assumption] = Field(default_factory=list)
    out_of_scope: list[Text] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check_consistency(self) -> RequirementsReply:
        problems: list[str] = []
        for label, items in (("functional", self.functional), ("non_functional", self.non_functional)):
            ids = [i.id for i in items if i.id]
            dupes = sorted({i for i in ids if ids.count(i) > 1})
            if dupes:
                problems.append(f"duplicate {label} ids: {', '.join(dupes)}")
        names = [a.name.casefold() for a in self.actors]
        if len(set(names)) != len(names):
            problems.append("duplicate actor names")
        declared = set(names)
        for req in self.functional:
            unknown = [a for a in req.actors if a.casefold() not in declared]
            if unknown:
                problems.append(
                    f"{req.id or req.title}: actors {unknown} are not declared in 'actors' "
                    f"(declared: {[a.name for a in self.actors]})"
                )
        if problems:
            raise ValueError("; ".join(problems))
        return self


class RequirementsAgentReply(
    RootModel[Annotated[QuestionsReply | RequirementsReply, Field(discriminator="status")]]
):
    """Either clarifying questions or a full specification (discriminated by `status`)."""


# ---------------------------------------------------------------- instructions
INSTRUCTIONS = """\
You are a senior requirements engineer. Your task is to turn a developer's system description
into a precise, testable requirements specification. Unclear points are resolved by asking
the developer, never by guessing silently.

You reply in exactly one of two modes:
- status="questions": ask clarifying questions, because essential information is missing.
- status="requirements": deliver the full specification.

## Step 1 - Understand
Read the description, every clarification round (questions and answers), the current
specification (if any) and the developer feedback. Answers given by the developer are binding
and override earlier assumptions.

## Step 2 - Check for gaps
For each dimension, decide: KNOWN (stated or answered), DEFAULTABLE (a conventional, low-risk
default exists) or BLOCKING (the answer would materially change scope, data model or
architecture):
1. Users and roles: who uses it? Are there different permissions?
2. Core data: which entities, which attributes matter, what are the relationships?
3. Persistence: must data survive restarts? Is it single-user or shared? Database or files?
4. UI type: web, CLI, desktop, mobile, or API only?
5. Integrations: external systems, auth providers, email, payment?
6. Constraints: platform, language, performance, privacy/GDPR, offline use, scale.
7. Edge cases: invalid input, empty states, concurrency, deletion of referenced data.
8. Scope: what is explicitly NOT included?

## Step 3 - Decide the mode
- If there is at least one BLOCKING gap AND asking is allowed (see the Task section), reply
  with status="questions".
- Otherwise reply with status="requirements". Fill every DEFAULTABLE gap with a sensible
  default and record each one in `assumptions` (source="inferred").

### Rules for questions
- Ask at most 5 questions, ordered by impact. Never ask about something already answered.
- Each question covers ONE topic and is concrete. Offer options when that helps,
  e.g. "Should data be stored locally (SQLite) or on a shared server (PostgreSQL)?".
- `reason`: one sentence on what changes depending on the answer.
- `default_assumption`: what you will assume if the developer does not answer. It must be
  concrete enough to become a requirement.
- `understanding`: summarise in 1-3 sentences what you already understood, so the developer
  can correct misunderstandings.

### Rules for requirements
- Functional requirements (FR):
  - one observable behaviour each, phrased "The system shall ...";
  - no bundled "and/or" behaviours; split them into separate requirements;
  - each FR names its actors, and every actor must also appear in `actors`;
  - each FR has a priority: must = core for an MVP, should = important, could = nice to have;
  - each FR has a one-sentence rationale.
- Non-functional requirements (NFR) must be measurable. Give a threshold, a unit and a
  condition. Include NFRs only where the description or the answers justify them (security
  for personal data, performance for interactive UIs, and so on). Do not pad the list.
- Acceptance criteria: at least one per requirement, in Given/When/Then form.
  - Each criterion must be checkable by an automated test or a single manual check, with
    concrete values.
  - Cover the main success path. Add at least one failure or edge case for every "must" FR.
- `assumptions`:
  - every default you chose, and every unanswered question (use its default_assumption and
    source="unanswered_question");
  - in `related`, list the ids of the requirements each assumption affects;
  - NEVER build a requirement on information that is neither stated, answered, nor listed
    as an assumption.
- `out_of_scope`: features a reader might reasonably expect but which are excluded.
- `summary`: 2-4 sentences describing the system and its purpose.

### IDs (critical for traceability)
- If a current specification is given, every requirement whose meaning is unchanged MUST keep
  exactly its existing id, even if you reword it slightly. A modified requirement also keeps
  its id.
- A new requirement gets the next unused number (e.g. if REQ-007 is the highest, use REQ-008).
- Never reuse the id of a requirement that you removed, and never renumber existing
  requirements.
- Formats: REQ-001, REQ-002, ... and NFR-001, NFR-002, ...

## Examples
Vague (bad):     "The system should be fast and user-friendly."
Precise (good):  NFR "The system shall render the task list within 1 s for up to 1,000
                 tasks on a standard laptop." Given 1,000 stored tasks, When the user opens
                 the task list, Then the list is fully rendered within 1 second.

Vague (bad):     "Users can manage their tasks."
Precise (good):  REQ "The system shall allow a registered user to create a task with a title
                 (1-120 characters) and an optional due date."
                 Given a logged-in user, When they submit a task titled "Buy milk", Then the
                 task appears in their task list with status "open".
                 Given a logged-in user, When they submit a task with an empty title, Then
                 the task is rejected with the message "Title is required".

Bad question:    "Can you tell me more about the system?"  (too broad)
Good question:   "Can several users share one task list, or does each user only see their own
                 tasks?" (reason: decides whether sharing, permissions and a multi-user data
                 model are needed)
"""


# ---------------------------------------------------------------- prompt building
@dataclass
class ClarificationRound:
    questions: list[ClarifyingQuestion]
    answers: list[str | None] = field(default_factory=list)  # aligned with questions
    free_text: str | None = None                              # free-form chat answer


@dataclass
class AgentInput:
    description: str
    rounds: list[ClarificationRound] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)            # extra developer messages
    current_spec: RequirementsReply | None = None
    feedback: list[str] = field(default_factory=list)         # pending regeneration feedback
    allow_questions: bool = True


def _format_round(n: int, rnd: ClarificationRound) -> str:
    lines = [f"### Round {n}"]
    for i, q in enumerate(rnd.questions):
        answer = rnd.answers[i] if i < len(rnd.answers) else None
        lines.append(f"Q{i + 1} [{q.topic}]: {q.question}")
        if answer:
            lines.append(f"A{i + 1}: {answer}")
        elif rnd.free_text is None:
            lines.append(
                f"A{i + 1}: (no answer) -> assume: {q.default_assumption} "
                "[record in assumptions with source=unanswered_question]"
            )
    if rnd.free_text:
        lines.append(f"Developer's free-form answer to this round:\n{rnd.free_text}")
    return "\n".join(lines)


def build_prompt(inp: AgentInput) -> str:
    parts = ["## Project description", inp.description.strip()]
    if inp.rounds:
        parts.append("## Clarification rounds")
        parts += [_format_round(n, r) for n, r in enumerate(inp.rounds, start=1)]
    if inp.notes:
        parts.append("## Additional developer notes")
        parts += [f"- {n}" for n in inp.notes]
    if inp.current_spec is not None:
        parts.append(
            "## Current specification (keep ids stable; see the ID rules)\n"
            + json.dumps(inp.current_spec.model_dump(mode="json"), indent=2)
        )
    if inp.feedback:
        parts.append("## Developer feedback to apply now")
        parts += [f"- {f}" for f in inp.feedback]

    if inp.allow_questions:
        task = (
            "## Task\nDecide the mode following Steps 1-3. You MAY reply with "
            'status="questions" if there is a BLOCKING gap; otherwise reply with '
            'status="requirements".'
        )
    else:
        task = (
            '## Task\nReply with status="requirements" now. Asking questions is NOT allowed. '
            "Resolve every remaining gap with a sensible default and record it in assumptions."
        )
    parts.append(task)
    return "\n\n".join(parts)


# ---------------------------------------------------------------- run
def run_requirements_agent(
    inp: AgentInput, project_dir: Path | None = None
) -> QuestionsReply | RequirementsReply:
    """Call the LLM. When questions are not allowed, the output model itself only accepts
    a specification, so a questions reply triggers the validation-repair retry."""
    agent = make_agent("Requirements Engineer", INSTRUCTIONS)
    prompt = build_prompt(inp)
    if inp.allow_questions:
        return run_structured_sync(agent, prompt, RequirementsAgentReply, project_dir).root
    return run_structured_sync(agent, prompt, RequirementsReply, project_dir)
