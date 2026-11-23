"""P1 workflow tests with the LLM mocked (scripted replies through the real run_structured)."""

import httpx2 as httpx
import openai
import pytest

from core import conversation, requirements_flow as flow, requirements_store as store
from core.llm import LLMBudgetError
from core.orchestrator import Orchestrator, Phase, PhaseError, PhaseStatus
from se_agents.requirements_agent import MAX_QUESTION_ROUNDS
from tests.conftest import BASE_FRS, fr, questions_reply, spec_reply


def api_error(status: int) -> openai.APIStatusError:
    req = httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions")
    return openai.APIStatusError("err", response=httpx.Response(status, request=req), body=None)


def kinds(project):
    return [m.kind for m in conversation.load(project)]


# ---------------------------------------------------------------- questions flow
def test_vague_description_leads_to_questions(project, fake_llm):
    fake_llm.script(questions_reply(3))
    labels: list[str] = []
    result = flow.submit_description(project, "A to-do app", progress=labels.append)

    assert result.questions is not None and len(result.questions.questions) == 3
    assert flow.p1_state(project) is flow.P1State.AWAITING_ANSWERS
    assert kinds(project) == ["description", "questions"]
    assert labels == [flow.STATUS_ANALYSING, flow.STATUS_QUESTIONS]
    assert not (project / "requirements.md").exists()
    assert "You MAY reply" in fake_llm.prompts[0]


def test_answers_lead_to_requirements_and_files(project, fake_llm):
    fake_llm.script(questions_reply(2), spec_reply())
    flow.submit_description(project, "A to-do app")
    labels: list[str] = []
    result = flow.submit_answers(project, ["Single user, web UI", ""], progress=labels.append)

    assert result.document is not None and result.document.revision == 1
    assert flow.p1_state(project) is flow.P1State.HAS_REQUIREMENTS
    assert (project / "requirements.md").exists() and (project / "requirements.json").exists()
    assert kinds(project) == ["description", "questions", "answers", "requirements"]
    assert labels[-1] == flow.STATUS_WRITING
    prompt = fake_llm.prompts[1]
    assert "A1: Single user, web UI" in prompt
    assert "(no answer) -> assume: Default assumption number 2" in prompt


def test_unanswered_question_is_recorded_as_assumption_even_if_model_forgets(project, fake_llm):
    fake_llm.script(questions_reply(2), spec_reply(assumptions=[]))
    flow.submit_description(project, "A to-do app")
    doc = flow.submit_answers(project, ["Web UI", None]).document

    texts = [(a.text, a.source) for a in doc.spec.assumptions]
    assert ("Default assumption number 2 about the system", "unanswered_question") in texts
    assert not any("number 1" in t for t, _ in texts)  # answered -> not an assumption


def test_assumption_not_duplicated_when_model_records_it(project, fake_llm):
    recorded = [{"text": "Default assumption number 1 about the system.",
                 "source": "unanswered_question", "related": []}]
    fake_llm.script(questions_reply(1), spec_reply(assumptions=recorded))
    flow.submit_description(project, "A to-do app")
    doc = flow.generate_now(project).document
    assert len(doc.spec.assumptions) == 1


def test_free_text_answer_in_chat(project, fake_llm):
    fake_llm.script(questions_reply(2), spec_reply())
    flow.submit_description(project, "A to-do app")
    flow.submit_message(project, "It's a web app for one user, stored in SQLite.")
    assert "free-form answer" in fake_llm.prompts[1]
    assert flow.p1_state(project) is flow.P1State.HAS_REQUIREMENTS


def test_question_loop_is_capped(project, fake_llm):
    fake_llm.script(*[questions_reply(1)] * MAX_QUESTION_ROUNDS)
    flow.submit_description(project, "A to-do app")
    for _ in range(MAX_QUESTION_ROUNDS - 1):
        flow.submit_answers(project, ["something"])
    assert flow.question_rounds_used(project) == MAX_QUESTION_ROUNDS

    # Final round: the model still tries to ask -> validation-repair forces a spec.
    fake_llm.script(questions_reply(1), spec_reply())
    result = flow.submit_answers(project, ["last answer"])
    assert result.document is not None
    assert "Asking questions is NOT allowed" in fake_llm.prompts[-2]
    assert "failed validation" in fake_llm.prompts[-1]


def test_generate_now_skips_questions(project, fake_llm):
    fake_llm.script(questions_reply(3), spec_reply())
    flow.submit_description(project, "A to-do app")
    result = flow.generate_now(project)
    assert result.document is not None
    assert "Asking questions is NOT allowed" in fake_llm.prompts[-1]


def test_clear_description_goes_straight_to_requirements(project, fake_llm):
    fake_llm.script(spec_reply())
    result = flow.submit_description(project, "A detailed description ...")
    assert result.document is not None
    assert kinds(project) == ["description", "requirements"]


def test_invalid_json_is_repaired_once(project, fake_llm):
    fake_llm.script("Sure! Here you go: {not json", spec_reply())
    assert flow.submit_description(project, "x").document is not None
    assert len(fake_llm.prompts) == 2


# ---------------------------------------------------------------- regeneration + IDs
def test_regenerate_keeps_ids_and_passes_previous_spec(project, fake_llm):
    fake_llm.script(spec_reply())
    flow.submit_description(project, "A to-do app")

    updated = [BASE_FRS[0], BASE_FRS[2],
               fr("REQ-004", "Due dates", "The system shall let a user set a due date on a task.")]
    fake_llm.script(spec_reply(functional=updated))
    labels: list[str] = []
    doc = flow.regenerate_with_feedback(project, "Drop completing; add due dates",
                                        progress=labels.append).document

    assert [r.id for r in doc.spec.functional] == ["REQ-001", "REQ-003", "REQ-004"]
    assert doc.revision == 2 and "REQ-002" in doc.id_registry.retired
    prompt = fake_llm.prompts[-1]
    assert '"id": "REQ-002"' in prompt and "Drop completing; add due dates" in prompt
    assert labels[0] == flow.STATUS_REGENERATING


def test_old_feedback_is_not_resent(project, fake_llm):
    fake_llm.script(spec_reply(), spec_reply(), spec_reply())
    flow.submit_description(project, "x")
    flow.regenerate_with_feedback(project, "first feedback")
    flow.regenerate_with_feedback(project, "second feedback")
    assert "first feedback" not in fake_llm.prompts[-1]
    assert "second feedback" in fake_llm.prompts[-1]


def test_chat_after_requirements_is_feedback(project, fake_llm):
    fake_llm.script(spec_reply(), spec_reply())
    flow.submit_description(project, "x")
    flow.submit_message(project, "Add an admin role")
    assert kinds(project)[-2:] == ["feedback", "requirements"]


# ---------------------------------------------------------------- errors
def test_budget_error_keeps_input_and_retry_works(project, fake_llm):
    fake_llm.script(api_error(402))
    with pytest.raises(LLMBudgetError):
        flow.submit_description(project, "A to-do app")
    assert kinds(project) == ["description"]
    assert flow.p1_state(project) is flow.P1State.READY_TO_GENERATE

    fake_llm.script(spec_reply())
    assert flow.retry(project).document is not None


def test_failed_regeneration_keeps_previous_requirements(project, fake_llm):
    fake_llm.script(spec_reply())
    flow.submit_description(project, "x")
    before = (project / "requirements.md").read_text()
    fake_llm.script(api_error(402))
    with pytest.raises(LLMBudgetError):
        flow.regenerate_with_feedback(project, "change")
    assert (project / "requirements.md").read_text() == before
    fake_llm.script(spec_reply())
    flow.retry(project)
    assert "Asking questions is NOT allowed" in fake_llm.prompts[-1]  # retried as feedback


# ---------------------------------------------------------------- approval gate + edits
def test_p1_cannot_be_approved_without_requirements(project):
    with pytest.raises(PhaseError, match="missing requirements.json"):
        Orchestrator(project).approve(Phase.P1)


def test_edit_after_approval_reopens_p1(project, fake_llm):
    fake_llm.script(spec_reply())
    flow.submit_description(project, "x")
    Orchestrator(project).approve(Phase.P1)

    md = store.read_markdown(project).replace("Create task", "Create a task")
    result = flow.save_markdown_edit(project, md)

    assert result.reopened
    assert Orchestrator(project).status(Phase.P1) is PhaseStatus.DRAFT
    assert result.document.spec.functional[0].id == "REQ-001"
    assert result.document.source == "edit"
    assert kinds(project)[-1] == "edit"


def test_invalid_edit_writes_nothing(project, fake_llm):
    fake_llm.script(spec_reply())
    flow.submit_description(project, "x")
    before_json = (project / "requirements.json").read_text()
    with pytest.raises(store.RequirementsParseError):
        flow.save_markdown_edit(project, "## Summary\n\nonly a summary\n")
    assert (project / "requirements.json").read_text() == before_json


def test_conversation_is_persisted_per_project(tmp_path, fake_llm):
    a, b = tmp_path / "a", tmp_path / "b"
    fake_llm.script(questions_reply(1), spec_reply())
    flow.submit_description(a, "Project A")
    flow.submit_description(b, "Project B")
    assert kinds(a) == ["description", "questions"]
    assert kinds(b) == ["description", "requirements"]
