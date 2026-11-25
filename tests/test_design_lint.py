"""Deterministic design checks used by the P3 review."""

from tests.conftest import CLASS_DIAGRAM, SEQUENCE_DIAGRAM
from tools.design_lint import lint_design, method_names, parse_sequence

TRACED = {"Task": ["REQ-001"], "TaskService": ["REQ-001"], "TaskRepository": ["NFR-001"]}


def diagrams(cls=CLASS_DIAGRAM, seq=SEQUENCE_DIAGRAM):
    return {"class": cls, "sequence": seq}


def test_consistent_design_has_no_findings():
    assert lint_design(diagrams(), TRACED) == []


def test_parse_sequence_resolves_aliases_and_ignores_replies():
    seq = parse_sequence(SEQUENCE_DIAGRAM)
    assert seq.participants["S"] == "TaskService" and "User" in seq.actors
    assert ("User", "S", "create_task") in seq.calls
    assert not any(target == "User" for _, target, _ in seq.calls)   # dashed replies skipped


def test_method_names_strip_visibility_and_types():
    assert method_names(["+create_task(title: str) Task", "-_load() None", "+int id"]) == {
        "create_task", "_load"}


def test_call_to_undeclared_method_is_high_severity():
    seq = SEQUENCE_DIAGRAM.replace("S->>R: save(task)", "S->>R: persist(task)")
    findings = lint_design(diagrams(seq=seq), TRACED)
    assert [(f.severity, f.title) for f in findings] == [
        ("high", "TaskRepository.persist() is called but not declared")]


def test_unknown_participant_isolated_and_untraced_classes():
    seq = SEQUENCE_DIAGRAM.replace("participant R as TaskRepository", "participant R as Storage")
    cls = CLASS_DIAGRAM + "  class AuditLog {\n    +str entry\n  }\n"
    titles = [f.title for f in lint_design(diagrams(cls, seq), TRACED)]
    assert "Sequence participant Storage is not a class" in titles
    assert "AuditLog is isolated" in titles
    assert "AuditLog is not traced to a requirement" in titles


def test_broken_class_diagram_yields_no_findings():
    assert lint_design(diagrams(cls="classDiagram\n class A {\n"), TRACED) == []
