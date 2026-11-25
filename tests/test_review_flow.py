"""P3 review workflow tests with the LLM mocked."""

import pytest

from core import conversation, design_flow, design_store, requirements_store
from core import review_flow as flow
from core.orchestrator import Orchestrator, Phase, PhaseError, PhaseStatus
from se_agents.requirements_agent import RequirementsReply
from tests.conftest import SEQUENCE_DIAGRAM, design_reply, spec_reply


def review_reply(n: int = 2) -> dict:
    return {
        "assessment": "Solid layering; persistence needs error handling.",
        "suggestions": [
            {"category": "missing_element", "severity": "medium" if i else "high",
             "title": f"Suggestion {i + 1}", "rationale": f"Rationale {i + 1}.",
             "proposed_change": f"Change number {i + 1}.", "affects": ["class"],
             "req_ids": ["REQ-001"]}
            for i in range(n)
        ],
    }


@pytest.fixture
def designed(project, fake_llm):
    """Approved requirements and an approved design (P3 is the current phase)."""
    requirements_store.commit_spec(project, RequirementsReply.model_validate(spec_reply()), "agent")
    Orchestrator(project).approve(Phase.P1)
    fake_llm.script(design_reply())
    design_flow.generate_design(project)
    Orchestrator(project).approve(Phase.P2)
    return project


def test_review_requires_approved_design(project, fake_llm):
    requirements_store.commit_spec(project, RequirementsReply.model_validate(spec_reply()), "agent")
    Orchestrator(project).approve(Phase.P1)
    fake_llm.script(design_reply())
    design_flow.generate_design(project)
    with pytest.raises(ValueError, match="Approve the design"):
        flow.run_review(project)


def test_review_combines_checks_and_llm_suggestions(designed, fake_llm):
    seq = SEQUENCE_DIAGRAM.replace("S->>R: save(task)", "S->>R: persist(task)")
    design_flow.save_diagram_edit(designed, "sequence", seq)
    fake_llm.script(review_reply(2))
    labels: list[str] = []
    review = flow.run_review(designed, progress=labels.append)

    assert [s.id for s in review.suggestions] == ["S-01", "S-02", "S-03"]
    assert [(s.source, s.severity) for s in review.suggestions] == [
        ("check", "high"), ("review", "high"), ("review", "medium")]
    assert review.suggestions[0].title == "TaskRepository.persist() is called but not declared"
    assert review.design_revision == 2
    assert labels == [flow.STATUS_CHECKING, flow.STATUS_REVIEWING]
    prompt = fake_llm.prompts[-1]
    assert "Automatic findings" in prompt and "persist()" in prompt
    assert conversation.load(designed)[-1].kind == "review"


def test_p3_gate_needs_every_suggestion_decided_and_applied(designed, fake_llm):
    orch = Orchestrator(designed)
    assert "missing design/review.json" in orch.blockers(Phase.P3)[0]

    fake_llm.script(review_reply(2))
    flow.run_review(designed)
    assert "undecided review suggestions: S-01, S-02" in Orchestrator(designed).blockers(Phase.P3)

    flow.decide(designed, "S-01", "accepted")
    flow.decide(designed, "S-02", "rejected")
    with pytest.raises(PhaseError, match="accepted suggestions not applied yet: S-01"):
        Orchestrator(designed).approve(Phase.P3)

    fake_llm.script(design_reply(summary="Revised with error handling."))
    result = flow.apply_accepted(designed, note="Keep it small")
    assert result.phase == "P3" and result.design.revision == 2
    prompt = fake_llm.prompts[-1]
    assert "S-01 Suggestion 1: Change number 1." in prompt and "Suggestion 2" not in prompt
    assert "Keep it small" in prompt

    review = flow.load_review(designed)
    assert review.suggestions[0].status == "applied" and review.suggestions[0].applied_in == 2
    assert flow.is_outdated(designed)
    Orchestrator(designed).approve(Phase.P3)
    assert Orchestrator(designed).status(Phase.P3) is PhaseStatus.APPROVED


def test_failed_apply_is_marked_applied_after_retry(designed, fake_llm):
    import httpx2 as httpx
    import openai
    fake_llm.script(review_reply(1))
    flow.run_review(designed)
    flow.decide(designed, "S-01", "accepted")

    req = httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions")
    fake_llm.script(openai.APIStatusError("x", response=httpx.Response(503, request=req), body=None),
                    *[openai.APIStatusError("x", response=httpx.Response(503, request=req), body=None)] * 3)
    with pytest.raises(Exception):
        flow.apply_accepted(designed)
    assert flow.load_review(designed).suggestions[0].status == "accepted"

    fake_llm.script(design_reply())
    design_flow.retry(designed)
    assert flow.sync_applied(designed).suggestions[0].status == "applied"


def test_new_review_does_not_inherit_old_applied_ids(designed, fake_llm):
    fake_llm.script(review_reply(1), design_reply(), review_reply(1))
    flow.run_review(designed)
    flow.decide(designed, "S-01", "accepted")
    flow.apply_accepted(designed)
    flow.run_review(designed)
    flow.decide(designed, "S-01", "accepted")
    assert flow.sync_applied(designed).suggestions[0].status == "accepted"


def test_decisions_validate_input(designed, fake_llm):
    fake_llm.script(review_reply(1))
    flow.run_review(designed)
    with pytest.raises(ValueError, match="Unknown suggestion"):
        flow.decide(designed, "S-09", "accepted")
    with pytest.raises(ValueError, match="Invalid decision"):
        flow.decide(designed, "S-01", "applied")
    with pytest.raises(ValueError, match="Accept at least one"):
        flow.apply_accepted(designed)


def test_history_keeps_revisions_and_diffs(designed, fake_llm):
    seq = SEQUENCE_DIAGRAM.replace("S->>R: save(task)", "S->>R: persist(task)")
    design_flow.save_diagram_edit(designed, "sequence", seq)
    assert design_store.list_revisions(designed) == [1, 2]
    diff = design_store.diff_revisions(designed, 1, 2, "sequence")
    assert "-    S->>R: save(task)" in diff and "+    S->>R: persist(task)" in diff
    assert design_store.diff_revisions(designed, 1, 2, "class") == ""
