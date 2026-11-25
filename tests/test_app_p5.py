"""UI test for P5: plan, write, run, auto-fix, approve (LLM mocked, pytest real)."""

import sys
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from core import artefact_store, code_flow, design_flow, requirements_store
from core import test_flow
from core.orchestrator import Orchestrator, Phase, PhaseStatus
from se_agents.requirements_agent import RequirementsReply
from tests.codegen_fixtures import all_file_replies, plan_reply
from tests.conftest import design_reply, spec_reply
from tests.test_test_flow import ACCEPTANCE_PY, CONFTEST_PY, UNIT_PY, py, test_plan_reply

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
    fake_llm.script(plan_reply(), *all_file_replies())
    code_flow.create_plan(d)
    code_flow.generate_pending(d)
    Orchestrator(d).approve(Phase.P4)
    monkeypatch.setattr(test_flow, "venv_ready", lambda *_: True)
    monkeypatch.setattr("tools.pytest_runner.venv_python", lambda _: sys.executable)
    return d


def click_key(app: AppTest, key: str) -> AppTest:
    return next(b for b in app.button if b.key == key).click().run()


def test_plan_write_run_fix_approve(project_dir, fake_llm):
    app = AppTest.from_file(APP, default_timeout=60).run()
    assert not app.exception
    assert any("Chat · P5" in s.value for s in app.subheader)

    fake_llm.script(test_plan_reply())
    app = click_key(app, "plan_tests_chat")
    assert any("Test plan: 3 files" in s.value for s in app.success)

    wrong = ACCEPTANCE_PY.replace('match="Title is required"', 'match="Nope"')
    fake_llm.script(py(CONFTEST_PY), py(UNIT_PY), py(wrong))
    app = click_key(app, "write_tests_chat")
    assert any("Wrote 3 test file(s)" in s.value for s in app.success)

    app = click_key(app, "run_tests_chat")
    assert not app.exception
    assert any("Test run: 3 passed, 1 failed" in w.value for w in app.warning)

    triage = {"analysis": "Wrong message in the test.", "fixes": [{
        "path": "tests/test_tasks.py", "target": "test", "reason": "r",
        "instructions": "Expect 'Title is required'."}]}
    fake_llm.script(triage, py(ACCEPTANCE_PY))
    app = click_key(app, "autofix_chat")
    assert not app.exception
    assert any("1 fix round(s): 3 passed, 1 failed → 4 passed" in s.value for s in app.success)

    app = click_key(app, "approve_tests_tab")
    assert not app.exception
    assert Orchestrator(project_dir).status(Phase.P5) is PhaseStatus.APPROVED
