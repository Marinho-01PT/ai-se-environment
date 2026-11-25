import json

import pytest

from core.orchestrator import PHASES, REQUIRED_ARTEFACTS, Orchestrator, Phase, PhaseError, PhaseStatus


def make_artefacts(project_dir):
    """Create the files the approval gate requires (content irrelevant here)."""
    for names in REQUIRED_ARTEFACTS.values():
        for name in names:
            path = project_dir / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("{}")


def test_new_project_starts_all_draft(tmp_path):
    orch = Orchestrator(tmp_path / "demo")
    assert all(orch.status(p) is PhaseStatus.DRAFT for p in PHASES)
    assert orch.current_phase is Phase.P1
    assert (tmp_path / "demo" / "state.json").exists()


def test_approve_in_order_and_persist(tmp_path):
    orch = Orchestrator(tmp_path / "demo")
    make_artefacts(tmp_path / "demo")
    orch.approve(Phase.P1)
    assert orch.current_phase is Phase.P2

    reloaded = Orchestrator(tmp_path / "demo")
    assert reloaded.status(Phase.P1) is PhaseStatus.APPROVED
    data = json.loads((tmp_path / "demo" / "state.json").read_text())
    assert data["phases"]["P1"] == "approved"


def test_cannot_skip_phase(tmp_path):
    orch = Orchestrator(tmp_path / "demo")
    with pytest.raises(PhaseError):
        orch.approve(Phase.P3)


def test_reopen_resets_later_phases(tmp_path):
    orch = Orchestrator(tmp_path / "demo")
    make_artefacts(tmp_path / "demo")
    for p in PHASES[:4]:
        orch.approve(p)
    orch.reopen(Phase.P2)
    assert orch.status(Phase.P1) is PhaseStatus.APPROVED
    assert all(orch.status(p) is PhaseStatus.DRAFT for p in PHASES[1:])
    assert orch.current_phase is Phase.P2


def test_all_approved(tmp_path, monkeypatch):
    # content-based gate checks are tested in the phase flow tests; here only the order matters
    monkeypatch.setattr("core.orchestrator.GATE_CHECKS", {})
    orch = Orchestrator(tmp_path / "demo")
    make_artefacts(tmp_path / "demo")
    for p in PHASES:
        orch.approve(p)
    assert orch.current_phase is None


def test_gate_blocks_approval_without_artefacts(tmp_path):
    orch = Orchestrator(tmp_path / "demo")
    assert orch.missing_artefacts(Phase.P1) == ["requirements.json", "requirements.md"]
    assert not orch.can_approve(Phase.P1)
    with pytest.raises(PhaseError, match="missing"):
        orch.approve(Phase.P1)
