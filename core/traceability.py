"""Traceability matrix: links REQ-IDs to use cases, classes, code and tests.

Persisted as workspace/<project>/traceability.json. Used by P5 (tests derived
from requirements) and P7 (change propagation and drift detection).

So far the matrix is computed from requirements.json and design/design.json (P2).
"""

from __future__ import annotations

from dataclasses import dataclass, field

from core.design_store import DesignDocument
from se_agents.requirements_agent import RequirementsReply


@dataclass
class TraceRow:
    req_id: str
    title: str
    kind: str                                   # "functional" | "non_functional"
    use_cases: list[str] = field(default_factory=list)
    classes: list[str] = field(default_factory=list)

    @property
    def covered(self) -> bool:
        return bool(self.use_cases or self.classes)


def requirement_matrix(spec: RequirementsReply, design: DesignDocument | None) -> list[TraceRow]:
    """One row per requirement with the use cases and classes that reference it."""
    rows = [TraceRow(r.id, r.title, "functional") for r in spec.functional]
    rows += [TraceRow(r.id, r.title, "non_functional") for r in spec.non_functional]
    if design is not None:
        by_id = {row.req_id: row for row in rows}
        for uc in design.use_cases:
            for rid in uc.req_ids:
                if rid in by_id:
                    by_id[rid].use_cases.append(f"{uc.id} {uc.name}")
        for cls in design.classes:
            for rid in cls.req_ids:
                if rid in by_id:
                    by_id[rid].classes.append(cls.name)
    return rows


# TODO: persist traceability.json; add code files (P4) and tests (P5)
# TODO: impact analysis: given a changed artefact, list affected artefacts (P7)
