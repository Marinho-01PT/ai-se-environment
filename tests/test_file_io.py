"""Sandboxed file access: everything stays inside the project directory."""

import pytest

from tools import file_io
from tools.file_io import SandboxError


def test_write_and_read_inside_project(project):
    file_io.write_text(project, "design/class.mmd", "classDiagram\n")
    assert (project / "design" / "class.mmd").read_text(encoding="utf-8") == "classDiagram\n"
    assert file_io.read_text(project, "design/class.mmd") == "classDiagram\n"
    assert file_io.read_text(project, "design/missing.mmd") is None
    assert file_io.list_files(project, "design") == ["design/class.mmd"]
    assert not list(project.rglob("*.tmp"))


@pytest.mark.parametrize("bad", ["../escape.txt", "design/../../escape.txt", "", "/etc/passwd",
                                 "C:/Windows/evil.txt"])
def test_paths_outside_the_project_are_rejected(project, bad):
    with pytest.raises(SandboxError):
        file_io.write_text(project, bad, "x")
    assert not (project.parent / "escape.txt").exists()
