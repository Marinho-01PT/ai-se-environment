"""P7 workflow tests: change requests through every artefact, drift resolution, gate."""

import pytest

from core import code_store, deploy_flow, design_store, requirements_store, test_store, traceability
from core import maintenance_flow as flow
from core.orchestrator import Orchestrator, Phase, PhaseError, PhaseStatus
from tests.codegen_fixtures import FILES, fenced
from tests.conftest import BASE_FRS, design_reply, fr, spec_reply
from tests.test_deploy_flow import deploy_reply, tested  # noqa: F401  (fixtures)
from tests.test_test_flow import ACCEPTANCE_PY, coded, py  # noqa: F401  (fixtures)

COLOUR_TASK = FILES["todo_app/domain/task.py"].replace(
    "    done: bool = False\n", '    done: bool = False\n    colour: str = "blue"  # REQ-004\n')
COLOUR_TESTS = ACCEPTANCE_PY + '''

def test_task_has_default_colour(service):
    """REQ-004: a new task is blue by default."""
    assert service.create_task("Milk").colour == "blue"
'''


def impact_reply(**overrides) -> dict:
    reply = {
        "summary": "Tasks get a colour, default blue.",
        "requirement_changes": [{"action": "add", "description": "Each task has a colour, default blue."}],
        "design_changes": "Add attribute colour: str to Task.",
        "affected_classes": ["Task"],
        "code_files": [{"path": "todo_app/domain/task.py", "reason": "Task stores the colour.",
                        "instructions": "Add colour: str = 'blue'."}],
        "test_files": [{"path": "tests/test_tasks.py", "reason": "Cover the new requirement.",
                        "instructions": "Test the default colour."}],
        "risks": ["Existing tasks have no colour."],
    }
    reply.update(overrides)
    return reply


def colour_design() -> dict:
    reply = design_reply()
    reply["use_cases"].append({"id": "UC-04", "name": "Colour task", "actors": ["User"],
                               "req_ids": ["REQ-004"]})
    reply["use_case_diagram"] = reply["use_case_diagram"].replace(
        "  end\n", '    UC04(["UC-04 Colour task"])\n  end\n  User --> UC04\n')
    return reply


def colour_spec() -> dict:
    return spec_reply(functional=BASE_FRS + [fr(None, "Task colour", "The system shall store a colour per task.")])


@pytest.fixture
def deployed(tested, fake_llm):
    """P1-P6 approved: P7 is the current phase."""
    fake_llm.script(deploy_reply())
    deploy_flow.create_config(tested)
    Orchestrator(tested).approve(Phase.P6)
    return tested


def test_change_requires_approved_deployment(tested, fake_llm):
    with pytest.raises(ValueError, match="Approve the deployment"):
        flow.analyse_change(tested, "Tasks get a colour")


def test_impact_analysis_is_checked_against_the_project(deployed, fake_llm):
    bad = impact_reply(code_files=[{"path": "todo_app/new.py", "reason": "r", "instructions": "i"}],
                       requirement_changes=[{"action": "modify", "description": "x"}], test_files=[])
    fake_llm.script(bad, impact_reply())
    cr = flow.analyse_change(deployed, "Tasks get a colour").change
    repair = fake_llm.prompts[-1]
    assert "'modify' changes need the id" in repair
    assert "unknown code files ['todo_app/new.py']" in repair
    assert "name at least one test file" in repair
    assert cr.id == "CR-001" and cr.status == "analysed"
    assert "## Traceability matrix" in fake_llm.prompts[-2]
    assert (deployed / "traceability.json").exists()
    assert "change requests not finished: CR-001" in Orchestrator(deployed).blockers(Phase.P7)


def test_apply_change_updates_every_artefact_and_verifies(deployed, fake_llm):
    fake_llm.script(impact_reply())
    cr = flow.analyse_change(deployed, "Tasks get a colour").change
    fake_llm.script(colour_spec(), colour_design(), fenced("todo_app/domain/task.py", COLOUR_TASK),
                    py(COLOUR_TESTS))
    cr = flow.apply_change(deployed, cr.id).change

    assert cr.status == "applied", [s.detail for s in cr.steps]
    assert [s.status for s in cr.steps] == ["done"] * 5
    assert cr.new_req_ids == ["REQ-004"]
    assert requirements_store.load_document(deployed).revision == 2
    assert design_store.load_document(deployed).requirements_revision == 2
    assert (deployed / "src/todo_app/domain/task.py").read_text() == COLOUR_TASK
    assert "REQ-004" in test_store.load_document(deployed).plan.file("tests/test_tasks.py").req_ids
    assert test_store.load_document(deployed).last_run.passed == 5
    assert "Change request CR-001" in fake_llm.prompts[-1]          # test file prompt
    for phase in (Phase.P1, Phase.P2, Phase.P4, Phase.P5, Phase.P6):
        assert Orchestrator(deployed).status(phase) is PhaseStatus.APPROVED
    rows = {r.req_id: r for r in traceability.build_for_project(deployed)}
    assert "tests/test_tasks.py" in rows["REQ-004"].test_files
    assert "todo_app/domain/task.py" in rows["REQ-004"].code_files


def test_fix_loop_inside_p7_keeps_earlier_phases_approved(deployed, fake_llm):
    fake_llm.script(impact_reply())
    cr = flow.analyse_change(deployed, "Tasks get a colour").change
    wrong = COLOUR_TESTS.replace('== "blue"', '== "red"')
    triage = {"analysis": "The test expects red, the requirement says blue.", "fixes": [{
        "path": "tests/test_tasks.py", "target": "test", "reason": "REQ-004 default is blue.",
        "instructions": "Expect blue."}]}
    fake_llm.script(colour_spec(), colour_design(), fenced("todo_app/domain/task.py", COLOUR_TASK),
                    py(wrong), triage, py(COLOUR_TESTS))
    cr = flow.apply_change(deployed, cr.id).change
    assert cr.status == "applied", cr.result
    assert test_store.load_document(deployed).fix_rounds[-1].after == "5 passed"
    for phase in (Phase.P5, Phase.P6):
        assert Orchestrator(deployed).status(phase) is PhaseStatus.APPROVED


def test_failed_step_can_be_resumed(deployed, fake_llm):
    import httpx2 as httpx
    import openai
    fake_llm.script(impact_reply())
    cr = flow.analyse_change(deployed, "Tasks get a colour").change
    req = httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions")
    fake_llm.script(colour_spec(), openai.APIStatusError("x", response=httpx.Response(402, request=req), body=None))
    with pytest.raises(Exception, match="budget"):
        flow.apply_change(deployed, cr.id)
    cr = flow.load_document(deployed).change(cr.id)
    assert cr.status == "failed" and [s.status for s in cr.steps[:2]] == ["done", "failed"]

    fake_llm.script(colour_design(), fenced("todo_app/domain/task.py", COLOUR_TASK), py(COLOUR_TESTS))
    cr = flow.apply_change(deployed, cr.id).change                # requirements step is skipped
    assert cr.status == "applied"
    assert requirements_store.load_document(deployed).revision == 2


def test_drift_resolution_and_gate(deployed, fake_llm):
    assert "missing maintenance.json" in Orchestrator(deployed).blockers(Phase.P7)[0]
    items = flow.run_drift_check(deployed).maintenance.drift
    assert items and all(i.resolution == "open" for i in items)
    assert any("without a decision" in b for b in Orchestrator(deployed).blockers(Phase.P7))

    flow.set_all_resolutions(deployed, "diagram")
    doc = flow.apply_drift(deployed).maintenance
    assert doc.drift == []                                         # no LLM call needed
    assert design_store.load_document(deployed).source == "edit"
    assert design_store.consistency_warnings(deployed, None) == []
    assert Orchestrator(deployed).blockers(Phase.P7) == []
    Orchestrator(deployed).approve(Phase.P7)
    assert Orchestrator(deployed).current_phase is None           # all seven phases approved


def test_drift_fix_code_calls_the_code_agent_and_reruns_tests(deployed, fake_llm):
    doc = flow.run_drift_check(deployed).maintenance
    target = next(d for d in doc.drift if d.member == "complete_task")
    for d in doc.drift:
        flow.set_resolution(deployed, d.id, "code" if d.id == target.id else "ignore")
    service = FILES["todo_app/services/task_service.py"] + '''
    def complete_task(self, task_id: int):
        """REQ-002"""
        return None
'''
    fake_llm.script(fenced("todo_app/services/task_service.py", service))
    doc = flow.apply_drift(deployed).maintenance
    assert "Implement method TaskService.complete_task" in fake_llm.prompts[-1]
    assert not any(d.member == "complete_task" for d in doc.drift)
    assert all(d.resolution == "ignore" for d in doc.drift)        # ignore decisions survive
    assert test_store.load_document(deployed).last_run.label == "drift fix"


def test_new_change_request_reopens_approved_p7(deployed, fake_llm):
    flow.run_drift_check(deployed)
    flow.set_all_resolutions(deployed, "diagram")
    flow.apply_drift(deployed)
    Orchestrator(deployed).approve(Phase.P7)
    fake_llm.script(impact_reply())
    result = flow.analyse_change(deployed, "Tasks get a colour")
    assert result.reopened and Orchestrator(deployed).status(Phase.P7) is PhaseStatus.DRAFT
    flow.discard_change(deployed, result.change.id)
    assert flow.load_document(deployed).change("CR-001").status == "discarded"
    with pytest.raises(PhaseError):
        Orchestrator(deployed).approve(Phase.P2)                  # only the current phase


def test_code_store_tracks_p7_edits(deployed, fake_llm):
    fake_llm.script(impact_reply())
    cr = flow.analyse_change(deployed, "Tasks get a colour").change
    fake_llm.script(colour_spec(), colour_design(), fenced("todo_app/domain/task.py", COLOUR_TASK),
                    py(COLOUR_TESTS))
    flow.apply_change(deployed, cr.id)
    codegen = code_store.load_document(deployed)
    assert codegen.state("todo_app/domain/task.py").status == "edited"
    assert codegen.design_revision == design_store.load_document(deployed).revision
