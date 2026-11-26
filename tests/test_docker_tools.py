"""Container file rendering, static checks and the local start check (no Docker needed)."""

import sys

import pytest

from se_agents.deploy_agent import DeployConfig, config_model_for, http_server_modules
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


# ---------------------------------------------------------------- command-line tools
CLI = '''import argparse, json, os, sys
db = os.environ["TODO_DB_PATH"]
p = argparse.ArgumentParser(prog="todo_app")
sub = p.add_subparsers(dest="cmd", required=True)
sub.add_parser("add").add_argument("title")
sub.add_parser("list")
a = p.parse_args()
tasks = json.load(open(db)) if os.path.exists(db) else []
if a.cmd == "add":
    {add}
    json.dump(tasks, open(db, "w"))
    print("added", a.title)
else:
    for t in tasks:
        print("-", t)
'''


def cli_cfg(**overrides) -> DeployConfig:
    data = {
        "kind": "cli", "start_command": ["python", "-m", "todo_app"],
        "env": [{"name": "TODO_DB_PATH", "value": "/data/todo.json", "purpose": "Task file."}],
        "data_dir": "/data", "smoke_commands": [["add", "smoke test"], ["list"]],
        "smoke_expect": "smoke test",
    }
    data.update(overrides)
    return DeployConfig.model_validate(data)


def make_cli(tmp_path, add: str = "tasks.append(a.title)"):
    pkg = tmp_path / "src" / "todo_app"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("")
    (pkg / "__main__.py").write_text(CLI.replace("{add}", add))
    return tmp_path


def test_cli_files_have_an_entrypoint_and_no_port():
    files = dt.render_all(cli_cfg(), "Todo App")
    assert dt.check_files(files, cli_cfg(), "todo_app", SRC) == []
    dockerfile, compose = files[dt.DOCKERFILE], files[dt.COMPOSE]
    assert 'ENTRYPOINT ["python", "-m", "todo_app"]' in dockerfile
    assert "EXPOSE" not in dockerfile and "HEALTHCHECK" not in dockerfile and "\nCMD" not in dockerfile
    assert 'VOLUME ["/data"]' in dockerfile and "TODO_DB_PATH" in dockerfile
    assert "ports:" not in compose and "restart:" not in compose
    assert '"todo-app-data:/data"' in compose and "run --rm app list" in compose
    readme = files[dt.README]
    assert "run --rm app add 'smoke test'" in readme and "run --rm app list" in readme


def test_static_check_for_cli_files():
    files = dt.render_all(cli_cfg(), "todo")
    files[dt.DOCKERFILE] = files[dt.DOCKERFILE].replace("ENTRYPOINT", "CMD")
    files[dt.COMPOSE] = files[dt.COMPOSE].replace("    image:", '    ports:\n      - "8000:8000"\n    image:')
    problems = dt.check_files(files, cli_cfg(), "todo_app", SRC)
    assert any("needs ENTRYPOINT" in p for p in problems)
    assert any("publishes no ports" in p for p in problems)
    assert not any("HEALTHCHECK" in p or "EXPOSE" in p for p in problems)


@pytest.mark.parametrize("bad, expected", [
    ({"port": 8000}, "has no port"),
    ({"smoke_commands": []}, "needs smoke_commands"),
    ({"smoke_commands": [["add", " "]]}, "non-empty argument"),
    ({"env": []}, "store its data under /data"),
])
def test_cli_config_validation(bad, expected):
    with pytest.raises(ValueError, match=expected):
        cli_cfg(**bad)


def test_web_config_is_rejected_when_the_code_has_no_http_server():
    sources = {"todo_app/__main__.py": "import argparse\n", "todo_app/app.py": "import json\n"}
    assert http_server_modules(sources) == []
    model = config_model_for("todo_app", http_server=False)
    with pytest.raises(ValueError, match='use kind "cli"'):
        model.model_validate(cfg().model_dump())
    model.model_validate(cli_cfg().model_dump())
    assert http_server_modules({"a/app.py": "from flask import Flask\n",
                                "a/x.py": "import http.server\n"}) == ["flask", "http.server"]
    config_model_for("todo_app", http_server=True).model_validate(cfg().model_dump())


def test_local_cli_check_runs_the_smoke_commands_on_one_data_folder(tmp_path):
    result = dt.local_start_check(make_cli(tmp_path), cli_cfg(), sys.executable)
    assert result.ok and result.stage == "done", result.logs
    assert "- smoke test" in result.logs and "$ python -m todo_app list" in result.logs


def test_local_cli_check_reports_a_failing_command(tmp_path):
    result = dt.local_start_check(make_cli(tmp_path, 'sys.exit("disk full")'), cli_cfg(), sys.executable)
    assert not result.ok and result.stage == "start"
    assert "`add smoke test` exited with code 1" in result.message and "disk full" in result.logs


def test_local_cli_check_needs_the_expected_output(tmp_path):
    result = dt.local_start_check(make_cli(tmp_path, "pass"), cli_cfg(), sys.executable)
    assert not result.ok and result.stage == "output" and "'smoke test'" in result.message


def test_docker_smoke_test_of_a_cli_runs_each_command_on_a_shared_volume(monkeypatch, tmp_path):
    calls = []

    def fake_docker(args, cwd=None, timeout=60):
        calls.append(args)
        out = "- smoke test\n" if args[-1] == "list" else ""
        return __import__("subprocess").CompletedProcess(args, 0, out, "")

    monkeypatch.setattr(dt, "docker_status", lambda: (True, "Docker engine 27"))
    monkeypatch.setattr(dt, "_docker", fake_docker)
    result = dt.build_and_smoke(tmp_path, cli_cfg())
    assert result.ok, result.message
    runs = [c for c in calls if c[0] == "run"]
    assert [r[r.index("-v") + 3:] for r in runs] == [["add", "smoke test"], ["list"]]
    volume = runs[0][runs[0].index("-v") + 1]
    assert volume.endswith(":/data") and all("--rm" in r for r in runs)
    assert ["volume", "rm", "-f", volume.split(":")[0]] in calls
