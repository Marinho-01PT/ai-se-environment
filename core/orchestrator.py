"""Phase state machine P1..P7 with per-phase status persisted in state.json.

Rules:
- Phases run in order. The *current* phase is the first one not yet approved.
- Only the current phase can be approved (developer gate between phases).
- Reopening a phase (e.g. P3 refinement, P7 change propagation) sets it and
  every later phase back to draft, since their artefacts may now be stale.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path


class Phase(str, Enum):
    P1 = "P1"
    P2 = "P2"
    P3 = "P3"
    P4 = "P4"
    P5 = "P5"
    P6 = "P6"
    P7 = "P7"

    @property
    def title(self) -> str:
        return PHASE_TITLES[self]


PHASE_TITLES: dict[Phase, str] = {
    Phase.P1: "Requirements",
    Phase.P2: "UML Design",
    Phase.P3: "Design Refinement",
    Phase.P4: "Code Generation",
    Phase.P5: "Testing",
    Phase.P6: "Deployment",
    Phase.P7: "Maintenance",
}

PHASES: list[Phase] = list(Phase)

# Approval gate: files (relative to the project dir) that must exist before approving.
REQUIRED_ARTEFACTS: dict[Phase, list[str]] = {
    Phase.P1: ["requirements.json", "requirements.md"],
    Phase.P2: ["design/design.json", "design/use_case.mmd", "design/class.mmd",
               "design/sequence.mmd", "design/deployment.mmd"],
    Phase.P3: ["design/review.json"],
    Phase.P4: ["codegen.json"],
    Phase.P5: ["testing.json"],
    Phase.P6: ["deploy.json", "deploy/Dockerfile", "deploy/docker-compose.yml"],
    Phase.P7: ["maintenance.json"],
}


def _p3_blockers(project_dir: Path) -> list[str]:
    """P3 needs every review suggestion decided, and accepted ones applied."""
    path = project_dir / "design" / "review.json"
    if not path.exists():
        return []
    suggestions = json.loads(path.read_text(encoding="utf-8")).get("suggestions", [])
    open_ = [s["id"] for s in suggestions if s.get("status") == "open"]
    pending = [s["id"] for s in suggestions if s.get("status") == "accepted"]
    out = []
    if open_:
        out.append(f"undecided review suggestions: {', '.join(open_)}")
    if pending:
        out.append(f"accepted suggestions not applied yet: {', '.join(pending)}")
    return out


def _p4_blockers(project_dir: Path) -> list[str]:
    """P4 needs every planned file generated and a clean static check."""
    path = project_dir / "codegen.json"
    if not path.exists():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    out = []
    if pending := [f["path"] for f in data.get("files", []) if f.get("status") == "pending"]:
        out.append(f"{len(pending)} planned file(s) not generated yet")
    if problems := data.get("problems", []):
        out.append(f"{len(problems)} static check problem(s)")
    return out


def _p5_blockers(project_dir: Path) -> list[str]:
    """P5 needs every test file and a green run of exactly the current src/ and tests/."""
    from tools.file_io import fingerprint
    path = project_dir / "testing.json"
    if not path.exists():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    if pending := [f["path"] for f in data.get("files", []) if f.get("status") == "pending"]:
        return [f"{len(pending)} planned test file(s) not written yet"]
    run = data.get("last_run")
    if not run:
        return ["the tests have not been run yet"]
    out = []
    if run.get("fingerprint") != fingerprint(project_dir):
        out.append("code or tests changed since the last run (run the tests again)")
    if run.get("timed_out") or run.get("failed") or run.get("errors") or not run.get("passed")             or run.get("exit_code") != 0:
        out.append("the last test run was not green")
    return out


def _p6_blockers(project_dir: Path) -> list[str]:
    """P6 needs a clean static check, a passed start check and green tests of the current
    files; the Docker smoke test is optional, but a failed one of the current files blocks."""
    from tools.file_io import fingerprint
    path = project_dir / "deploy.json"
    if not path.exists():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    out = []
    current = fingerprint(project_dir, ("src", "deploy"))
    if problems := data.get("problems", []):
        out.append(f"{len(problems)} static check problem(s) in the container files")
    start = data.get("start_check")
    if not start or not start.get("ok") or start.get("fingerprint") != current:
        out.append("no passed start check of the current files")
    out += [f"tests: {b}" for b in _p5_blockers(project_dir)]   # code may change in P6
    smoke = data.get("smoke")
    if smoke and not smoke.get("ok") and smoke.get("stage") != "docker"             and smoke.get("fingerprint") == current:
        out.append("the smoke test of the current files failed")
    return out


def _p7_blockers(project_dir: Path) -> list[str]:
    """P7 (a maintenance release) needs every change request finished, a drift check of the
    current design and code without open findings, and the P5/P6 checks on the current code."""
    from tools.file_io import fingerprint
    path = project_dir / "maintenance.json"
    if not path.exists():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    out = []
    if open_crs := [c["id"] for c in data.get("changes", [])
                    if c.get("status") in ("analysed", "applying", "failed")]:
        out.append(f"change requests not finished: {', '.join(open_crs)}")
    if data.get("drift_fingerprint") != fingerprint(project_dir, ("src", "design")):
        out.append("no drift check of the current design and code")
    elif open_drift := [d["id"] for d in data.get("drift", []) if d.get("resolution") == "open"]:
        out.append(f"{len(open_drift)} drift finding(s) without a decision")
    out += [f"tests: {b}" for b in _p5_blockers(project_dir)]
    if (project_dir / "deploy.json").exists():
        out += [f"deployment: {b}" for b in _p6_blockers(project_dir) if not b.startswith("tests:")]
    return out


# Extra approval conditions beyond required files (read artefacts directly, no flow imports).
GATE_CHECKS: dict[Phase, Callable[[Path], list[str]]] = {
    Phase.P3: _p3_blockers,
    Phase.P4: _p4_blockers,
    Phase.P5: _p5_blockers,
    Phase.P6: _p6_blockers,
    Phase.P7: _p7_blockers,
}


class PhaseStatus(str, Enum):
    DRAFT = "draft"
    APPROVED = "approved"


class PhaseError(Exception):
    """Raised on an invalid phase transition."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Orchestrator:
    """Tracks phase progress for one project in workspace/<project>/state.json."""

    STATE_FILE = "state.json"

    def __init__(self, project_dir: Path):
        self.project_dir = Path(project_dir)
        self.state_path = self.project_dir / self.STATE_FILE
        self.statuses: dict[Phase, PhaseStatus] = {p: PhaseStatus.DRAFT for p in PHASES}
        self.updated_at: str | None = None
        if self.state_path.exists():
            self._load()
        else:
            self.save()

    # ---- queries -------------------------------------------------------
    @property
    def project_name(self) -> str:
        return self.project_dir.name

    @property
    def current_phase(self) -> Phase | None:
        """First non-approved phase, or None if all phases are approved."""
        for phase in PHASES:
            if self.statuses[phase] is not PhaseStatus.APPROVED:
                return phase
        return None

    def status(self, phase: Phase) -> PhaseStatus:
        return self.statuses[phase]

    def missing_artefacts(self, phase: Phase) -> list[str]:
        """Artefacts that must exist before `phase` can be approved."""
        return [f for f in REQUIRED_ARTEFACTS.get(phase, []) if not (self.project_dir / f).exists()]

    def blockers(self, phase: Phase) -> list[str]:
        """Everything that prevents approving `phase` (missing files, gate checks)."""
        out = []
        if missing := self.missing_artefacts(phase):
            out.append(f"missing {', '.join(missing)}")
        if check := GATE_CHECKS.get(phase):
            out += check(self.project_dir)
        return out

    def can_approve(self, phase: Phase) -> bool:
        return phase == self.current_phase and not self.blockers(phase)

    # ---- transitions ---------------------------------------------------
    def approve(self, phase: Phase) -> None:
        if phase != self.current_phase:
            raise PhaseError(
                f"Cannot approve {phase.value}: current phase is "
                f"{self.current_phase.value if self.current_phase else 'none (all approved)'}"
            )
        if blockers := self.blockers(phase):
            raise PhaseError(f"Cannot approve {phase.value}: {'; '.join(blockers)}")
        self.statuses[phase] = PhaseStatus.APPROVED
        self.save()

    def reopen(self, phase: Phase) -> None:
        """Set `phase` and all later phases back to draft."""
        start = PHASES.index(phase)
        for p in PHASES[start:]:
            self.statuses[p] = PhaseStatus.DRAFT
        self.save()

    # ---- persistence ---------------------------------------------------
    def to_dict(self) -> dict:
        return {
            "project": self.project_name,
            "updated_at": self.updated_at,
            "phases": {p.value: self.statuses[p].value for p in PHASES},
        }

    def save(self) -> None:
        self.project_dir.mkdir(parents=True, exist_ok=True)
        self.updated_at = _now()
        tmp = self.state_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self.to_dict(), indent=2) + "\n", encoding="utf-8")
        tmp.replace(self.state_path)

    def _load(self) -> None:
        data = json.loads(self.state_path.read_text(encoding="utf-8"))
        for key, value in data.get("phases", {}).items():
            self.statuses[Phase(key)] = PhaseStatus(value)
        self.updated_at = data.get("updated_at")
