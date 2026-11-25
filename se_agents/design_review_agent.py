"""P3 Design review agent: critiques the current design and proposes concrete improvements.

The deterministic findings of tools.design_lint are passed in, so the model does not repeat
them and can focus on architecture: coupling, cohesion, missing elements, naming, coverage
of requirements and needless complexity. Accepted suggestions are later applied by the
design agent (se_agents.design_agent) in one revision call.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from core.llm import make_agent, run_structured_sync
from se_agents.design_agent import DesignReply, spec_for_prompt
from se_agents.requirements_agent import RequirementsReply
from tools.design_lint import Finding

MAX_SUGGESTIONS = 8

Text = Annotated[str, Field(min_length=1)]
Severity = Literal["high", "medium", "low"]
Category = Literal[
    "consistency", "coupling", "cohesion", "missing_element", "naming",
    "requirements_coverage", "simplification", "other",
]
DiagramKind = Literal["use_case", "class", "sequence", "deployment"]


class _Model(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="ignore")


class ReviewSuggestion(_Model):
    category: Category
    severity: Severity
    title: Text = Field(description="Short imperative, e.g. 'Split EventService'.")
    rationale: Text = Field(description="Why this improves the design; cite classes/use cases.")
    proposed_change: Text = Field(description="Concrete change the architect can apply directly.")
    affects: list[DiagramKind] = Field(min_length=1)
    req_ids: list[str] = Field(default_factory=list, description="Related REQ-/NFR- ids.")


class ReviewReply(_Model):
    assessment: Text = Field(description="2-3 sentences: overall quality and main risks.")
    suggestions: list[ReviewSuggestion] = Field(default_factory=list, max_length=MAX_SUGGESTIONS)


INSTRUCTIONS = """\
You are a critical senior software architect reviewing a UML design (Mermaid diagrams plus
trace metadata) before it is turned into Python code. Your goal is a design that is
consistent, implementable and no bigger than the requirements need.

Review these aspects:
1. Consistency between diagrams: every message in the sequence diagram is a method of the
   receiving class with matching parameters; deployment components match the class layers;
   use cases match the requirements.
2. Requirements coverage: every "must" requirement is realised by classes and methods (not
   just a use case node); NFRs (performance, local-only, persistence) are reflected.
3. Coupling and cohesion: layers only call downwards; no class does unrelated jobs; the
   persistence class is the only one touching storage.
4. Missing elements: missing methods, attributes, error handling paths or relations that the
   code generator would need.
5. Simplification: classes or methods that no requirement needs.
6. Naming: PascalCase classes, snake_case members, names that say what they do.

Rules for suggestions:
- At most 8, ordered by severity (high = would produce wrong or non-working code,
  medium = noticeably worse design, low = polish). Fewer is fine; do not pad.
- Each suggestion is self-contained and concrete: `proposed_change` names the exact
  classes, methods, messages or nodes to add, change or remove.
- Do NOT repeat the automatic findings listed in the prompt; they are already reported.
- Do not propose features outside the requirements, and do not propose a different
  technology stack unless a requirement forces it.
- If the design is good, return an empty list and say so in `assessment`.
"""


@dataclass
class ReviewInput:
    spec: RequirementsReply
    design: DesignReply
    findings: list[Finding] = field(default_factory=list)


def build_prompt(inp: ReviewInput) -> str:
    parts = [
        "## Requirements", json.dumps(spec_for_prompt(inp.spec), indent=2),
        "## Design to review", json.dumps(inp.design.model_dump(mode="json"), indent=2),
    ]
    if inp.findings:
        parts.append("## Automatic findings (already reported, do not repeat)")
        parts += [f"- [{f.severity}] {f.title}" for f in inp.findings]
    parts.append("## Task\nReview the design and return your assessment and suggestions.")
    return "\n\n".join(parts)


def run_review_agent(inp: ReviewInput, project_dir: Path | None = None) -> ReviewReply:
    agent = make_agent("Design Reviewer", INSTRUCTIONS)
    return run_structured_sync(agent, build_prompt(inp), ReviewReply, project_dir)
