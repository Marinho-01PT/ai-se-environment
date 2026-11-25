"""P4 code artefacts: generated files under src/ and codegen.json (plan + per-file status).

codegen.json (project root, so it never ends up in the generated project or its image):
the CodePlan, the design/requirements revisions it was made from, the status of every
planned file and the problems found by the last static check.
All writes go through tools.file_io (sandboxed to the project workspace).
"""

from __future__ import annotations

import hashlib
import io
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from se_agents.code_agent import CodePlan, file_problems
from tools import file_io
from tools.ast_parser import internal_import_problems
from tools.frontend_check import frontend_problems

SCHEMA_VERSION = 1
META_FILE = "codegen.json"
SRC_DIR = "src"

FileStatus = Literal["pending", "generated", "edited"]


class FileState(BaseModel):
    path: str
    status: FileStatus = "pending"
    sha256: str | None = None
    updated_at: str | None = None


class CodegenDocument(BaseModel):
    schema_version: int = SCHEMA_VERSION
    project: str
    plan: CodePlan
    design_revision: int
    requirements_revision: int
    files: list[FileState]
    problems: list[str] = Field(default_factory=list)
    updated_at: str

    def state(self, path: str) -> FileState | None:
        return next((f for f in self.files if f.path == path), None)

    def pending(self) -> list[str]:
        """Pending files in dependency order."""
        status = {f.path: f.status for f in self.files}
        return [f.path for f in self.plan.order() if status.get(f.path) == "pending"]

    @property
    def complete(self) -> bool:
        return all(f.status != "pending" for f in self.files)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def src_path(path: str) -> str:
    return f"{SRC_DIR}/{path}"


# ---------------------------------------------------------------- metadata
def load_document(project_dir: Path) -> CodegenDocument | None:
    raw = file_io.read_text(project_dir, META_FILE)
    return CodegenDocument.model_validate_json(raw) if raw is not None else None


def save_document(project_dir: Path, doc: CodegenDocument) -> None:
    doc.updated_at = _now()
    file_io.write_text(project_dir, META_FILE, doc.model_dump_json(indent=2) + "\n")


def new_document(project_dir: Path, plan: CodePlan, design_revision: int,
                 requirements_revision: int, previous: CodegenDocument | None) -> CodegenDocument:
    """Document for a (new) plan. Files that keep their path and classes keep their status;
    files no longer planned are deleted from src/."""
    kept: dict[str, FileState] = {}
    if previous is not None:
        for old in previous.plan.files:
            new = plan.file(old.path)
            state = previous.state(old.path)
            if new is not None and sorted(new.classes) == sorted(old.classes) and state:
                kept[old.path] = state
            elif new is None:
                path = file_io.resolve(project_dir, src_path(old.path))
                path.unlink(missing_ok=True)
    return CodegenDocument(
        project=Path(project_dir).name, plan=plan, design_revision=design_revision,
        requirements_revision=requirements_revision,
        files=[kept.get(f.path, FileState(path=f.path)) for f in plan.files],
        updated_at=_now(),
    )


# ---------------------------------------------------------------- source files
def read_file(project_dir: Path, path: str) -> str | None:
    return file_io.read_text(project_dir, src_path(path))


def write_file(project_dir: Path, doc: CodegenDocument, path: str, content: str,
               status: FileStatus) -> None:
    file_io.write_text(project_dir, src_path(path), content)
    state = doc.state(path)
    state.status, state.sha256, state.updated_at = status, _sha(content), _now()


def write_support_files(project_dir: Path, plan: CodePlan) -> None:
    """__init__.py for every package folder of planned Python files, and requirements.txt."""
    folders = {str(Path(f.path).parent).replace("\\", "/") for f in plan.files if f.path.endswith(".py")}
    for folder in sorted(folders):
        parts = folder.split("/")
        for i in range(1, len(parts) + 1):
            init = "/".join(parts[:i]) + "/__init__.py"
            if plan.file(init) is None and read_file(project_dir, init) is None:
                file_io.write_text(project_dir, src_path(init), f'"""{parts[i - 1]} package."""\n')
    file_io.write_text(project_dir, src_path("requirements.txt"),
                       "\n".join(plan.dependencies) + "\n")


def sources(project_dir: Path) -> dict[str, str]:
    """All files under src/ (path relative to src/ -> content)."""
    out = {}
    for rel in file_io.list_files(project_dir, SRC_DIR):
        path = rel[len(SRC_DIR) + 1:]
        if "__pycache__" not in path:
            out[path] = file_io.read_text(project_dir, rel) or ""
    return out


def check(project_dir: Path, doc: CodegenDocument) -> list[str]:
    """Static problems of the generated files (syntax, planned classes, internal imports)."""
    problems: list[str] = []
    files = sources(project_dir)
    for f in doc.plan.files:
        state = doc.state(f.path)
        if state.status == "pending":
            continue
        content = files.get(f.path)
        if content is None:
            problems.append(f"{f.path}: file is missing")
            continue
        problems += [f"{f.path}: {p}" for p in file_problems(f, content, doc.plan)]
    problems += internal_import_problems(files, doc.plan.package)
    if doc.complete:   # wiring can only be judged once every page and script exists
        problems += frontend_problems(files, doc.plan.package)
    return problems


def zip_sources(project_dir: Path) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for path, content in sorted(sources(project_dir).items()):
            zf.writestr(f"src/{path}", content)
    return buf.getvalue()
