"""UI tests for P3: review, decide, apply, approve (LLM mocked)."""

from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from core import artefact_store, design_flow, requirements_store
from core.orchestrator import Orchestrator, Phase, PhaseStatus
from se_agents.requirements_agent import RequirementsReply
from tests.conftest import design_reply, spec_reply
from tests.test_review_flow import review_reply

APP = str(Path(__file__).resolve().parent.parent / "app" / "main.py")


@pytest.fixture
def project_dir(tmp_path, monkeypatch, fake_llm):
    monkeypatch.setenv("WORKSPACE_DIR", str(tmp_path / "ws"))
    d = artefact_store.create_project("demo")
    requirements_store.commit_spec(d, RequirementsReply.model_validate(spec_reply()), "agent")
    Orchestrator(d).approve(Phase.P1)
    fake_llm.script(design_reply())
    design_flow.generate_design(d)
    Orchestrator(d).approve(Phase.P2)
    return d


def button(at: AppTest, label: str):
    return next(b for b in at.button if b.label == label)


def test_review_decide_apply_and_approve(project_dir, fake_llm):
    app = AppTest.from_file(APP, default_timeout=30).run()
    assert not app.exception
    assert any("Chat · P3" in s.value for s in app.subheader)

    fake_llm.script(review_reply(2))
    next(b for b in app.button if b.key == "review_chat").click().run()
    assert not app.exception
    assert any("Review written: 2 suggestion(s)" in s.value for s in app.success)
    assert next(b for b in app.button if b.key == "approve_review_tab").disabled

    decisions = [r for r in app.radio if r.key and r.key.startswith("decision::")]
    assert len(decisions) == 2
    decisions[0].set_value("accepted").run()
    decisions = [r for r in app.radio if r.key and r.key.startswith("decision::")]
    decisions[1].set_value("rejected").run()
    assert not app.exception

    fake_llm.script(design_reply(summary="Revised."))
    button(app, "Apply 1 accepted suggestion(s)").click().run()
    assert not app.exception
    assert any("Design revision 2 written" in s.value for s in app.success)
    assert any("Applied in design revision 2" in s.value for s in app.success)

    next(b for b in app.button if b.key == "approve_review_tab").click().run()
    assert not app.exception
    assert Orchestrator(project_dir).status(Phase.P3) is PhaseStatus.APPROVED
