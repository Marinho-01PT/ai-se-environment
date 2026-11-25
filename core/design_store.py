"""P2 design artefacts: design/*.mmd (the diagrams) and design/design.json (trace metadata).

The .mmd files are the source of truth for the diagrams, so the developer can edit them
directly. design.json holds the revision, the requirements revision the design was made
from, the summary and the trace metadata (use case -> REQ ids, class -> REQ ids).
All writes go through tools.file_io (sandboxed to the project workspace).
"""

from __future__ import annotations

import difflib
import re
from datetime import datetime, timezone
from pathlib import Path

from pydantic import BaseModel, Field

from se_agents.design_agent import (
    DIAGRAM_FIELDS,
    ClassTrace,
    DesignReply,
    UseCase,
    design_problems,
    requirement_problems,
)
from se_agents.requirements_agent import RequirementsReply
from tools import file_io
from tools.diagram_render import DIAGRAM_KINDS, validate_mermaid

SCHEMA_VERSION = 1
DESIGN_DIR = "design"
META_FILE = f"{DESIGN_DIR}/design.json"
HISTORY_DIR = f"{DESIGN_DIR}/history"
DIAGRAM_FILES: dict[str, str] = {kind: f"{DESIGN_DIR}/{kind}.mmd" for kind in DIAGRAM_KINDS}


class DesignDocument(BaseModel):
    schema_version: int = SCHEMA_VERSION
    project: str
    revision: int
    updated_at: str
    source: str                          # "agent" | "edit"
    requirements_revision: int           # requirements.json revision the design is based on
    summary: str
    use_cases: list[UseCase]
    classes: list[ClassTrace]
    edited: list[str] = Field(default_factory=list)   # diagram kinds changed in this revision


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _normalise(text: str) -> str:
    return text.replace("\r\n", "\n").strip() + "\n"


# ---------------------------------------------------------------- read
def load_document(project_dir: Path) -> DesignDocument | None:
    raw = file_io.read_text(project_dir, META_FILE)
    return DesignDocument.model_validate_json(raw) if raw is not None else None


def read_diagrams(project_dir: Path) -> dict[str, str | None]:
    return {kind: file_io.read_text(project_dir, path) for kind, path in DIAGRAM_FILES.items()}


def current_reply(project_dir: Path) -> DesignReply | None:
    """The current design as a DesignReply (unvalidated: manual edits may have broken
    consistency, which `consistency_warnings` reports), or None if there is no design."""
    doc = load_document(project_dir)
    if doc is None:
        return None
    diagrams = read_diagrams(project_dir)
    return DesignReply.model_construct(
        summary=doc.summary, use_cases=doc.use_cases, classes=doc.classes,
        **{attr: diagrams.get(kind) or "" for kind, attr in DIAGRAM_FIELDS.items()},
    )


def consistency_warnings(project_dir: Path, spec: RequirementsReply | None) -> list[str]:
    """Problems in the stored design (e.g. after a manual edit or changed requirements)."""
    doc = load_document(project_dir)
    if doc is None:
        return []
    problems = design_problems(doc.use_cases, doc.classes, read_diagrams(project_dir))
    if spec is not None:
        problems += requirement_problems(doc.use_cases, doc.classes, spec)
    return problems


# ---------------------------------------------------------------- write
def commit_design(
    project_dir: Path, reply: DesignReply, requirements_revision: int, source: str = "agent"
) -> DesignDocument:
    """Write the four diagrams and design.json with the next revision number."""
    project_dir = Path(project_dir)
    previous = load_document(project_dir)
    _ensure_snapshot(project_dir, previous)
    old = read_diagrams(project_dir)
    new = {kind: _normalise(text) for kind, text in reply.diagrams().items()}
    for kind, text in new.items():
        file_io.write_text(project_dir, DIAGRAM_FILES[kind], text)
    doc = DesignDocument(
        project=project_dir.name,
        revision=(previous.revision + 1) if previous else 1,
        updated_at=_now(),
        source=source,
        requirements_revision=requirements_revision,
        summary=reply.summary,
        use_cases=reply.use_cases,
        classes=reply.classes,
        edited=[k for k in DIAGRAM_KINDS if old.get(k) != new[k]],
    )
    file_io.write_text(project_dir, META_FILE, doc.model_dump_json(indent=2) + "\n")
    _snapshot(project_dir, doc)
    return doc


def save_diagram(project_dir: Path, kind: str, text: str) -> DesignDocument:
    """Save a manually edited diagram. Raises DiagramError (nothing is written) if the
    Mermaid syntax check fails, ValueError if there is no design yet."""
    if kind not in DIAGRAM_FILES:
        raise ValueError(f"Unknown diagram kind: {kind}")
    doc = load_document(project_dir)
    if doc is None:
        raise ValueError("There is no design to edit yet.")
    text = _normalise(text)
    validate_mermaid(kind, text)
    _ensure_snapshot(project_dir, doc)
    file_io.write_text(project_dir, DIAGRAM_FILES[kind], text)
    doc = doc.model_copy(update={
        "revision": doc.revision + 1, "updated_at": _now(), "source": "edit", "edited": [kind],
    })
    file_io.write_text(project_dir, META_FILE, doc.model_dump_json(indent=2) + "\n")
    _snapshot(project_dir, doc)
    return doc


def update_classes(project_dir: Path, add: list[ClassTrace], remove: list[str]) -> DesignDocument:
    """Add/remove class trace entries (used when P7 aligns the diagram with the code)."""
    doc = load_document(project_dir)
    classes = [c for c in doc.classes if c.name not in remove]
    classes += [c for c in add if c.name not in {x.name for x in classes}]
    doc = doc.model_copy(update={"classes": classes, "updated_at": _now()})
    file_io.write_text(project_dir, META_FILE, doc.model_dump_json(indent=2) + "\n")
    _snapshot(project_dir, doc)
    return doc


# ---------------------------------------------------------------- revision history
def _revision_dir(revision: int) -> str:
    return f"{HISTORY_DIR}/rev-{revision:03d}"


def _snapshot(project_dir: Path, doc: DesignDocument) -> None:
    """Copy the current diagrams and metadata to design/history/rev-NNN/ (for the diff view)."""
    base = _revision_dir(doc.revision)
    for kind, text in read_diagrams(project_dir).items():
        if text is not None:
            file_io.write_text(project_dir, f"{base}/{kind}.mmd", text)
    file_io.write_text(project_dir, f"{base}/design.json", doc.model_dump_json(indent=2) + "\n")


def _ensure_snapshot(project_dir: Path, doc: DesignDocument | None) -> None:
    """Designs created before the history existed get their current revision saved first."""
    if doc is not None and doc.revision not in list_revisions(project_dir):
        _snapshot(project_dir, doc)


def list_revisions(project_dir: Path) -> list[int]:
    revs = {int(m.group(1)) for path in file_io.list_files(project_dir, HISTORY_DIR, "design.json")
            if (m := re.search(r"rev-(\d+)/design\.json$", path))}
    return sorted(revs)


def read_revision(project_dir: Path, revision: int) -> dict[str, str | None]:
    base = _revision_dir(revision)
    return {kind: file_io.read_text(project_dir, f"{base}/{kind}.mmd") for kind in DIAGRAM_KINDS}


def diff_revisions(project_dir: Path, old: int, new: int, kind: str) -> str:
    """Unified diff of one diagram between two revisions ('' = unchanged)."""
    a = read_revision(project_dir, old).get(kind) or ""
    b = read_revision(project_dir, new).get(kind) or ""
    return "".join(difflib.unified_diff(
        a.splitlines(keepends=True), b.splitlines(keepends=True),
        fromfile=f"rev {old}/{kind}.mmd", tofile=f"rev {new}/{kind}.mmd"))
