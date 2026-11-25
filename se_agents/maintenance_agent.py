"""P7 Maintenance agent: impact analysis of a change request.

One structured call turns a change request (e.g. "events get a colour") into an
`ImpactAnalysis`: which requirements change (add/modify/remove), what changes in the
design, which existing code and test files must be updated and why. The analysis is
checked against the project (ids and paths must exist; new requirements need a test file
that will cover them). Applying it reuses the phase agents (requirements, design, code,
tests) through core.maintenance_flow.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from core.llm import make_agent, run_structured_sync
from se_agents.requirements_agent import RequirementsReply

Text = Annotated[str, Field(min_length=1)]


class _Model(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="ignore")


class RequirementChange(_Model):
    action: Literal["add", "modify", "remove"]
    id: str | None = Field(None, description="Existing REQ-/NFR- id for modify/remove; null for add.")
    description: Text = Field(description="The new/changed requirement, or why it is removed.")


class FileChange(_Model):
    path: str = Field(description="Code path relative to src/, or tests/... for a test file.")
    reason: Text
    instructions: Text = Field(description="What exactly to change in this file.")


class ImpactAnalysis(_Model):
    summary: Text = Field(description="2-3 sentences: what changes and why.")
    requirement_changes: list[RequirementChange] = Field(min_length=1)
    design_changes: Text = Field(description="Changes to use cases, classes, methods, diagrams.")
    affected_classes: list[str] = Field(default_factory=list)
    code_files: list[FileChange] = Field(default_factory=list)
    test_files: list[FileChange] = Field(default_factory=list)
    risks: list[str] = Field(default_factory=list)

    def _extra_problems(self) -> list[str]:
        return []

    @model_validator(mode="after")
    def _check(self) -> ImpactAnalysis:
        problems = []
        for c in self.requirement_changes:
            if c.action == "add" and c.id:
                problems.append(f"'add' changes must not carry an id ({c.id})")
            if c.action != "add" and not c.id:
                problems.append(f"'{c.action}' changes need the id of the existing requirement")
        for group in (self.code_files, self.test_files):
            paths = [f.path for f in group]
            if dupes := sorted({p for p in paths if paths.count(p) > 1}):
                problems.append(f"each file once: {', '.join(dupes)}")
        if problems := problems + self._extra_problems():
            raise ValueError("; ".join(problems))
        return self


def analysis_model_for(req_ids: set[str], classes: set[str], code_paths: set[str],
                       test_paths: set[str]) -> type[ImpactAnalysis]:
    class ImpactAnalysisForProject(ImpactAnalysis):
        model_config = ConfigDict(title="ImpactAnalysis")

        def _extra_problems(self) -> list[str]:
            problems = []
            if bad := [c.id for c in self.requirement_changes if c.id and c.id not in req_ids]:
                problems.append(f"unknown requirement ids: {', '.join(bad)}")
            if bad := [c for c in self.affected_classes if c not in classes]:
                problems.append(f"unknown classes (new classes go into design_changes): {', '.join(bad)}")
            if bad := [f.path for f in self.code_files if f.path not in code_paths]:
                problems.append(f"unknown code files {bad}; only existing files can be changed: "
                                f"{', '.join(sorted(code_paths))}")
            if bad := [f.path for f in self.test_files if f.path not in test_paths]:
                problems.append(f"unknown test files {bad}; use: {', '.join(sorted(test_paths))}")
            changes_behaviour = any(c.action != "remove" for c in self.requirement_changes)
            if changes_behaviour and not self.test_files:
                problems.append("name at least one test file that will test the changed behaviour")
            if changes_behaviour and not self.code_files:
                problems.append("name the code files that implement the change")
            return problems

    return ImpactAnalysisForProject


INSTRUCTIONS = """\
You are a senior software engineer doing the impact analysis of a change request for an
existing, tested project. Every artefact is traceable: requirements (REQ/NFR ids) ->
use cases -> classes -> code files -> test files (see the traceability matrix).

Produce a minimal, complete change plan:
- requirement_changes: add new requirements (no id), modify existing ones (their id) or
  remove them (their id). Keep everything else unchanged.
- design_changes: what changes in use cases, classes, methods/attributes and diagrams.
- affected_classes: existing classes that change.
- code_files: EXISTING code files (paths as listed) that must change, each with concrete
  instructions (fields, methods, validation, API payloads, UI). New behaviour goes into the
  existing files; do not invent new files.
- test_files: EXISTING test files that must change or get new tests for the new/changed
  requirements, with instructions.
- risks: what could break (data migration of existing records, API compatibility, ...).
Do not plan anything the change request does not need.
"""


@dataclass
class ImpactInput:
    request: str
    spec: RequirementsReply
    design: dict                                   # summary, use cases, classes
    code_files: list[dict]                         # path, purpose, classes
    test_files: list[dict]                         # path, kind, req_ids
    matrix: list[dict] = field(default_factory=list)


def build_prompt(inp: ImpactInput) -> str:
    spec = {
        "functional": [{"id": r.id, "title": r.title, "statement": r.statement}
                       for r in inp.spec.functional],
        "non_functional": [{"id": r.id, "statement": r.statement} for r in inp.spec.non_functional],
    }
    return "\n\n".join([
        f"## Change request\n{inp.request}",
        "## Requirements\n" + json.dumps(spec, indent=1),
        "## Design\n" + json.dumps(inp.design, indent=1),
        "## Code files\n" + json.dumps(inp.code_files, indent=1),
        "## Test files\n" + json.dumps(inp.test_files, indent=1),
        "## Traceability matrix\n" + json.dumps(inp.matrix, indent=1),
        "## Task\nReturn the impact analysis.",
    ])


def run_impact_agent(inp: ImpactInput, model: type[ImpactAnalysis],
                     project_dir: Path | None = None) -> ImpactAnalysis:
    agent = make_agent("Maintenance Engineer", INSTRUCTIONS)
    return run_structured_sync(agent, build_prompt(inp), model, project_dir)
