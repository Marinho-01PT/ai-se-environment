"""P2 workflow tests with the LLM mocked (scripted replies through the real run_structured)."""

import json

import httpx2 as httpx
import openai
import pytest

from core import conversation, design_flow as flow, design_store, requirements_store
from core.orchestrator import Orchestrator, Phase, PhaseError, PhaseStatus
from se_agents.requirements_agent import RequirementsReply
from tests.conftest import CLASS_DIAGRAM, design_reply, spec_reply
from tools.diagram_render import DiagramError


@pytest.fixture
def approved(project):
    """A project whose requirements (REQ-001..003, NFR-001) are approved."""
    requirements_store.commit_spec(project, RequirementsReply.model_validate(spec_reply()), "agent")
    Orchestrator(project).approve(Phase.P1)
    return project


def p2_kinds(project):
    return [m.kind for m in conversation.load(project) if m.phase in ("P2", "P3")]


def test_generation_requires_approved_requirements(project, fake_llm):
    requirements_store.commit_spec(project, RequirementsReply.model_validate(spec_reply()), "agent")
    with pytest.raises(ValueError, match="Approve the requirements"):
        flow.generate_design(project)
    assert fake_llm.prompts == []


def test_generate_writes_diagrams_and_metadata(approved, fake_llm):
    fake_llm.script(design_reply())
    labels: list[str] = []
    result = flow.generate_design(approved, "Use FastAPI and SQLite", progress=labels.append)

    doc = result.design
    assert doc.revision == 1 and doc.requirements_revision == 1
    assert [uc.id for uc in doc.use_cases] == ["UC-01", "UC-02", "UC-03"]
    for kind in ("use_case", "class", "sequence", "deployment"):
        assert (approved / "design" / f"{kind}.mmd").exists()
    assert (approved / "design" / "class.mmd").read_text(encoding="utf-8") == CLASS_DIAGRAM
    assert flow.p2_state(approved) is flow.P2State.HAS_DESIGN
    assert p2_kinds(approved) == ["request", "design"]
    assert labels == [flow.STATUS_GENERATING, flow.STATUS_WRITING]

    prompt = fake_llm.prompts[0]
    assert "REQ-001" in prompt and "Use FastAPI and SQLite" in prompt
    assert "Create the complete design" in prompt
    assert Orchestrator(approved).missing_artefacts(Phase.P2) == []


def test_uncovered_requirement_triggers_repair_retry(approved, fake_llm):
    incomplete = design_reply()
    incomplete["use_cases"] = incomplete["use_cases"][:2]          # REQ-003 not covered
    fake_llm.script(incomplete, design_reply())
    flow.generate_design(approved)

    assert len(fake_llm.prompts) == 2
    assert "not covered by any use case: REQ-003" in fake_llm.prompts[1]


def test_invalid_mermaid_triggers_repair_retry(approved, fake_llm):
    broken = design_reply(sequence_diagram="sequenceDiagram\n A->>B: x\n loop forever\n A->>B: y")
    fake_llm.script(broken, design_reply())
    flow.generate_design(approved)
    assert "sequence diagram" in fake_llm.prompts[1] and "not closed" in fake_llm.prompts[1]


def test_unknown_requirement_id_and_class_mismatch_are_rejected(approved, fake_llm):
    bad = design_reply()
    bad["use_cases"][0]["req_ids"] = ["REQ-001", "REQ-099"]
    bad["classes"] = bad["classes"][:2]                            # TaskRepository untraced
    fake_llm.script(bad, design_reply())
    flow.generate_design(approved)
    repair = fake_llm.prompts[1]
    assert "UC-01->REQ-099" in repair
    assert "['TaskRepository'] are in the class diagram but not listed" in repair


def test_llm_error_keeps_input_and_retry_works(approved, fake_llm):
    req = httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions")
    fake_llm.script(openai.APIStatusError("x", response=httpx.Response(402, request=req), body=None))
    with pytest.raises(Exception):
        flow.generate_design(approved, "Use Flask")
    assert flow.p2_state(approved) is flow.P2State.READY_TO_GENERATE
    assert not (approved / "design" / "design.json").exists()

    fake_llm.script(design_reply())
    assert flow.retry(approved).design.revision == 1
    assert "Use Flask" in fake_llm.prompts[-1]


def test_feedback_regenerates_with_current_design(approved, fake_llm):
    fake_llm.script(design_reply(), design_reply(summary="Now with a separate RecurrenceService."))
    flow.generate_design(approved)
    result = flow.regenerate_with_feedback(approved, "Add a RecurrenceService")

    assert result.design.revision == 2
    prompt = fake_llm.prompts[1]
    assert "## Current design" in prompt and "Add a RecurrenceService" in prompt
    assert "Revise the current design" in prompt
    # older feedback is not repeated once a design reflects it
    fake_llm.script(design_reply())
    flow.submit_message(approved, "Rename Task to TodoItem")
    assert "Add a RecurrenceService" not in fake_llm.prompts[2].split("## Developer feedback")[1]


def test_regenerating_reopens_nothing_while_p2_is_draft(approved, fake_llm):
    fake_llm.script(design_reply(), design_reply())
    flow.generate_design(approved)
    assert flow.active_phase(approved) is Phase.P2
    result = flow.regenerate_with_feedback(approved, "Show the delete flow")
    assert result.phase == "P2" and not result.reopened


def test_after_p2_approval_changes_are_p3_refinement(approved, fake_llm):
    fake_llm.script(design_reply(), design_reply(), design_reply())
    flow.generate_design(approved)
    Orchestrator(approved).approve(Phase.P2)
    assert flow.active_phase(approved) is Phase.P3

    result = flow.regenerate_with_feedback(approved, "Show the delete flow")
    assert result.phase == "P3" and not result.reopened      # P3 was still a draft
    assert [m.phase for m in conversation.load(approved)][-2:] == ["P3", "P3"]
    assert Orchestrator(approved).status(Phase.P2) is PhaseStatus.APPROVED

    (approved / "design" / "review.json").write_text('{"suggestions": []}')
    Orchestrator(approved).approve(Phase.P3)
    result = flow.regenerate_with_feedback(approved, "Rename Task")
    orch = Orchestrator(approved)
    assert result.reopened
    assert orch.status(Phase.P2) is PhaseStatus.APPROVED
    assert orch.status(Phase.P3) is PhaseStatus.DRAFT


def test_valid_manual_edit_is_saved(approved, fake_llm):
    fake_llm.script(design_reply())
    flow.generate_design(approved)
    Orchestrator(approved).approve(Phase.P2)

    edited = CLASS_DIAGRAM.replace("+bool done", "+bool done\n    +datetime due")
    result = flow.save_diagram_edit(approved, "class", edited)
    assert result.phase == "P3" and result.design.revision == 2 and result.design.source == "edit"
    assert "+datetime due" in (approved / "design" / "class.mmd").read_text(encoding="utf-8")
    assert p2_kinds(approved)[-1] == "edit"
    assert design_store.consistency_warnings(approved, None) == []


def test_invalid_manual_edit_writes_nothing(approved, fake_llm):
    fake_llm.script(design_reply())
    flow.generate_design(approved)
    Orchestrator(approved).approve(Phase.P2)
    before = (approved / "design" / "class.mmd").read_text(encoding="utf-8")

    with pytest.raises(DiagramError):
        flow.save_diagram_edit(approved, "class", "classDiagram\n class A {\n")
    assert (approved / "design" / "class.mmd").read_text(encoding="utf-8") == before
    assert Orchestrator(approved).status(Phase.P2) is PhaseStatus.APPROVED


def test_edit_that_breaks_trace_is_reported_as_warning(approved, fake_llm):
    fake_llm.script(design_reply())
    flow.generate_design(approved)
    flow.save_diagram_edit(approved, "class", CLASS_DIAGRAM + "  class AuditLog {\n    +str entry\n  }\n")
    warnings = design_store.consistency_warnings(approved, None)
    assert any("AuditLog" in w and "not listed" in w for w in warnings)


def test_changed_requirements_make_design_stale(approved, fake_llm):
    fake_llm.script(design_reply())
    flow.generate_design(approved)
    assert not flow.is_stale(approved)

    spec = spec_reply()
    spec["functional"][0]["title"] = "Create a task"
    requirements_store.commit_spec(approved, RequirementsReply.model_validate(spec), "edit")
    assert flow.is_stale(approved)


def test_p2_cannot_be_approved_without_design(approved):
    with pytest.raises(PhaseError, match="missing design/design.json"):
        Orchestrator(approved).approve(Phase.P2)


def test_design_json_round_trip(approved, fake_llm):
    fake_llm.script(design_reply())
    flow.generate_design(approved)
    raw = json.loads((approved / "design" / "design.json").read_text(encoding="utf-8"))
    assert raw["classes"][1]["name"] == "TaskService"
    reply = design_store.current_reply(approved)
    assert reply.class_diagram == CLASS_DIAGRAM
