"""UI test for P6: prepare deployment, fix the start, approve (LLM mocked)."""

import sys
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from core import artefact_store, code_flow, deploy_flow, design_flow, requirements_store, test_flow
from core.orchestrator import Orchestrator, Phase, PhaseStatus
from se_agents.requirements_agent import RequirementsReply
from tests.codegen_fixtures import FILES, all_file_replies, fenced, plan_reply
from tests.conftest import design_reply, spec_reply
from tests.test_deploy_flow import deploy_reply
from tests.test_test_flow import ACCEPTANCE_PY, CONFTEST_PY, UNIT_PY, py, test_plan_reply
from tools import docker_tools
from tools.docker_tools import SmokeResult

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
    monkeypatch.setattr(deploy_flow, "venv_python", lambda _: Path(sys.executable))
    # the script re-imports this name on every run, so patching the module is enough
    monkeypatch.setattr(docker_tools, "docker_status", lambda: (False, "Docker is not running."))
    fake_llm.script(test_plan_reply(), py(CONFTEST_PY), py(UNIT_PY), py(ACCEPTANCE_PY))
    test_flow.create_plan(d)
    test_flow.generate_pending(d)
    test_flow.run_tests(d)
    Orchestrator(d).approve(Phase.P5)
    return d


def click_key(app: AppTest, key: str) -> AppTest:
    return next(b for b in app.button if b.key == key).click().run()


def test_prepare_fix_and_approve(project_dir, fake_llm, monkeypatch):
    results = iter([SmokeResult(False, "start", "exited", logs="src/todo_app/app.py ValueError"),
                    SmokeResult(True, "done", "started, GET / answered 200.", 200)])
    monkeypatch.setattr(docker_tools, "local_start_check", lambda *a, **k: next(results))
    app = AppTest.from_file(APP, default_timeout=60).run()
    assert not app.exception
    assert any("Chat · P6" in s.value for s in app.subheader)

    fake_llm.script(deploy_reply())
    app = click_key(app, "deploy_cfg_chat")
    assert not app.exception
    assert any("Start check failed" in w.value for w in app.warning)
    assert {m.label: m.value for m in app.metric}["Kind"] == "Web service"

    fake_llm.script({"analysis": "Rejects 0.0.0.0.", "fixes": [{
        "path": "todo_app/app.py", "target": "code", "reason": "r", "instructions": "Allow it."}]},
        fenced("todo_app/app.py", FILES["todo_app/app.py"] + "\n# ok\n"))
    app = click_key(app, "deploy_fix_chat")
    assert not app.exception
    assert any("Start check passed" in s.value for s in app.success)

    app = click_key(app, "approve_deploy_tab")
    assert not app.exception
    assert Orchestrator(project_dir).status(Phase.P6) is PhaseStatus.APPROVED


def test_deployment_tab_shows_the_kind(project_dir, fake_llm, monkeypatch):
    from tests.test_deploy_flow import cli_reply
    monkeypatch.setattr(docker_tools, "local_start_check",
                        lambda *a, **k: SmokeResult(True, "done", "2 command(s) exited with 0."))
    main = project_dir / "src/todo_app/__main__.py"
    main.write_text(main.read_text().replace("from http.server import HTTPServer", "import argparse"))
    app = AppTest.from_file(APP, default_timeout=60).run()
    fake_llm.script(cli_reply())
    app = click_key(app, "deploy_cfg_chat")
    assert not app.exception
    metrics = {m.label: m.value for m in app.metric}
    assert metrics["Kind"] == "CLI tool" and metrics["Smoke commands"] == "2"
    assert "Port" not in metrics
    assert any("run --rm app <command>" in c.value for c in app.caption)
