"""P4 code generation workflow tests with the LLM mocked."""

import httpx2 as httpx
import openai
import pytest

from core import code_flow as flow
from core import code_store, design_flow, requirements_store
from core.orchestrator import Orchestrator, Phase, PhaseError, PhaseStatus
from se_agents.code_agent import extract_code
from se_agents.requirements_agent import RequirementsReply
from tests.codegen_fixtures import FILES, all_file_replies, fenced, plan_reply
from tests.conftest import design_reply, spec_reply


@pytest.fixture
def refined(project, fake_llm):
    """P1-P3 approved (P3 with an empty review), so P4 is the current phase."""
    requirements_store.commit_spec(project, RequirementsReply.model_validate(spec_reply()), "agent")
    orch = Orchestrator(project)
    orch.approve(Phase.P1)
    fake_llm.script(design_reply())
    design_flow.generate_design(project)
    Orchestrator(project).approve(Phase.P2)
    (project / "design" / "review.json").write_text(
        '{"design_revision": 1, "created_at": "x", "assessment": "ok", "suggestions": []}')
    Orchestrator(project).approve(Phase.P3)
    return project


def api_error(status: int) -> openai.APIStatusError:
    req = httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions")
    return openai.APIStatusError("err", response=httpx.Response(status, request=req), body=None)


def test_plan_requires_approved_p3(project, fake_llm):
    with pytest.raises(ValueError, match="Approve the design refinement"):
        flow.create_plan(project)


def test_plan_is_saved_with_support_files(refined, fake_llm):
    fake_llm.script(plan_reply())
    result = flow.create_plan(refined, "Use Flask")
    doc = result.codegen
    assert doc.plan.package == "todo_app" and len(doc.files) == 6
    assert doc.pending()[0] == "todo_app/domain/task.py"
    assert doc.pending().index("todo_app/services/task_service.py") > \
        doc.pending().index("todo_app/persistence/task_repository.py")
    src = refined / "src"
    assert (src / "requirements.txt").read_text() == "flask>=3.0,<4\n"
    for init in ("todo_app/__init__.py", "todo_app/domain/__init__.py",
                 "todo_app/services/__init__.py", "todo_app/persistence/__init__.py"):
        assert (src / init).exists(), init
    assert not (src / "todo_app/static/__init__.py").exists()
    assert flow.p4_state(refined) is flow.P4State.GENERATING
    assert "Use Flask" in fake_llm.prompts[-1]


def test_plan_must_place_every_class_exactly_once(refined, fake_llm):
    bad = plan_reply()
    bad["files"][2]["classes"] = []                    # TaskService missing
    bad["files"][3]["classes"] = ["Task"]              # Task twice
    fake_llm.script(bad, plan_reply())
    flow.create_plan(refined)
    repair = fake_llm.prompts[-1]
    assert "classes not assigned to any file: TaskService" in repair
    assert "classes assigned to more than one file: Task" in repair


def test_plan_rejects_unsafe_paths_cycles_and_missing_framework(refined, fake_llm):
    bad = plan_reply(dependencies=["requests"])
    bad["files"][0]["path"] = "../evil.py"
    bad["files"][1]["depends_on"].append("todo_app/services/task_service.py")   # cycle
    fake_llm.script(bad, plan_reply())
    flow.create_plan(refined)
    repair = fake_llm.prompts[-1]
    assert "invalid path '../evil.py'" in repair
    assert "cycle" in repair and "dependencies must include flask" in repair


def test_generate_all_files_in_dependency_order(refined, fake_llm):
    fake_llm.script(plan_reply())
    flow.create_plan(refined)
    fake_llm.script(*all_file_replies())
    labels: list[str] = []
    result = flow.generate_pending(refined, progress=labels.append)

    assert len(result.generated) == 6 and result.codegen.complete
    assert result.codegen.problems == []
    assert (refined / "src/todo_app/domain/task.py").read_text() == FILES["todo_app/domain/task.py"]
    assert labels[0] == "Generating file 1/6: todo_app/domain/task.py"
    service_prompt = next(p for p in fake_llm.prompts
                          if "Write the complete file `todo_app/services/task_service.py`" in p)
    assert "### todo_app/persistence/task_repository.py" in service_prompt
    assert "def save(self, task: Task) -> Task: ..." in service_prompt     # interface, not body
    assert "self._tasks[task.id] = task" not in service_prompt
    assert flow.p4_state(refined) is flow.P4State.COMPLETE
    Orchestrator(refined).approve(Phase.P4)


def test_invalid_file_gets_one_repair_then_error_keeps_progress(refined, fake_llm):
    fake_llm.script(plan_reply())
    flow.create_plan(refined)
    broken = fenced("todo_app/static/index.html", "<p>no html element</p>\n")
    fake_llm.script(fenced("todo_app/domain/task.py"), broken, broken)
    with pytest.raises(flow.LLMError if hasattr(flow, "LLMError") else Exception, match="index.html"):
        flow.generate_pending(refined)
    doc = code_store.load_document(refined)
    assert doc.state("todo_app/domain/task.py").status == "generated"
    assert doc.state("todo_app/static/index.html").status == "pending"
    assert "It has these problems: the HTML file has no <html> element" in fake_llm.prompts[-1]

    fake_llm.script(*all_file_replies()[1:])     # continue where it stopped
    assert len(flow.generate_pending(refined).generated) == 5


def test_budget_error_stops_loop_and_limit_generates_one(refined, fake_llm):
    fake_llm.script(plan_reply())
    flow.create_plan(refined)
    fake_llm.script(fenced("todo_app/domain/task.py"))
    assert flow.generate_pending(refined, limit=1).generated == ["todo_app/domain/task.py"]
    fake_llm.script(api_error(402))
    with pytest.raises(Exception, match="budget"):
        flow.generate_pending(refined)
    assert len(code_store.load_document(refined).pending()) == 5


def test_p4_gate_blocks_pending_files_and_problems(refined, fake_llm):
    fake_llm.script(plan_reply())
    flow.create_plan(refined)
    assert "6 planned file(s) not generated yet" in Orchestrator(refined).blockers(Phase.P4)
    fake_llm.script(*all_file_replies())
    flow.generate_pending(refined)

    bad_import = FILES["todo_app/app.py"].replace("import TaskService", "import Nope")
    with pytest.raises(flow.CodeEditError):
        flow.save_file_edit(refined, "todo_app/domain/task.py", "class X(:\n")
    flow.save_file_edit(refined, "todo_app/app.py", bad_import)
    with pytest.raises(PhaseError, match="1 static check problem"):
        Orchestrator(refined).approve(Phase.P4)


def test_regenerate_file_with_feedback_reopens_p4(refined, fake_llm):
    fake_llm.script(plan_reply())
    flow.create_plan(refined)
    fake_llm.script(*all_file_replies())
    flow.generate_pending(refined)
    Orchestrator(refined).approve(Phase.P4)

    new = FILES["todo_app/app.py"] + "\n# REQ-003\n"
    fake_llm.script(fenced("todo_app/app.py", new))
    result = flow.regenerate_file(refined, "todo_app/app.py", "Mention REQ-003")
    assert result.reopened
    assert Orchestrator(refined).status(Phase.P4) is PhaseStatus.DRAFT
    prompt = fake_llm.prompts[-1]
    assert "## Current content of todo_app/app.py" in prompt and "Mention REQ-003" in prompt
    assert flow.p4_state(refined) is flow.P4State.COMPLETE    # file feedback is not a re-plan


def test_replan_keeps_unchanged_files_and_deletes_removed(refined, fake_llm):
    fake_llm.script(plan_reply())
    flow.create_plan(refined)
    fake_llm.script(*all_file_replies())
    flow.generate_pending(refined)

    smaller = plan_reply()
    smaller["files"] = [f for f in smaller["files"] if f["path"] != "todo_app/static/index.html"]
    smaller["files"][3]["purpose"] = "App factory with config."
    fake_llm.script(smaller)
    doc = flow.replan_with_feedback(refined, "No HTML page").codegen
    assert len(doc.files) == 5 and doc.pending() == []
    assert not (refined / "src/todo_app/static/index.html").exists()


def test_extract_code_prefers_language_then_largest_block():
    reply = "Intro\n```bash\npip install flask\n```\nCode:\n```python\nx = 1\n```\n"
    assert extract_code(reply, "python") == "x = 1\n"          # expected language wins
    assert extract_code("```\na\n```\n```\nlonger\n```") == "longer\n"
    assert extract_code("x = 1") == "x = 1\n"


def test_zip_contains_sources(refined, fake_llm):
    import io
    import zipfile
    fake_llm.script(plan_reply(), *all_file_replies())
    flow.create_plan(refined)
    flow.generate_pending(refined)
    names = zipfile.ZipFile(io.BytesIO(code_store.zip_sources(refined))).namelist()
    assert "src/todo_app/domain/task.py" in names and "src/requirements.txt" in names
