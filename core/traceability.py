"""Traceability matrix: links REQ-IDs to use cases, classes, code and tests.

Built from requirements.json, design/design.json (use cases and classes with REQ ids),
codegen.json (planned files with REQ ids, plus REQ/NFR references found in the code) and
testing.json (planned test files with REQ ids, plus references in the tests). Persisted as
workspace/<project>/traceability.json by `save_matrix`; P7 uses it for impact analysis.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path

from core.design_store import DesignDocument
from se_agents.requirements_agent import RequirementsReply
from tools import file_io
from tools.ast_parser import REQ_REF

TRACE_FILE = "traceability.json"


@dataclass
class TraceRow:
    req_id: str
    title: str
    kind: str                                   # "functional" | "non_functional"
    use_cases: list[str] = field(default_factory=list)
    classes: list[str] = field(default_factory=list)
    code_files: list[str] = field(default_factory=list)
    test_files: list[str] = field(default_factory=list)

    @property
    def covered(self) -> bool:
        return bool(self.use_cases or self.classes)

    @property
    def tested(self) -> bool:
        return bool(self.test_files)


def _add(target: list[str], value: str) -> None:
    if value not in target:
        target.append(value)


def requirement_matrix(spec: RequirementsReply, design: DesignDocument | None,
                       codegen=None, testing=None, sources: dict[str, str] | None = None,
                       tests: dict[str, str] | None = None) -> list[TraceRow]:
    """One row per requirement with the use cases, classes, code files and test files that
    reference it. `sources`/`tests` (path -> content) add references found in the files."""
    rows = [TraceRow(r.id, r.title, "functional") for r in spec.functional]
    rows += [TraceRow(r.id, r.title, "non_functional") for r in spec.non_functional]
    by_id = {row.req_id: row for row in rows}
    if design is not None:
        for uc in design.use_cases:
            for rid in uc.req_ids:
                if rid in by_id:
                    _add(by_id[rid].use_cases, f"{uc.id} {uc.name}")
        for cls in design.classes:
            for rid in cls.req_ids:
                if rid in by_id:
                    _add(by_id[rid].classes, cls.name)
    if codegen is not None:
        for f in codegen.plan.files:
            for rid in f.req_ids:
                if rid in by_id:
                    _add(by_id[rid].code_files, f.path)
    for path, content in (sources or {}).items():
        for rid in set(REQ_REF.findall(content)):
            if rid in by_id:
                _add(by_id[rid].code_files, path)
    if testing is not None:
        for f in testing.plan.files:
            for rid in f.req_ids:
                if rid in by_id:
                    _add(by_id[rid].test_files, f.path)
    for path, content in (tests or {}).items():
        for rid in set(REQ_REF.findall(content)):
            if rid in by_id:
                _add(by_id[rid].test_files, path)
    for row in rows:
        row.code_files.sort()
        row.test_files.sort()
    return rows


def build_for_project(project_dir: Path) -> list[TraceRow]:
    """The matrix from everything that exists in the project so far."""
    from core import code_store, design_store, requirements_store, test_store
    reqs = requirements_store.load_document(project_dir)
    if reqs is None:
        return []
    codegen = code_store.load_document(project_dir)
    testing = test_store.load_document(project_dir)
    sources = {p: c for p, c in code_store.sources(project_dir).items() if p.endswith((".py", ".js"))}
    tests = {p: file_io.read_text(project_dir, p) or ""
             for p in file_io.list_files(project_dir, "tests", "*.py")}
    return requirement_matrix(reqs.spec, design_store.load_document(project_dir), codegen, testing,
                              sources, tests)


def save_matrix(project_dir: Path) -> list[TraceRow]:
    rows = build_for_project(project_dir)
    file_io.write_text(project_dir, TRACE_FILE,
                       json.dumps({"requirements": [asdict(r) for r in rows]}, indent=2) + "\n")
    return rows


def impact_of(rows: list[TraceRow], req_ids: list[str]) -> dict[str, list[str]]:
    """Everything linked to the given requirements (for change impact analysis)."""
    out: dict[str, list[str]] = {"use_cases": [], "classes": [], "code_files": [], "test_files": []}
    for row in rows:
        if row.req_id in req_ids:
            for key in out:
                for value in getattr(row, key):
                    _add(out[key], value)
    return out
