import pytest
from pydantic import ValidationError

from se_agents.requirements_agent import (
    AgentInput,
    ClarificationRound,
    QuestionsReply,
    RequirementsAgentReply,
    RequirementsReply,
    build_prompt,
)
from tests.conftest import fr, questions_reply, spec_reply


def test_discriminator_picks_questions():
    reply = RequirementsAgentReply.model_validate(questions_reply(3)).root
    assert isinstance(reply, QuestionsReply)
    assert len(reply.questions) == 3


def test_discriminator_picks_requirements():
    reply = RequirementsAgentReply.model_validate(spec_reply()).root
    assert isinstance(reply, RequirementsReply)


def test_at_most_five_questions():
    with pytest.raises(ValidationError):
        QuestionsReply.model_validate(questions_reply(6))


def test_question_requires_default_assumption():
    data = questions_reply(1)
    data["questions"][0]["default_assumption"] = "  "
    with pytest.raises(ValidationError):
        QuestionsReply.model_validate(data)


def test_undeclared_actor_is_rejected_with_helpful_message():
    data = spec_reply(functional=[fr("REQ-001", "Ban user", "The system shall ...", actors=["Admin"])])
    with pytest.raises(ValidationError, match="not declared"):
        RequirementsReply.model_validate(data)


def test_duplicate_ids_rejected():
    data = spec_reply(functional=[fr("REQ-001", "A", "The system shall a."),
                                  fr("REQ-001", "B", "The system shall b.")])
    with pytest.raises(ValidationError, match="duplicate"):
        RequirementsReply.model_validate(data)


def test_requirement_needs_acceptance_criteria():
    item = fr("REQ-001", "A", "The system shall a.")
    item["acceptance_criteria"] = []
    with pytest.raises(ValidationError):
        RequirementsReply.model_validate(spec_reply(functional=[item]))


def test_bad_id_format_rejected():
    with pytest.raises(ValidationError):
        RequirementsReply.model_validate(spec_reply(functional=[fr("REQ-1", "A", "x")]))


def test_prompt_marks_unanswered_questions_as_assumptions():
    q = QuestionsReply.model_validate(questions_reply(2))
    prompt = build_prompt(AgentInput(
        description="A to-do app",
        rounds=[ClarificationRound(q.questions, answers=["Web UI", None])],
    ))
    assert "A1: Web UI" in prompt
    assert "(no answer) -> assume: Default assumption number 2" in prompt
    assert "You MAY reply" in prompt


def test_prompt_forbids_questions_when_forced():
    prompt = build_prompt(AgentInput(description="x", allow_questions=False))
    assert "Asking questions is NOT allowed" in prompt
