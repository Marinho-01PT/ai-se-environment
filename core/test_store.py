"""P5 artefacts: generated tests under tests/ and testing.json (plan, file status, runs).

testing.json (project root) holds the TestPlan, the status of every planned test file, the
last test run (with a fingerprint of src/ and tests/ at run time, so the gate can tell
whether the result is still current), a short run history and the fix-loop rounds.
"""

from __future__ import annotations

import hashlib
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from se_agents.test_agent import TestPlan
from tools import file_io
from tools.pytest_runner import TestRun

META_FILE = "testing.json"
MAX_HISTORY = 20

FileStatus = Literal["pending", "generated", "edited", "fixed"]


class TestFileState(BaseModel):
    __test__ = False  # not a pytest test class
    path: str
    status: FileStatus = "pending"
    sha256: str | None = None
    updated_at: str | None = None


class CaseResult(BaseModel):
    nodeid: str
    file: str
    name: str
    outcome: str
    message: str = ""
    details: str = ""


class RunRecord(BaseModel):
    at: str
    passed: int
    failed: int
    errors: int
    skipped: int
    duration: float
    exit_code: int | None
    timed_out: bool
    fingerprint: str
    output: str = ""
    cases: list[CaseResult] = Field(default_factory=list)
    label: str = "manual"                    # manual | fix round N

    @property
    def green(self) -> bool:
        return (not self.timed_out and self.failed == 0 and self.errors == 0
                and self.passed > 0 and self.exit_code == 0)

    def failures(self) -> list[CaseResult]:
        return [c for c in self.cases if c.outcome in ("failed", "error")]


class FixRound(BaseModel):
    round: int
    at: str
    analysis: str
    fixes: list[dict]                        # path, target, reason, instructions, applied
    before: str                              # e.g. "12 passed, 3 failed"
    after: str


class TestingDocument(BaseModel):
    __test__ = False  # not a pytest test class
    project: str
    plan: TestPlan
    files: list[TestFileState]
    last_run: RunRecord | None = None
    history: list[dict] = Field(default_factory=list)   # short summaries of earlier runs
    fix_rounds: list[FixRound] = Field(default_factory=list)
    updated_at: str

    def state(self, path: str) -> TestFileState | None:
        return next((f for f in self.files if f.path == path), None)

    def pending(self) -> list[str]:
        status = {f.path: f.status for f in self.files}
        return [f.path for f in self.plan.order() if status.get(f.path) == "pending"]

    @property
    def complete(self) -> bool:
        return all(f.status != "pending" for f in self.files)


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def summary(run: RunRecord | TestRun) -> str:
    if run.timed_out:
        return "timed out"
    parts = [f"{run.passed} passed"]
    if run.failed:
        parts.append(f"{run.failed} failed")
    if run.errors:
        parts.append(f"{run.errors} error(s)")
    if run.skipped:
        parts.append(f"{run.skipped} skipped")
    return ", ".join(parts)


# ---------------------------------------------------------------- persistence
def load_document(project_dir: Path) -> TestingDocument | None:
    raw = file_io.read_text(project_dir, META_FILE)
    return TestingDocument.model_validate_json(raw) if raw is not None else None


def save_document(project_dir: Path, doc: TestingDocument) -> None:
    doc.updated_at = now()
    file_io.write_text(project_dir, META_FILE, doc.model_dump_json(indent=2) + "\n")


def new_document(project_dir: Path, plan: TestPlan, previous: TestingDocument | None) -> TestingDocument:
    """Document for a (new) plan; unchanged files keep their status, removed files are deleted."""
    kept: dict[str, TestFileState] = {}
    if previous is not None:
        for old in previous.plan.files:
            new = plan.file(old.path)
            if new is not None and sorted(new.req_ids) == sorted(old.req_ids) and new.kind == old.kind:
                kept[old.path] = previous.state(old.path)
            elif new is None:
                file_io.resolve(project_dir, old.path).unlink(missing_ok=True)
    return TestingDocument(
        project=Path(project_dir).name, plan=plan,
        files=[kept.get(f.path) or TestFileState(path=f.path) for f in plan.files],
        last_run=previous.last_run if previous else None,
        history=previous.history if previous else [],
        fix_rounds=previous.fix_rounds if previous else [],
        updated_at=now(),
    )


def read_file(project_dir: Path, path: str) -> str | None:
    return file_io.read_text(project_dir, path)


def write_file(project_dir: Path, doc: TestingDocument, path: str, content: str,
               status: FileStatus) -> None:
    file_io.write_text(project_dir, path, content)
    state = doc.state(path)
    state.status = status
    state.sha256 = hashlib.sha256(content.encode("utf-8")).hexdigest()
    state.updated_at = now()


def record_run(project_dir: Path, doc: TestingDocument, run: TestRun, label: str = "manual") -> RunRecord:
    record = RunRecord(
        at=now(), passed=run.passed, failed=run.failed, errors=run.errors, skipped=run.skipped,
        duration=round(run.duration, 2), exit_code=run.exit_code, timed_out=run.timed_out,
        fingerprint=file_io.fingerprint(project_dir), output=run.output, label=label,
        cases=[CaseResult(**{k: v for k, v in asdict(c).items() if k != "duration"})
               for c in run.cases],
    )
    if doc.last_run is not None:
        doc.history = (doc.history + [{"at": doc.last_run.at, "label": doc.last_run.label,
                                       "summary": summary(doc.last_run)}])[-MAX_HISTORY:]
    doc.last_run = record
    return record


def is_current(project_dir: Path, doc: TestingDocument | None) -> bool:
    """True if the last run tested exactly the current src/ and tests/."""
    return bool(doc and doc.last_run and doc.last_run.fingerprint == file_io.fingerprint(project_dir))
