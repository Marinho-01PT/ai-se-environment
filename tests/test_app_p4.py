"""UI tests for P4: plan, generate, view/edit, approve (LLM mocked)."""

from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from core import artefact_store, design_flow, requirements_store
from core.orchestrator import Orchestrator, Phase, PhaseStatus
from se_agents.requirements_agent import RequirementsReply
from tests.codegen_fixtures import all_file_replies, plan_reply
from tests.conftest import design_reply, spec_reply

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
    (d / "design" / "review.json").write_text(
        '{"design_revision": 1, "created_at": "x", "assessment": "ok", "suggestions": []}')
    Orchestrator(d).approve(Phase.P3)
    return d


def button(at: AppTest, label: str):
    return next(b for b in at.button if b.label == label)


def test_plan_generate_edit_and_approve(project_dir, fake_llm):
    app = AppTest.from_file(APP, default_timeout=30).run()
    assert not app.exception
    assert any("Chat · P4" in s.value for s in app.subheader)

    fake_llm.script(plan_reply())
    button(app, "Plan the code").click().run()
    assert not app.exception
    assert any("Code plan written: 6 files" in s.value for s in app.success)
    assert any("todo_app/domain/task.py" in df.value.to_string() for df in app.dataframe)

    fake_llm.script(*all_file_replies())
    next(b for b in app.button if b.key == "gen_all").click().run()
    assert not app.exception
    assert any("Generated 6 file(s); 0 pending" in s.value for s in app.success)
    assert any("Static check: no problems" in s.value for s in app.success)

    editor = next(t for t in app.text_area if t.label.startswith("src/"))
    editor.input("class Broken(:\n").run()
    button(app, "Save file").click().run()
    assert not app.exception
    assert any("Not saved" in e.value for e in app.error)

    next(b for b in app.button if b.key == "approve_code_tab").click().run()
    assert not app.exception
    assert Orchestrator(project_dir).status(Phase.P4) is PhaseStatus.APPROVED
