"""P2/P3 Design agent: produces and refines UML diagrams (use case, class, sequence, deployment) in Mermaid.

Input: the approved requirements (requirements.json), optionally the current design, the
developer's guidance and feedback. Output: a `DesignReply` with the four Mermaid diagrams
plus trace metadata (use case -> REQ ids, class -> REQ ids) that the code checks:
- every diagram passes the Mermaid syntax check (tools.diagram_render);
- every use case id appears in the use case diagram, every traced class exists in the
  class diagram and every class in the diagram is traced;
- every referenced REQ/NFR id exists and every functional requirement is covered by at
  least one use case.
A failed check is a validation error, so `run_structured` sends it back to the model once.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, model_validator

from core.llm import make_agent, run_structured_sync
from se_agents.requirements_agent import RequirementsReply
from tools.diagram_render import DiagramError, check_mermaid, parse_class_diagram

UC_ID_PATTERN = r"^UC-\d{2}$"

Text = Annotated[str, Field(min_length=1)]

DIAGRAM_FIELDS: dict[str, str] = {   # diagram kind -> DesignReply field
    "use_case": "use_case_diagram",
    "class": "class_diagram",
    "sequence": "sequence_diagram",
    "deployment": "deployment_diagram",
}


class _Model(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="ignore")


# ---------------------------------------------------------------- output models
class UseCase(_Model):
    id: str = Field(pattern=UC_ID_PATTERN, description="UC-01, UC-02, ... (stable across revisions)")
    name: Text = Field(description="Verb phrase, e.g. 'Create event'.")
    actors: list[Text] = Field(min_length=1)
    req_ids: list[str] = Field(min_length=1, description="REQ-/NFR- ids this use case realises.")


class ClassTrace(_Model):
    name: str = Field(pattern=r"^[A-Za-z_]\w*$", description="Exactly as in the class diagram.")
    responsibility: Text = Field(description="One sentence: what this class is responsible for.")
    req_ids: list[str] = Field(default_factory=list, description="REQ-/NFR- ids it helps realise.")


class DesignReply(_Model):
    summary: Text = Field(description="2-4 sentences: architecture style, main components, key decisions.")
    use_cases: list[UseCase] = Field(min_length=1)
    classes: list[ClassTrace] = Field(min_length=1)
    use_case_diagram: Text
    class_diagram: Text
    sequence_diagram: Text
    deployment_diagram: Text

    def diagrams(self) -> dict[str, str]:
        return {kind: getattr(self, attr) for kind, attr in DIAGRAM_FIELDS.items()}

    def _extra_problems(self) -> list[str]:
        """Hook for checks that need context (see reply_model_for)."""
        return []

    @model_validator(mode="after")
    def _check_consistency(self) -> DesignReply:
        # one validator, so the model gets every problem in a single repair round
        problems = design_problems(self.use_cases, self.classes, self.diagrams())
        if problems := problems + self._extra_problems():
            raise ValueError("; ".join(problems))
        return self


# ---------------------------------------------------------------- consistency checks
def diagram_problems(diagrams: dict[str, str | None]) -> list[str]:
    problems: list[str] = []
    for kind, text in diagrams.items():
        if text is None:
            problems.append(f"{kind} diagram is missing")
        else:
            problems += [f"{kind} diagram: {p}" for p in check_mermaid(kind, text)]
    return problems


def design_problems(
    use_cases: list[UseCase], classes: list[ClassTrace], diagrams: dict[str, str | None]
) -> list[str]:
    """Syntax and internal-consistency problems of a design (no requirements needed)."""
    problems = diagram_problems(diagrams)

    uc_ids = [uc.id for uc in use_cases]
    if dupes := sorted({i for i in uc_ids if uc_ids.count(i) > 1}):
        problems.append(f"duplicate use case ids: {', '.join(dupes)}")
    if uc_text := diagrams.get("use_case"):
        missing = [i for i in uc_ids if i not in uc_text]
        if missing:
            problems.append(f"use cases {missing} do not appear in the use case diagram "
                            "(put the id in the node label, e.g. UC01([\"UC-01 Create event\"]))")

    names = [c.name for c in classes]
    if dupes := sorted({n for n in names if names.count(n) > 1}):
        problems.append(f"duplicate classes: {', '.join(dupes)}")
    if class_text := diagrams.get("class"):
        try:
            declared = set(parse_class_diagram(class_text).classes)
        except DiagramError:
            declared = None   # already reported by the syntax check
        if declared is not None:
            if missing := sorted(set(names) - declared):
                problems.append(f"classes {missing} are listed in 'classes' but not in the class diagram")
            if untraced := sorted(declared - set(names)):
                problems.append(f"classes {untraced} are in the class diagram but not listed in 'classes'")
    return problems


def requirement_problems(
    use_cases: list[UseCase], classes: list[ClassTrace], spec: RequirementsReply
) -> list[str]:
    """Problems of the design relative to the requirements it must realise."""
    known = {r.id for r in spec.functional} | {r.id for r in spec.non_functional}
    problems: list[str] = []
    referenced = [(uc.id, r) for uc in use_cases for r in uc.req_ids]
    referenced += [(c.name, r) for c in classes for r in c.req_ids]
    unknown = sorted({f"{owner}->{r}" for owner, r in referenced if r not in known})
    if unknown:
        problems.append(f"unknown requirement ids referenced: {', '.join(unknown)}")
    covered = {r for uc in use_cases for r in uc.req_ids}
    uncovered = [r.id for r in spec.functional if r.id not in covered]
    if uncovered:
        problems.append(f"functional requirements not covered by any use case: {', '.join(uncovered)}")
    return problems


def reply_model_for(spec: RequirementsReply) -> type[DesignReply]:
    """A DesignReply subclass that also checks the reply against these requirements,
    so a wrong or missing REQ id triggers the validation-repair retry."""

    class DesignReplyForRequirements(DesignReply):
        model_config = ConfigDict(title="DesignReply")

        def _extra_problems(self) -> list[str]:
            return requirement_problems(self.use_cases, self.classes, spec)

    return DesignReplyForRequirements


# ---------------------------------------------------------------- instructions
INSTRUCTIONS = """\
You are a senior software architect. You turn an approved requirements specification into a
UML design expressed as four Mermaid diagrams, plus trace metadata that links every use case
and class back to requirement ids. The design must be small enough to implement directly and
must realise every functional requirement.

## Design rules
- Derive everything from the requirements, the assumptions and the developer's guidance.
  Respect constraints from NFRs and assumptions (platform, storage, local-only, etc.).
  Do not add features that are out of scope.
- Prefer a simple layered architecture (UI/API -> services -> domain model -> persistence)
  unless the requirements call for something else. Typically 5-15 classes.
- Names: classes in PascalCase, attributes and methods in snake_case, types in Python style
  (str, int, bool, datetime, list~Event~).
- The diagrams must be mutually consistent: participants in the sequence diagram are the
  actor plus classes from the class diagram, and every message between classes is a method
  that exists on the receiving class. Deployment components correspond to the layers of the
  class diagram.

## The four diagrams (plain Mermaid source, no ``` fences, newlines as \\n in JSON)
1. use_case_diagram: Mermaid has no native use case diagram, so use a flowchart:
       flowchart LR
         Owner["Actor: Calendar Owner"]
         subgraph System["Calendar App"]
           UC01(["UC-01 Create event"])
           UC02(["UC-02 Edit event"])
         end
         Owner --> UC01
         Owner --> UC02
         UC02 -.->|include| UC05
   - one node per actor, one stadium node per use case; the label starts with the use case id;
   - node ids are letters/digits only (UC01, not UC-01).
2. class_diagram:
       classDiagram
         class Event {
           +int id
           +str title
           +datetime start
           +validate() None
         }
         class EventService {
           +create_event(data: EventInput) Event
         }
         EventService --> EventRepository : uses
         Event "1" *-- "0..*" Occurrence : has
   - every class used anywhere is declared with a body; relations use Mermaid arrows
     (<|--, *--, o--, -->, ..>, ..|>); no generics with < > (use ~ instead);
   - no blank class bodies "{}" with braces on the same line as members.
3. sequence_diagram: the main success scenario of the most important "must" use case(s):
       sequenceDiagram
         actor Owner as Calendar Owner
         participant UI as CalendarPage
         participant S as EventService
         Note over Owner,S: UC-01 Create event (REQ-001)
         Owner->>UI: submit form
         UI->>S: create_event(data)
         alt invalid title
           S-->>UI: ValidationError
         else valid
           S-->>UI: Event
         end
   - every loop/alt/opt block is closed with "end"; never use ';' in message text.
4. deployment_diagram: nodes (device, server, container, database) as subgraphs:
       flowchart TB
         subgraph Laptop["User's laptop"]
           Browser["Web browser"]
           subgraph Server["Python process (127.0.0.1:8000)"]
             API["REST API"]
           end
           DB[("SQLite file events.db")]
         end
         Browser -->|"HTTP/JSON"| API
         API -->|"SQL"| DB

## Mermaid syntax rules (a syntax checker rejects violations)
- Labels containing spaces, punctuation or brackets go in double quotes: A["Save (draft)"].
- Never put an unquoted bracket inside a label. Never use the word "end" as a node id.
- Every subgraph is closed with "end". Edge labels look like -->|"text"|.

## Trace metadata
- use_cases: one entry per use case node, same id and name as in the diagram, with the
  actors and the REQ-/NFR- ids it realises. Every functional requirement (REQ-xxx) must be
  covered by at least one use case. Use only ids that exist in the specification.
- classes: one entry per class in the class diagram (exactly the same names, no extras),
  with a one-sentence responsibility and the requirement ids it helps realise.
- If a current design is given, keep the ids of unchanged use cases stable and only change
  what the feedback or the changed requirements require.
"""


# ---------------------------------------------------------------- prompt building
@dataclass
class DesignInput:
    spec: RequirementsReply
    requirements_revision: int
    guidance: list[str] = field(default_factory=list)        # developer notes for the design
    current: DesignReply | None = None                        # current design (for regeneration)
    feedback: list[str] = field(default_factory=list)         # pending feedback to apply now


def _spec_for_prompt(spec: RequirementsReply) -> dict:
    """The parts of the specification the architect needs (rationales omitted)."""
    return {
        "summary": spec.summary,
        "actors": [a.model_dump() for a in spec.actors],
        "functional": [
            {"id": r.id, "title": r.title, "statement": r.statement, "actors": r.actors,
             "priority": r.priority}
            for r in spec.functional
        ],
        "non_functional": [
            {"id": r.id, "title": r.title, "category": r.category, "statement": r.statement}
            for r in spec.non_functional
        ],
        "assumptions": [a.text for a in spec.assumptions],
        "out_of_scope": spec.out_of_scope,
    }


def build_prompt(inp: DesignInput) -> str:
    parts = [
        f"## Approved requirements (revision {inp.requirements_revision})",
        json.dumps(_spec_for_prompt(inp.spec), indent=2),
    ]
    if inp.guidance:
        parts.append("## Developer guidance for the design")
        parts += [f"- {g}" for g in inp.guidance]
    if inp.current is not None:
        parts.append("## Current design (keep what is not affected; keep use case ids stable)\n"
                     + json.dumps(inp.current.model_dump(mode="json"), indent=2))
    if inp.feedback:
        parts.append("## Developer feedback to apply now")
        parts += [f"- {f}" for f in inp.feedback]
    task = ("## Task\nRevise the current design: apply the feedback and any requirement changes, "
            "and return the complete design." if inp.current is not None
            else "## Task\nCreate the complete design for these requirements.")
    parts.append(task)
    return "\n\n".join(parts)


# ---------------------------------------------------------------- run
def run_design_agent(inp: DesignInput, project_dir: Path | None = None) -> DesignReply:
    agent = make_agent("Software Architect", INSTRUCTIONS)
    return run_structured_sync(agent, build_prompt(inp), reply_model_for(inp.spec), project_dir)
