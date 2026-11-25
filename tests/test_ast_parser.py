"""Static analysis helpers for generated code."""

from tests.codegen_fixtures import FILES
from tools.ast_parser import (
    interface,
    internal_import_problems,
    module_name,
    parse_module,
    syntax_error,
)


def test_parse_module_extracts_classes_methods_attributes_and_req_refs():
    mod = parse_module(FILES["todo_app/persistence/task_repository.py"])
    repo = mod.classes["TaskRepository"]
    assert set(repo.methods) == {"__init__", "save", "delete"}
    assert repo.methods["save"] == "def save(self, task: Task) -> Task"
    assert repo.attributes == ["db_path", "_tasks"]
    assert mod.req_refs == {"NFR-001"}
    assert ("todo_app.domain.task", ["Task"], 0) in mod.imports


def test_syntax_error_reports_line():
    assert syntax_error("def x(:\n  pass\n").startswith("line 1:")
    assert syntax_error("x = 1\n") is None


def test_interface_is_a_compact_stub():
    stub = interface(FILES["todo_app/domain/task.py"])
    assert "class Task:" in stub and "def complete(self) -> None: ..." in stub
    assert "self.done = True" not in stub
    assert "title: str" in stub


def test_module_name():
    assert module_name("todo_app/domain/task.py") == "todo_app.domain.task"
    assert module_name("todo_app/__init__.py") == "todo_app"
    assert module_name("todo_app/static/app.js") is None


def test_internal_imports_resolve_or_are_reported():
    files = dict(FILES)
    files["todo_app/__init__.py"] = ""
    assert internal_import_problems(files, "todo_app") == []

    files["todo_app/app.py"] = "from todo_app.services.task_service import Missing\n" \
                               "from todo_app.nowhere import X\nfrom .domain import task\n"
    problems = internal_import_problems(files, "todo_app")
    assert "todo_app/app.py: todo_app.services.task_service does not define Missing" in problems
    assert "todo_app/app.py: imports missing module todo_app.nowhere" in problems
    assert not any("domain" in p for p in problems)   # relative import of an existing module
