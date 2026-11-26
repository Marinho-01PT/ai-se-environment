"""Container file rendering, static checks and the local start check (no Docker needed)."""

import sys

import pytest

from se_agents.deploy_agent import DeployConfig, config_model_for
from tools import docker_tools as dt

SRC = {"todo_app/__main__.py", "requirements.txt"}


def cfg(**overrides) -> DeployConfig:
    data = {
        "port": 8000,
        "start_command": ["python", "-m", "todo_app", "--host", "0.0.0.0", "--port", "8000"],
        "env": [{"name": "TODO_DB_PATH", "value": "/data/todo.db", "purpose": "Database file."}],
        "data_dir": "/data", "healthcheck_path": "/", "local_only": True,
        "local_only_reason": "NFR-006: local only.",
    }
    data.update(overrides)
    return DeployConfig.model_validate(data)


def test_rendered_files_pass_the_static_check():
    files = dt.render_all(cfg(), "Todo App")
    assert dt.check_files(files, cfg(), "todo_app", SRC) == []
    dockerfile, compose = files[dt.DOCKERFILE], files[dt.COMPOSE]
    assert "FROM python:3.12-slim" in dockerfile and "USER appuser" in dockerfile
    assert 'CMD ["python", "-m", "todo_app", "--host", "0.0.0.0", "--port", "8000"]' in dockerfile
    assert '"127.0.0.1:8000:8000"' in compose and '"todo-app-data:/data"' in compose
    assert "image: todo-app:latest" in compose
    assert files[dt.DOCKERIGNORE].startswith("#") and "!src/**" in files[dt.DOCKERIGNORE]


def test_public_port_when_not_local_only():
    c = cfg(local_only=False, local_only_reason="No requirement restricts access.")
    compose = dt.render_compose(c, "todo")
    assert '- "8000:8000"' in compose
    assert dt.check_files(dt.render_all(c, "todo"), c, "todo_app", SRC) == []


@pytest.mark.parametrize("change, expected", [
    (lambda f: f.replace("USER appuser\n", ""), "non-root USER"),
    (lambda f: f.replace("python:3.12-slim", "python:latest"), "pin the base image"),
    (lambda f: f.replace('CMD ["python"', 'CMD python #'), "exec form"),
    (lambda f: f.replace("EXPOSE 8000", "EXPOSE 9000"), "EXPOSE 8000"),
    (lambda f: f + 'ENV API_TOKEN="abc"\n', "secret-like variable API_TOKEN"),
])
def test_static_check_catches_dockerfile_edits(change, expected):
    files = dt.render_all(cfg(), "todo")
    files[dt.DOCKERFILE] = change(files[dt.DOCKERFILE])
    assert any(expected in p for p in dt.check_files(files, cfg(), "todo_app", SRC))


def test_static_check_enforces_localhost_publishing_and_volume():
    files = dt.render_all(cfg(), "todo")
    files[dt.COMPOSE] = files[dt.COMPOSE].replace('"127.0.0.1:8000:8000"', '"8000:8000"') \
        .replace('"todo-data:/data"', '"todo-data:/var"')
    problems = dt.check_files(files, cfg(), "todo_app", {"requirements.txt"})
    assert any("publish the port as" in p for p in problems)
    assert any("mount a volume at /data" in p for p in problems)
    assert any("__main__.py is missing" in p for p in problems)


@pytest.mark.parametrize("bad, expected", [
    ({"start_command": ["python", "-m", "todo_app", "--port", "8000"]}, "0.0.0.0"),
    ({"env": [{"name": "SECRET_KEY", "value": "x", "purpose": "p"}],
      "start_command": ["python", "-m", "todo_app", "--host", "0.0.0.0", "--port", "8000", "/data"]},
     "secret values"),
    ({"data_dir": "data"}, "absolute directory"),
])
def test_config_validation(bad, expected):
    with pytest.raises(ValueError, match=expected):
        cfg(**bad)


def test_config_must_start_the_planned_package():
    with pytest.raises(ValueError, match='start with \\["python", "-m", "todo_app"\\]'):
        config_model_for("todo_app").model_validate(
            cfg(start_command=["python", "-m", "other", "--host", "0.0.0.0", "--port", "8000"])
            .model_dump())


SERVER = '''import argparse, http.server, os, sys
p = argparse.ArgumentParser()
p.add_argument("--host"); p.add_argument("--port", type=int)
a = p.parse_args()
{guard}
open(os.environ["TODO_DB_PATH"], "w").write("ok")
http.server.HTTPServer((a.host, a.port), http.server.SimpleHTTPRequestHandler).serve_forever()
'''


def make_app(tmp_path, guard: str = ""):
    pkg = tmp_path / "src" / "todo_app"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("")
    (pkg / "__main__.py").write_text(SERVER.format(guard=guard))
    return tmp_path


def test_local_start_check_passes_for_a_working_app(tmp_path):
    result = dt.local_start_check(make_app(tmp_path), cfg(), sys.executable)
    assert result.ok and result.status_code == 200, result.logs


def test_local_start_check_reports_a_crash_with_its_log(tmp_path):
    guard = 'if a.host != "127.0.0.1": raise ValueError("must bind to loopback")'
    result = dt.local_start_check(make_app(tmp_path, guard), cfg(), sys.executable, timeout_s=10)
    assert not result.ok and result.stage == "start"
    assert "must bind to loopback" in result.logs and "process exited" in result.message


MAC_TMP = "/var/folders/nr/v5m21pks103fpq8ld3fn_0y80000gn/T/aise-start-x"


@pytest.mark.parametrize("value, expected", [
    ("8000", "54321"),
    ("--port=8000", "--port=54321"),
    ("0.0.0.0:8000", "0.0.0.0:54321"),
    ("80001", "80001"),
    (":80001", ":80001"),
    ("v18000", "v18000"),
    ("/data/todo.db", MAC_TMP + "/todo.db"),
    ("sqlite:///data/db:8000", "sqlite://" + MAC_TMP + "/db:54321"),
])
def test_start_value_replaces_the_port_only_at_boundaries(value, expected):
    assert dt.adapt_start_value(value, 8000, 54321, "/data", MAC_TMP) == expected


def test_local_start_check_keeps_a_temp_path_containing_the_port(tmp_path, monkeypatch):
    """Regression: TMPDIR .../_0y80000gn/T/ was rewritten to _0y<port>0gn -> PermissionError."""
    import tempfile
    data = tmp_path / "nr" / "v5m21pks103fpq8ld3fn_0y80000gn" / "T" / "aise-start-x"
    data.mkdir(parents=True)
    monkeypatch.setattr(tempfile, "mkdtemp", lambda **_: str(data))
    seen = tmp_path / "seen.txt"
    guard = f'open({str(seen)!r}, "w").write(os.environ["TODO_DB_PATH"])'
    result = dt.local_start_check(make_app(tmp_path / "app", guard), cfg(), sys.executable)
    assert result.ok, result.logs
    assert seen.read_text() == f"{data.as_posix()}/todo.db"


def test_smoke_test_reports_missing_docker(monkeypatch, tmp_path):
    monkeypatch.setattr(dt, "docker_status", lambda: (False, "Docker is not running."))
    result = dt.build_and_smoke(tmp_path, cfg())
    assert not result.ok and result.stage == "docker"
