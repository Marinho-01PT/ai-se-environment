"""P5 workflow tests: LLM mocked, pytest runs for real (in the tool's own interpreter)."""

import sys

import pytest

from core import code_flow, code_store, conversation, design_flow, requirements_store
from core import test_flow as flow
from core import test_store
from core.orchestrator import Orchestrator, Phase, PhaseError, PhaseStatus
from se_agents.requirements_agent import RequirementsReply
from tests.codegen_fixtures import FILES, all_file_replies, fenced, plan_reply
from tests.conftest import design_reply, spec_reply

CONFTEST_PY = '''import pytest
from todo_app.persistence.task_repository import TaskRepository
from todo_app.services.task_service import TaskService


@pytest.fixture
def service(tmp_path):
    return TaskService(TaskRepository(str(tmp_path / "t.db")))
'''

ACCEPTANCE_PY = '''import pytest


def test_create_task(service):
    """REQ-001: a task is created with its title."""
    assert service.create_task("Milk").title == "Milk"


def test_empty_title_rejected(service):
    """REQ-001: an empty title is rejected."""
    with pytest.raises(ValueError, match="Title is required"):
        service.create_task("")


def test_complete_and_delete(service):
    """REQ-002, REQ-003: complete a task, then delete it."""
    task = service.create_task("Milk")
    task.complete()
    assert task.done
    service.repo.delete(task.id)
'''

UNIT_PY = '''from todo_app.domain.task import Task


def test_complete_sets_done():
    """REQ-002: complete() marks the task as done."""
    task = Task(None, "x")
    task.complete()
    assert task.done is True
'''


def test_plan_reply(**overrides) -> dict:
    reply = {"files": [
        {"path": "tests/conftest.py", "kind": "fixtures", "purpose": "Service fixture.",
         "targets": ["todo_app/services/task_service.py"]},
        {"path": "tests/test_tasks.py", "kind": "acceptance", "purpose": "Task use cases.",
         "req_ids": ["REQ-001", "REQ-002", "REQ-003"], "use_cases": ["UC-01"],
         "targets": ["todo_app/services/task_service.py"]},
        {"path": "tests/test_task_unit.py", "kind": "unit", "purpose": "Task entity.",
         "req_ids": ["REQ-002"], "targets": ["todo_app/domain/task.py"]},
    ]}
    reply.update(overrides)
    return reply


test_plan_reply.__test__ = False


def py(content: str) -> str:
    return f"```python\n{content}```\n"


@pytest.fixture
def coded(project, fake_llm, monkeypatch):
    """P1-P4 approved with the fixture code; the venv is the tool's own interpreter."""
    requirements_store.commit_spec(project, RequirementsReply.model_validate(spec_reply()), "agent")
    Orchestrator(project).approve(Phase.P1)
    fake_llm.script(design_reply())
    design_flow.generate_design(project)
    Orchestrator(project).approve(Phase.P2)
    (project / "design" / "review.json").write_text(
        '{"design_revision": 1, "created_at": "x", "assessment": "ok", "suggestions": []}')
    Orchestrator(project).approve(Phase.P3)
    fake_llm.script(plan_reply(), *all_file_replies())
    code_flow.create_plan(project)
    code_flow.generate_pending(project)
    Orchestrator(project).approve(Phase.P4)
    monkeypatch.setattr(flow, "venv_ready", lambda *_: True)
    monkeypatch.setattr("tools.pytest_runner.venv_python", lambda _: sys.executable)
    return project


def write_all_tests(project, fake_llm, acceptance=ACCEPTANCE_PY):
    fake_llm.script(test_plan_reply())
    flow.create_plan(project)
    fake_llm.script(py(CONFTEST_PY), py(UNIT_PY), py(acceptance))   # conftest first, then sorted
    flow.generate_pending(project)


def test_plan_requires_approved_code(project, fake_llm):
    with pytest.raises(ValueError, match="Approve the code"):
        flow.create_plan(project)


def test_plan_must_cover_every_functional_requirement(coded, fake_llm):
    bad = test_plan_reply()
    bad["files"][1]["req_ids"] = ["REQ-001", "REQ-099"]
    bad["files"][2]["targets"] = ["todo_app/nowhere.py"]
    fake_llm.script(bad, test_plan_reply())
    doc = flow.create_plan(coded).testing
    repair = fake_llm.prompts[-1]
    assert "without an acceptance test file: REQ-002, REQ-003" in repair
    assert "tests/test_tasks.py->REQ-099" in repair and "todo_app/nowhere.py" in repair
    assert doc.pending()[0] == "tests/conftest.py"
    assert "## Interface of todo_app/app.py" in fake_llm.prompts[-2]


def test_test_files_are_checked_and_repaired(coded, fake_llm):
    fake_llm.script(test_plan_reply())
    flow.create_plan(coded)
    no_req = UNIT_PY.replace("REQ-002: ", "")
    bad_import = "from todo_app.services.task_service import Nope\n" + ACCEPTANCE_PY
    # order: conftest, test_task_unit.py (+ repair), test_tasks.py (+ repair)
    fake_llm.script(py(CONFTEST_PY), py(no_req), py(UNIT_PY), py(bad_import), py(ACCEPTANCE_PY))
    flow.generate_pending(coded)
    prompts = fake_llm.prompts
    assert "requirement ids not referenced in any test docstring: REQ-002" in prompts[-3]
    assert "todo_app.services.task_service does not define Nope" in prompts[-1]
    assert "## tests/conftest.py (fixtures to use)" in prompts[-1]
    assert (coded / "tests/test_task_unit.py").read_text() == UNIT_PY
    assert flow.p5_state(coded) is flow.P5State.READY_TO_RUN


def test_run_requires_environment(coded, fake_llm, monkeypatch):
    write_all_tests(coded, fake_llm)
    monkeypatch.setattr(flow, "venv_ready", lambda *_: False)
    with pytest.raises(ValueError, match="Set up the test environment"):
        flow.run_tests(coded)


def test_green_run_unlocks_gate_until_files_change(coded, fake_llm):
    write_all_tests(coded, fake_llm)
    assert "the tests have not been run yet" in Orchestrator(coded).blockers(Phase.P5)
    run = flow.run_tests(coded).testing.last_run
    assert (run.passed, run.failed, run.errors) == (4, 0, 0), run.output
    assert {c.nodeid for c in run.cases} >= {"tests/test_tasks.py::test_create_task"}
    assert flow.p5_state(coded) is flow.P5State.GREEN
    assert Orchestrator(coded).blockers(Phase.P5) == []

    (coded / "tests/test_task_unit.py").write_text(UNIT_PY + "\n# changed\n")
    assert "code or tests changed since the last run" in Orchestrator(coded).blockers(Phase.P5)[0]
    assert flow.p5_state(coded) is flow.P5State.READY_TO_RUN
    flow.run_tests(coded)
    Orchestrator(coded).approve(Phase.P5)


def test_auto_fix_repairs_a_wrong_test(coded, fake_llm):
    wrong = ACCEPTANCE_PY.replace('match="Title is required"', 'match="Title missing"')
    write_all_tests(coded, fake_llm, acceptance=wrong)
    assert flow.run_tests(coded).testing.last_run.failed == 1
    assert flow.p5_state(coded) is flow.P5State.FAILING

    triage = {"analysis": "The test expects a message the requirement does not define.",
              "fixes": [{"path": "tests/test_tasks.py", "target": "test",
                         "reason": "Spec says 'Title is required'.",
                         "instructions": "Expect the message 'Title is required'."}]}
    fake_llm.script(triage, py(ACCEPTANCE_PY))
    result = flow.auto_fix(coded)

    assert len(result.rounds) == 1 and result.rounds[0].after == "4 passed"
    assert result.testing.last_run.green and result.testing.state("tests/test_tasks.py").status == "fixed"
    triage_prompt = fake_llm.prompts[-2]
    assert "test_empty_title_rejected" in triage_prompt and "Title missing" in triage_prompt
    assert "## src/todo_app/services/task_service.py" in triage_prompt
    assert "Expect the message 'Title is required'." in fake_llm.prompts[-1]
    assert conversation.load(coded)[-1].kind == "fix"


def test_auto_fix_can_change_code_without_reopening_p4(coded, fake_llm):
    write_all_tests(coded, fake_llm)
    broken = FILES["todo_app/domain/task.py"].replace("self.done = True", "self.done = False")
    (coded / "src/todo_app/domain/task.py").write_text(broken)
    assert flow.run_tests(coded).testing.last_run.failed == 2

    triage = {"analysis": "complete() does not set done.",
              "fixes": [{"path": "todo_app/domain/task.py", "target": "code",
                         "reason": "REQ-002", "instructions": "Set done to True."}]}
    fake_llm.script(triage, fenced("todo_app/domain/task.py"))
    result = flow.auto_fix(coded)
    assert result.testing.last_run.green
    codegen = code_store.load_document(coded)
    assert codegen.state("todo_app/domain/task.py").status == "edited" and codegen.problems == []
    assert Orchestrator(coded).status(Phase.P4) is PhaseStatus.APPROVED


def test_auto_fix_stops_after_max_rounds(coded, fake_llm):
    wrong = ACCEPTANCE_PY.replace('match="Title is required"', 'match="Nope"')
    write_all_tests(coded, fake_llm, acceptance=wrong)
    triage = {"analysis": "Try again.", "fixes": [{
        "path": "tests/test_tasks.py", "target": "test", "reason": "r", "instructions": "i"}]}
    fake_llm.script(triage, py(wrong), triage, py(wrong))
    result = flow.auto_fix(coded, max_rounds=2)
    assert [r.round for r in result.rounds] == [1, 2]
    assert not result.testing.last_run.green
    with pytest.raises(PhaseError, match="not green"):
        Orchestrator(coded).approve(Phase.P5)


def test_triage_rejects_unknown_paths_and_wrong_targets(coded, fake_llm):
    wrong = ACCEPTANCE_PY.replace('match="Title is required"', 'match="Nope"')
    write_all_tests(coded, fake_llm, acceptance=wrong)
    bad = {"analysis": "x", "fixes": [
        {"path": "tests/test_tasks.py", "target": "code", "reason": "r", "instructions": "i"},
        {"path": "evil.py", "target": "code", "reason": "r", "instructions": "i"}]}
    good = {"analysis": "x", "fixes": [
        {"path": "tests/test_tasks.py", "target": "test", "reason": "r", "instructions": "i"}]}
    fake_llm.script(bad, good, py(ACCEPTANCE_PY))
    flow.auto_fix(coded, max_rounds=1)
    repair = next(p for p in fake_llm.prompts if "failed validation" in p)
    assert "target must be 'test'" in repair and "unknown files ['evil.py']" in repair


def test_saving_an_invalid_test_edit_is_rejected(coded, fake_llm):
    write_all_tests(coded, fake_llm)
    with pytest.raises(flow.TestEditError):
        flow.save_test_edit(coded, "tests/test_task_unit.py", "def test_x(:\n")
    flow.save_test_edit(coded, "tests/test_task_unit.py", UNIT_PY + "\n")
    assert test_store.load_document(coded).state("tests/test_task_unit.py").status == "edited"
