"""UI test for P7: change request, drift resolution, final approval (LLM mocked)."""

from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from core import deploy_flow
from core.orchestrator import Orchestrator, Phase
from tests.codegen_fixtures import fenced
from tests.test_deploy_flow import deploy_reply, tested  # noqa: F401  (fixtures)
from tests.test_maintenance_flow import COLOUR_TASK, COLOUR_TESTS, colour_design, colour_spec, impact_reply
from tests.test_test_flow import coded, py  # noqa: F401  (fixtures)
from tools import docker_tools

APP = str(Path(__file__).resolve().parent.parent / "app" / "main.py")


@pytest.fixture
def app_project(tested, fake_llm, monkeypatch, tmp_path):
    monkeypatch.setenv("WORKSPACE_DIR", str(tested.parent))
    monkeypatch.setattr(docker_tools, "docker_status", lambda: (False, "Docker is not running."))
    fake_llm.script(deploy_reply())
    deploy_flow.create_config(tested)
    Orchestrator(tested).approve(Phase.P6)
    return tested


def click_key(app: AppTest, key: str) -> AppTest:
    return next(b for b in app.button if b.key == key).click().run()


def test_change_request_drift_and_final_approval(app_project, fake_llm):
    app = AppTest.from_file(APP, default_timeout=60).run()
    assert not app.exception
    assert any("Chat · P7" in s.value for s in app.subheader)

    fake_llm.script(impact_reply())
    app.chat_input[0].set_value("Tasks get a colour").run()
    assert not app.exception
    assert any("CR-001 analysed" in s.value for s in app.success)

    fake_llm.script(colour_spec(), colour_design(), fenced("todo_app/domain/task.py", COLOUR_TASK),
                    py(COLOUR_TESTS))
    app = click_key(app, "apply::CR-001")
    assert not app.exception
    assert any("CR-001 applied" in s.value for s in app.success)

    app = click_key(app, "drift_tab")
    app = click_key(app, "drift_all_diagram")
    app = click_key(app, "drift_apply")
    assert not app.exception
    assert any("Class diagram and code agree" in s.value for s in app.success)

    app = click_key(app, "approve_maint_tab")
    assert not app.exception
    assert Orchestrator(app_project).current_phase is None
    assert any("All phases approved" in s.value for s in app.sidebar.success)
