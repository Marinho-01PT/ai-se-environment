"""P6 workflow tests: LLM mocked; start check stubbed except where stated; P5 tests real."""

import sys
from pathlib import Path

import pytest

from core import code_store, deploy_flow as flow
from core import test_flow
from core.orchestrator import Orchestrator, Phase, PhaseError, PhaseStatus
from tests.codegen_fixtures import FILES, fenced
from tests.test_test_flow import coded, write_all_tests  # noqa: F401  (fixture)
from tools import docker_tools
from tools.docker_tools import SmokeResult

REAL_START_CHECK = docker_tools.local_start_check


def deploy_reply(**overrides) -> dict:
    reply = {
        "port": 8000,
        "start_command": ["python", "-m", "todo_app", "--host", "0.0.0.0", "--port", "8000"],
        "env": [{"name": "TODO_DB_PATH", "value": "/data/todo.db", "purpose": "Database file."}],
        "data_dir": "/data", "healthcheck_path": "/", "local_only": True,
        "local_only_reason": "Assumption: single user, local storage.",
    }
    reply.update(overrides)
    return reply


@pytest.fixture
def tested(coded, fake_llm, monkeypatch):
    """P1-P5 approved (green P5 run); the start check is stubbed to pass."""
    write_all_tests(coded, fake_llm)
    test_flow.run_tests(coded)
    Orchestrator(coded).approve(Phase.P5)
    monkeypatch.setattr(flow, "venv_python", lambda _: Path(sys.executable))
    monkeypatch.setattr(docker_tools, "local_start_check",
                        lambda *a, **k: SmokeResult(True, "done", "started, GET / answered 200.", 200))
    return coded


def test_config_requires_approved_tests(coded, fake_llm):
    with pytest.raises(ValueError, match="Approve the tests"):
        flow.create_config(coded)


def test_config_renders_files_and_runs_start_check(tested, fake_llm):
    fake_llm.script(deploy_reply())
    doc = flow.create_config(tested, "Use port 8000").deploy
    assert doc.problems == [] and doc.start_check.ok
    assert (tested / "deploy/Dockerfile").exists() and (tested / "deploy/docker-compose.yml").exists()
    assert (tested / ".dockerignore").exists() and (tested / "deploy/README.md").exists()
    prompt = fake_llm.prompts[-1]
    assert "## Entrypoint source (todo_app/__main__.py)" in prompt and "Use port 8000" in prompt
    assert Orchestrator(tested).blockers(Phase.P6) == []
    Orchestrator(tested).approve(Phase.P6)


def test_invalid_config_is_repaired(tested, fake_llm):
    bad = deploy_reply(start_command=["python", "-m", "todo_app", "--port", "8000"])
    fake_llm.script(bad, deploy_reply())
    flow.create_config(tested)
    assert "must listen on 0.0.0.0" in fake_llm.prompts[-1]


def test_gate_needs_a_current_passed_start_check(tested, fake_llm, monkeypatch):
    monkeypatch.setattr(docker_tools, "local_start_check",
                        lambda *a, **k: SmokeResult(False, "start", "crashed", logs="Traceback"))
    fake_llm.script(deploy_reply())
    flow.create_config(tested)
    assert "no passed start check of the current files" in Orchestrator(tested).blockers(Phase.P6)

    monkeypatch.setattr(docker_tools, "local_start_check",
                        lambda *a, **k: SmokeResult(True, "done", "ok", 200))
    flow.run_start_check(tested)
    assert Orchestrator(tested).blockers(Phase.P6) == []
    (tested / "src/todo_app/app.py").write_text(FILES["todo_app/app.py"] + "\n# change\n")
    blockers = Orchestrator(tested).blockers(Phase.P6)
    assert "no passed start check of the current files" in blockers
    assert any(b.startswith("tests: code or tests changed") for b in blockers)


def test_fix_for_deployment_changes_code_reruns_tests_and_start_check(tested, fake_llm, monkeypatch):
    results = iter([SmokeResult(False, "start", "exited", logs='File "src/todo_app/app.py", line 3\nValueError'),
                    SmokeResult(True, "done", "started", 200)])
    monkeypatch.setattr(docker_tools, "local_start_check", lambda *a, **k: next(results))
    fake_llm.script(deploy_reply())
    flow.create_config(tested)

    plan = {"analysis": "app.py rejects 0.0.0.0.", "fixes": [{
        "path": "todo_app/app.py", "target": "code", "reason": "Container must bind 0.0.0.0.",
        "instructions": "Allow any host."}]}
    fixed = FILES["todo_app/app.py"] + "\n# allows 0.0.0.0\n"
    fake_llm.script(plan, fenced("todo_app/app.py", fixed))
    doc = flow.fix_for_deployment(tested).deploy

    fix_prompt = fake_llm.prompts[-2]
    assert "## src/todo_app/app.py" in fix_prompt and "ValueError" in fix_prompt
    assert (tested / "src/todo_app/app.py").read_text() == fixed
    assert doc.fixes[-1]["tests"] == "4 passed" and doc.start_check.ok
    assert code_store.load_document(tested).state("todo_app/app.py").status == "edited"
    assert Orchestrator(tested).status(Phase.P5) is PhaseStatus.APPROVED
    assert Orchestrator(tested).blockers(Phase.P6) == []


def test_real_start_check_fails_for_an_app_that_does_not_serve(tested, fake_llm, monkeypatch):
    # the real start check: the fixture app only builds a service object and never serves
    monkeypatch.setattr(docker_tools, "local_start_check", REAL_START_CHECK)
    fake_llm.script(deploy_reply())
    doc = flow.create_config(tested).deploy
    assert not doc.start_check.ok


def test_manual_edit_is_checked(tested, fake_llm):
    fake_llm.script(deploy_reply())
    flow.create_config(tested)
    compose = (tested / "deploy/docker-compose.yml").read_text()
    with pytest.raises(flow.DeployEditError, match="publish the port"):
        flow.save_file_edit(tested, "deploy/docker-compose.yml",
                            compose.replace('"127.0.0.1:8000:8000"', '"8000:8000"'))
    flow.save_file_edit(tested, "deploy/docker-compose.yml", compose.replace("unless-stopped", "always"))
    assert flow.load_document(tested).edited == ["deploy/docker-compose.yml"]


def test_failed_smoke_test_of_current_files_blocks(tested, fake_llm, monkeypatch):
    fake_llm.script(deploy_reply())
    flow.create_config(tested)
    monkeypatch.setattr(docker_tools, "build_and_smoke",
                        lambda *a, **k: SmokeResult(False, "build", "docker build failed."))
    flow.run_smoke_test(tested)
    with pytest.raises(PhaseError, match="smoke test of the current files failed"):
        Orchestrator(tested).approve(Phase.P6)
    monkeypatch.setattr(docker_tools, "build_and_smoke",
                        lambda *a, **k: SmokeResult(False, "docker", "Docker is not running."))
    flow.run_smoke_test(tested)                 # Docker missing does not block
    Orchestrator(tested).approve(Phase.P6)


def cli_reply(**overrides) -> dict:
    reply = {
        "kind": "cli", "port": None, "start_command": ["python", "-m", "todo_app"],
        "env": [{"name": "TODO_DB_PATH", "value": "/data/todo.db", "purpose": "Database file."}],
        "data_dir": "/data", "smoke_commands": [["add", "smoke test"], ["list"]],
        "smoke_expect": "smoke test",
    }
    reply.update(overrides)
    return reply


def test_cli_app_gets_a_cli_configuration(tested, fake_llm):
    main = tested / "src/todo_app/__main__.py"
    main.write_text(main.read_text().replace("from http.server import HTTPServer", "import argparse"))
    fake_llm.script(deploy_reply(), cli_reply())      # "web" is rejected: no HTTP server in the code
    doc = flow.create_config(tested).deploy
    assert "no: no module imports a web server" in fake_llm.prompts[-2]
    assert 'use kind "cli"' in fake_llm.prompts[-1]               # the repair round
    assert doc.config.kind == "cli" and doc.config.port is None and doc.problems == []
    dockerfile = (tested / "deploy/Dockerfile").read_text()
    assert 'ENTRYPOINT ["python", "-m", "todo_app"]' in dockerfile and "EXPOSE" not in dockerfile
    message = [m for m in flow._p6_messages(tested) if m.kind == "deploy"][-1]
    assert "command-line tool" in message.text and "`add smoke test`" in message.text
    assert message.payload == {"kind": "cli", "port": None}
    test_flow.run_tests(tested)                       # __main__.py changed above
    flow.run_start_check(tested)
    Orchestrator(tested).approve(Phase.P6)


def test_web_prompt_names_the_server_import(tested, fake_llm):
    fake_llm.script(deploy_reply())
    doc = flow.create_config(tested).deploy
    assert "yes: imports http.server" in fake_llm.prompts[-1] and doc.config.kind == "web"
