"""UI tests for P2: drive the real Streamlit script with the LLM mocked."""

from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from core import artefact_store, requirements_store
from core.orchestrator import Orchestrator, Phase, PhaseStatus
from se_agents.requirements_agent import RequirementsReply
from tests.conftest import design_reply, spec_reply

APP = str(Path(__file__).resolve().parent.parent / "app" / "main.py")


@pytest.fixture
def project_dir(tmp_path, monkeypatch, fake_llm):
    monkeypatch.setenv("WORKSPACE_DIR", str(tmp_path / "ws"))
    d = artefact_store.create_project("demo")
    requirements_store.commit_spec(d, RequirementsReply.model_validate(spec_reply()), "agent")
    Orchestrator(d).approve(Phase.P1)
    return d


@pytest.fixture
def app(project_dir):
    return AppTest.from_file(APP, default_timeout=30).run()


def button(at: AppTest, label: str):
    return next(b for b in at.button if b.label == label)


def test_generate_design_and_approve_p2(app, fake_llm, project_dir):
    assert not app.exception
    assert any("Chat · P2" in s.value for s in app.subheader)
    approve = [b for b in app.button if b.label.startswith("Approve P2")]
    assert approve and all(b.disabled for b in approve)

    fake_llm.script(design_reply())
    button(app, "Generate design").click().run()
    assert not app.exception
    assert any("Design revision 1 written" in s.value for s in app.success)
    assert any("UC-01" in str(df.value) for df in app.dataframe)

    next(b for b in app.button if b.key == "approve_design_tab").click().run()
    assert not app.exception
    assert Orchestrator(project_dir).status(Phase.P2) is PhaseStatus.APPROVED
    assert any("Chat · P3" in s.value for s in app.subheader)   # refinement starts


def test_guidance_in_chat_starts_generation(app, fake_llm):
    fake_llm.script(design_reply())
    app.chat_input[0].set_value("Use FastAPI").run()
    assert not app.exception
    assert "Use FastAPI" in fake_llm.prompts[0]


def test_invalid_diagram_edit_shows_error(app, fake_llm):
    fake_llm.script(design_reply())
    button(app, "Generate design").click().run()

    editor = next(t for t in app.text_area if t.label.endswith(".mmd"))
    editor.input("flowchart LR\n A[Save (draft)]").run()
    button(app, "Save diagram").click().run()
    assert not app.exception
    assert any("Not saved" in e.value and "unquoted bracket" in e.value for e in app.error)
