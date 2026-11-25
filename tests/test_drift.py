"""Drift detection between class diagram and code, and the deterministic diagram update."""

from tests.codegen_fixtures import FILES
from tests.conftest import CLASS_DIAGRAM
from tools.diagram_render import check_mermaid, parse_class_diagram
from tools.drift import apply_to_diagram, detect_drift

PY = {p: c for p, c in FILES.items() if p.endswith(".py")}


def labels(findings):
    return {f.label for f in findings}


def test_fixture_code_and_diagram_drift_as_expected():
    found = labels(detect_drift(CLASS_DIAGRAM, PY, set()))
    # the diagram has methods the fixture code lacks, and vice versa
    assert "method TaskService.complete_task is in the class diagram but not in the code" in found
    assert "attribute TaskService.repo is in the code but not in the class diagram" in found
    assert "attribute TaskRepository.db_path is in the code but not in the class diagram" in found


def test_frontend_classes_and_private_members_are_ignored():
    code = dict(PY)
    code["todo_app/domain/task.py"] += "\n    def _helper(self):\n        pass\n"
    found = detect_drift(CLASS_DIAGRAM, code, {"TaskService", "TaskRepository"})
    assert all(f.class_name == "Task" for f in found)
    assert not any(f.member == "_helper" for f in found)


def test_extra_class_and_property_detection():
    code = dict(PY)
    code["todo_app/domain/task.py"] += '''

class Tag:
    """A label."""
    def rename(self, name: str) -> None:
        self.name = name
'''
    found = detect_drift(CLASS_DIAGRAM, code, set())
    extra = next(f for f in found if f.element == "class")
    assert (extra.kind, extra.class_name, extra.detail) == ("extra_in_code", "Tag", "rename")


def test_apply_to_diagram_removes_all_findings_and_stays_valid():
    findings = detect_drift(CLASS_DIAGRAM, PY, set())
    updated = apply_to_diagram(CLASS_DIAGRAM, findings)
    assert check_mermaid("class", updated) == []
    assert detect_drift(updated, PY, set()) == []
    svc = parse_class_diagram(updated).classes["TaskService"]
    assert "+create_task(title: str) Task" in svc.methods
    assert not any("complete_task" in m for m in svc.methods)


def test_apply_to_diagram_adds_and_removes_classes():
    code = {k: v for k, v in PY.items() if k != "todo_app/persistence/task_repository.py"}
    code["todo_app/domain/tag.py"] = "class Tag:\n    def rename(self, name: str) -> None:\n        pass\n"
    findings = detect_drift(CLASS_DIAGRAM, code, set())
    updated = apply_to_diagram(CLASS_DIAGRAM, findings)
    classes = parse_class_diagram(updated).classes
    assert "TaskRepository" not in classes and "Tag" in classes
    assert "TaskRepository" not in updated            # relations removed too
    assert detect_drift(updated, code, set()) == []
