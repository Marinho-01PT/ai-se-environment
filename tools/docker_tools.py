"""Docker helpers: render container files from a DeployConfig, check them statically and
(optionally) build the image and smoke-test the running container.

Rendering uses fixed templates (python:3.12-slim, non-root user, named data volume; for a
web app EXPOSE + HEALTHCHECK + CMD, for a CLI app ENTRYPOINT so that
`docker compose run --rm app <command>` works), so a generated configuration always yields
valid files. `check_files` validates
the files on disk, which also covers manual edits. `build_and_smoke` needs a running
Docker engine and is only started on an explicit developer action.
"""

from __future__ import annotations

import json
import re
import shlex
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

from se_agents.deploy_agent import SECRET_NAME, DeployConfig

BASE_IMAGE = "python:3.12-slim"
DOCKERFILE = "deploy/Dockerfile"
COMPOSE = "deploy/docker-compose.yml"
README = "deploy/README.md"
DOCKERIGNORE = ".dockerignore"
BUILD_TIMEOUT_S = 900
STARTUP_TIMEOUT_S = 40
MAX_LOG_CHARS = 8000


def image_name(project: str) -> str:
    return re.sub(r"[^a-z0-9_.-]+", "-", project.lower()).strip("-") or "app"


def _q(value: str) -> str:
    """A YAML/JSON-safe double-quoted string."""
    return json.dumps(value)


# ---------------------------------------------------------------- rendering
def render_dockerfile(cfg: DeployConfig) -> str:
    lines = [
        "# Rendered by the AI-SE environment (P6) from deploy.json. Edits are checked statically.",
        f"FROM {BASE_IMAGE}",
        "",
        "ENV PYTHONDONTWRITEBYTECODE=1 \\",
        "    PYTHONUNBUFFERED=1 \\",
        "    PIP_NO_CACHE_DIR=1 \\",
        "    PIP_DISABLE_PIP_VERSION_CHECK=1",
        "WORKDIR /app",
        "",
        "# Dependencies first, so the layer is cached while only the code changes.",
        "COPY src/requirements.txt ./requirements.txt",
        "RUN pip install -r requirements.txt",
        "",
        "COPY src/ ./",
        "",
        "# Run as an unprivileged user" + (" that owns the data directory." if cfg.data_dir else "."),
        "RUN useradd --create-home --uid 10001 appuser"
        + (f" && mkdir -p {cfg.data_dir} && chown appuser:appuser {cfg.data_dir}" if cfg.data_dir else ""),
        "USER appuser",
        "",
    ]
    if cfg.env:
        lines.append("ENV " + " \\\n    ".join(f"{e.name}={_q(e.value)}" for e in cfg.env))
    if cfg.data_dir:
        lines.append(f"VOLUME [{_q(cfg.data_dir)}]")
    if cfg.is_cli:
        lines += [
            "",
            "# Command-line tool: arguments of `docker run` / `docker compose run` are appended.",
            "ENTRYPOINT " + json.dumps(cfg.start_command),
            "",
        ]
        return "\n".join(lines)
    lines += [
        f"EXPOSE {cfg.port}",
        "",
        "HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \\",
        "    CMD python -c \"import urllib.request; "
        f"urllib.request.urlopen('http://127.0.0.1:{cfg.port}{cfg.healthcheck_path}', timeout=4)\" || exit 1",
        "",
        "CMD " + json.dumps(cfg.start_command),
        "",
    ]
    return "\n".join(lines)


def render_compose(cfg: DeployConfig, project: str) -> str:
    name = image_name(project)
    if cfg.is_cli:
        example = " ".join(cfg.smoke_commands[-1]) if cfg.smoke_commands else "--help"
        head = ["# Rendered by the AI-SE environment (P6). A command-line tool; run a command with:",
                f"#   docker compose -f deploy/docker-compose.yml run --rm app {example}"]
    else:
        head = ["# Rendered by the AI-SE environment (P6). Start with:",
                "#   docker compose -f deploy/docker-compose.yml up --build"]
    lines = head + [
        f"name: {name}",     # otherwise Compose names the project after the 'deploy' folder
        "services:",
        "  app:",
        "    build:",
        "      context: ..",
        "      dockerfile: deploy/Dockerfile",
        f"    image: {name}:latest",
    ]
    if not cfg.is_cli:
        host = "127.0.0.1:" if cfg.local_only else ""
        lines += ["    ports:",
                  f"      - {_q(f'{host}{cfg.port}:{cfg.port}')}"
                  + ("   # localhost only: " + cfg.local_only_reason.replace("\n", " ")[:80]
                     if cfg.local_only else "")]
    if cfg.env:
        lines.append("    environment:")
        lines += [f"      {e.name}: {_q(e.value)}" for e in cfg.env]
    if cfg.data_dir:
        lines += ["    volumes:", f"      - {_q(f'{name}-data:{cfg.data_dir}')}"]
    if not cfg.is_cli:          # a CLI exits after each command; restarting would loop
        lines += ["    restart: unless-stopped"]
    if cfg.data_dir:
        lines += ["", "volumes:", f"  {name}-data: {{}}"]
    return "\n".join(lines) + "\n"


def render_dockerignore() -> str:
    return "# Only the source code goes into the build context.\n*\n!src\n!src/**\n**/__pycache__\n**/*.pyc\n"


def _render_cli_readme(cfg: DeployConfig, project: str) -> str:
    env = "\n".join(f"| `{e.name}` | `{e.value}` | {e.purpose} |" for e in cfg.env) or "| – | – | – |"
    examples = "\n".join("docker compose -f deploy/docker-compose.yml run --rm app "
                         + " ".join(shlex.quote(a) for a in c) for c in cfg.smoke_commands)
    return f"""# Deployment: {project}

A command-line tool. Run from the project folder (the one containing `src/` and `deploy/`):

```bash
docker compose -f deploy/docker-compose.yml build
{examples}
```

- Every `run --rm app <arguments>` starts a fresh container that executes
  `{" ".join(cfg.start_command)} <arguments>` and is removed afterwards.
- {"Data is kept in the named volume mounted at `" + cfg.data_dir + "`, so it survives between commands." if cfg.data_dir else "The app keeps no persistent data."}
- Delete the data with `docker compose -f deploy/docker-compose.yml down -v`.

| Variable | Value | Purpose |
|---|---|---|
{env}
{("\n" + cfg.notes) if cfg.notes else ""}"""


def render_readme(cfg: DeployConfig, project: str) -> str:
    if cfg.is_cli:
        return _render_cli_readme(cfg, project)
    url_host = "127.0.0.1" if cfg.local_only else "localhost"
    env = "\n".join(f"| `{e.name}` | `{e.value}` | {e.purpose} |" for e in cfg.env) or "| – | – | – |"
    return f"""# Deployment: {project}

Run from the project folder (the one containing `src/` and `deploy/`):

```bash
docker compose -f deploy/docker-compose.yml up --build
```

Then open http://{url_host}:{cfg.port}{cfg.healthcheck_path if cfg.healthcheck_path != "/" else "/"}

- Port {cfg.port} is published {"on 127.0.0.1 only" if cfg.local_only else "on all interfaces"}: {cfg.local_only_reason}
- {"Data is kept in the named volume mounted at `" + cfg.data_dir + "`." if cfg.data_dir else "The app keeps no persistent data."}
- Stop with `docker compose -f deploy/docker-compose.yml down` (add `-v` to delete the data volume).

| Variable | Value | Purpose |
|---|---|---|
{env}
{("\n" + cfg.notes) if cfg.notes else ""}"""


def render_all(cfg: DeployConfig, project: str) -> dict[str, str]:
    return {DOCKERFILE: render_dockerfile(cfg), COMPOSE: render_compose(cfg, project),
            README: render_readme(cfg, project), DOCKERIGNORE: render_dockerignore()}


# ---------------------------------------------------------------- static check
def _instructions(dockerfile: str) -> list[tuple[str, str]]:
    """(INSTRUCTION, argument) pairs with line continuations joined, comments dropped."""
    joined = re.sub(r"\\\r?\n", " ", dockerfile)
    out = []
    for line in joined.splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            head, _, rest = line.partition(" ")
            out.append((head.upper(), rest.strip()))
    return out


def _exec_form(arg: str, what: str, package: str) -> list[str]:
    try:
        cmd = json.loads(arg)
    except json.JSONDecodeError:
        return [f"Dockerfile: use the exec form for {what} (a JSON array)"]
    if not isinstance(cmd, list) or cmd[:3] != ["python", "-m", package]:
        return [f'Dockerfile: {what} must run ["python", "-m", "{package}", ...]']
    return []


def _web_dockerfile_problems(ins: list[tuple[str, str]], cfg: DeployConfig, package: str) -> list[str]:
    names = [i for i, _ in ins]
    problems = []
    if "HEALTHCHECK" not in names:
        problems.append("Dockerfile: add a HEALTHCHECK")
    exposes = [a for i, a in ins if i == "EXPOSE"]
    if str(cfg.port) not in " ".join(exposes):
        problems.append(f"Dockerfile: EXPOSE {cfg.port} is missing")
    cmds = [a for i, a in ins if i in ("CMD", "ENTRYPOINT")]
    if not cmds:
        problems.append("Dockerfile: CMD is missing")
    else:
        problems += _exec_form(cmds[-1], "CMD", package)
    return problems


def _cli_dockerfile_problems(ins: list[tuple[str, str]], package: str) -> list[str]:
    entry = [a for i, a in ins if i == "ENTRYPOINT"]
    if not entry:
        return ['Dockerfile: a command-line tool needs ENTRYPOINT ["python", "-m", '
                f'"{package}"] so that `docker compose run --rm app <command>` works']
    return _exec_form(entry[-1], "ENTRYPOINT", package)


def check_files(files: dict[str, str | None], cfg: DeployConfig, package: str,
                src_files: set[str]) -> list[str]:
    """Problems of the container files on disk (rendered or edited)."""
    problems: list[str] = []
    dockerfile, compose = files.get(DOCKERFILE), files.get(COMPOSE)
    if dockerfile is None:
        problems.append(f"{DOCKERFILE} is missing")
    else:
        ins = _instructions(dockerfile)
        names = [i for i, _ in ins]
        if not names or names[0] != "FROM":
            problems.append("Dockerfile: the first instruction must be FROM")
        elif ":latest" in ins[0][1] or ":" not in ins[0][1]:
            problems.append("Dockerfile: pin the base image tag (not :latest)")
        if "USER" not in names or dict(ins).get("USER", "").split(":")[0] in ("root", "0"):
            problems.append("Dockerfile: run as a non-root USER")
        if cfg.is_cli:
            problems += _cli_dockerfile_problems(ins, package)
        else:
            problems += _web_dockerfile_problems(ins, cfg, package)
        if any(i == "ADD" and a.split()[0].startswith(("http://", "https://")) for i, a in ins):
            problems.append("Dockerfile: do not ADD remote URLs")
        if "src/requirements.txt" not in dockerfile:
            problems.append("Dockerfile: install the dependencies from src/requirements.txt")
        for i, a in ins:
            if i == "ENV" or i == "ARG":
                for name in re.findall(r"([A-Za-z_][A-Za-z0-9_]*)=", a):
                    if SECRET_NAME.search(name):
                        problems.append(f"Dockerfile: secret-like variable {name} baked into the image")
    if compose is None:
        problems.append(f"{COMPOSE} is missing")
    else:
        if not re.search(r"^services:\s*$", compose, re.MULTILINE):
            problems.append("docker-compose.yml: top-level 'services:' is missing")
        if "dockerfile: deploy/Dockerfile" not in compose or "context: .." not in compose:
            problems.append("docker-compose.yml: build from context '..' with dockerfile deploy/Dockerfile")
        if cfg.is_cli:
            if re.search(r"^\s+ports:", compose, re.MULTILINE):
                problems.append("docker-compose.yml: a command-line tool publishes no ports")
        else:
            ports = re.findall(r"^\s*-\s*\"?([0-9.:]+)\"?\s*(?:#.*)?$", compose, re.MULTILINE)
            ports = [p for p in ports if p.count(":") >= 1 and p.split(":")[-1] == str(cfg.port)]
            if not ports:
                problems.append(f"docker-compose.yml: port {cfg.port} is not published")
            elif cfg.local_only and not all(p.startswith("127.0.0.1:") for p in ports):
                problems.append("docker-compose.yml: the requirements demand local access; publish "
                                f"the port as \"127.0.0.1:{cfg.port}:{cfg.port}\"")
        if cfg.data_dir and f":{cfg.data_dir}" not in compose:
            problems.append(f"docker-compose.yml: mount a volume at {cfg.data_dir}")
        for name in re.findall(r"^\s{6}([A-Za-z_][A-Za-z0-9_]*):\s*\S", compose, re.MULTILINE):
            if SECRET_NAME.search(name):
                problems.append(f"docker-compose.yml: secret-like variable {name} in the file")
    if f"{package}/__main__.py" not in src_files:
        problems.append(f"src/{package}/__main__.py is missing, so `python -m {package}` cannot start")
    if "requirements.txt" not in src_files:
        problems.append("src/requirements.txt is missing")
    return problems


# ---------------------------------------------------------------- start check (no Docker)
def _wait_http(url: str, timeout_s: float, alive=lambda: True) -> tuple[int | None, str]:
    deadline = time.monotonic() + timeout_s
    error = ""
    while time.monotonic() < deadline and alive():
        try:
            with urllib.request.urlopen(url, timeout=3) as resp:
                return resp.status, ""
        except urllib.error.HTTPError as exc:
            return exc.code, ""
        except (urllib.error.URLError, ConnectionError, TimeoutError, OSError) as exc:
            error = str(exc)
            time.sleep(0.5)
    return None, error


def _replace_port(value: str, old: int, new: int) -> str:
    """Replace the port only where it stands alone: the whole value, or right after ':' or
    '=' and not followed by another digit (`--port=8000`, `0.0.0.0:8000`)."""
    if value == str(old):
        return str(new)
    return re.sub(rf"(?<=[:=]){old}(?!\d)", str(new), value)


def adapt_start_value(value: str, old_port: int | None, new_port: int | None,
                      data_dir: str | None, local_data: str) -> str:
    """Map a container argument/env value to the local start check: the port becomes the
    free local port, data_dir becomes the temporary folder. The port is replaced first and
    only outside data_dir, so the local path is never rewritten (a macOS TMPDIR such as
    /var/folders/.../...80000gn/T/ contains "8000"). Without a port (CLI) only the path."""
    if old_port is None or new_port is None:
        return value.replace(data_dir, local_data) if data_dir else value
    if not data_dir:
        return _replace_port(value, old_port, new_port)
    return local_data.join(_replace_port(part, old_port, new_port)
                           for part in value.split(data_dir))


def local_start_check(project_dir: Path, cfg: DeployConfig, python: str | Path,
                      timeout_s: float = 25) -> "SmokeResult":
    """Run the container's start command locally (same arguments and environment, a free
    port, a temporary data folder) in the project venv and request healthcheck_path.
    Catches start-up crashes, e.g. code that refuses to listen on 0.0.0.0. A CLI app runs
    its smoke commands instead (`local_cli_check`)."""
    if cfg.is_cli:
        return local_cli_check(project_dir, cfg, python, timeout_s)
    import os
    import tempfile
    start = time.monotonic()
    port = _free_port()
    data = tempfile.mkdtemp(prefix="aise-start-")

    local_data = data.replace("\\", "/")

    def adapt(value: str) -> str:
        return adapt_start_value(value, cfg.port, port, cfg.data_dir, local_data)

    cmd = [os.path.abspath(python)] + [adapt(a) for a in cfg.start_command[1:]]
    env = {**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONDONTWRITEBYTECODE": "1",
           **{e.name: adapt(e.value) for e in cfg.env}}
    proc = subprocess.Popen(cmd, cwd=Path(project_dir) / "src", env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")
    try:
        status, error = _wait_http(f"http://127.0.0.1:{port}{cfg.healthcheck_path}", timeout_s,
                                   alive=lambda: proc.poll() is None)
    finally:
        if proc.poll() is None:
            proc.kill()
        output = (proc.communicate(timeout=10)[0] or "")[-MAX_LOG_CHARS:]
        shutil.rmtree(data, ignore_errors=True)
    duration = time.monotonic() - start
    shown = " ".join(cfg.start_command)
    if status is None:
        exited_early = "Traceback" in output or (time.monotonic() - start) < timeout_s - 1
        why = "the process exited, see the log" if exited_early else f"no HTTP answer within {timeout_s:.0f} s"
        return SmokeResult(False, "start", f"`{shown}` did not come up ({why}).", logs=output,
                           duration=duration)
    if not 200 <= status < 400:
        return SmokeResult(False, "http", f"GET {cfg.healthcheck_path} answered {status}.",
                           status_code=status, logs=output, duration=duration)
    return SmokeResult(True, "done", f"`{shown}` started and GET {cfg.healthcheck_path} answered {status}.",
                       status_code=status, logs=output, duration=duration)


Run = tuple[list[str], "int | None", str]          # arguments, exit code (None: timeout), output


def _cli_result(cfg: DeployConfig, runs: list[Run], duration: float, **extra) -> "SmokeResult":
    """Judge the smoke commands of a CLI app (in order): every command must exit 0 and the
    output of the last one must contain smoke_expect."""
    log = "\n".join(f"$ {' '.join(cfg.start_command)} {' '.join(args)}\n{out.rstrip()}"
                    + ("" if code == 0 else f"\n[exit code {'timeout' if code is None else code}]")
                    for args, code, out in runs)[-MAX_LOG_CHARS:]

    def shown(args: list[str]) -> str:
        return "`" + " ".join(args) + "`"

    for args, code, _ in runs:
        if code is None:
            return SmokeResult(False, "start", f"{shown(args)} did not finish (timeout).", logs=log,
                               duration=duration, **extra)
        if code != 0:
            return SmokeResult(False, "start", f"{shown(args)} exited with code {code}, see the log.",
                               logs=log, duration=duration, **extra)
    if cfg.smoke_expect and cfg.smoke_expect not in runs[-1][2]:
        return SmokeResult(False, "output", f"The output of {shown(runs[-1][0])} does not contain "
                           f"{cfg.smoke_expect!r}.", logs=log, duration=duration, **extra)
    return SmokeResult(True, "done", f"{len(runs)} command(s) exited with 0"
                       + (f", output contains {cfg.smoke_expect!r}." if cfg.smoke_expect else "."),
                       logs=log, duration=duration, **extra)


def local_cli_check(project_dir: Path, cfg: DeployConfig, python: str | Path,
                    timeout_s: float = 25) -> "SmokeResult":
    """Run the smoke commands of a CLI app locally, in order, with the container's start
    command and environment and data_dir mapped to one temporary folder."""
    import os
    import tempfile
    start = time.monotonic()
    data = tempfile.mkdtemp(prefix="aise-start-")
    local_data = data.replace("\\", "/")

    def adapt(value: str) -> str:
        return adapt_start_value(value, None, None, cfg.data_dir, local_data)

    base = [os.path.abspath(python)] + [adapt(a) for a in cfg.start_command[1:]]
    env = {**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONDONTWRITEBYTECODE": "1",
           **{e.name: adapt(e.value) for e in cfg.env}}
    runs: list[Run] = []
    try:
        for args in cfg.smoke_commands:
            try:
                res = subprocess.run(base + [adapt(a) for a in args], cwd=Path(project_dir) / "src",
                                     env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     stdin=subprocess.DEVNULL, text=True, encoding="utf-8",
                                     errors="replace", timeout=timeout_s)
                runs.append((args, res.returncode, res.stdout or ""))
            except subprocess.TimeoutExpired as exc:
                out = exc.stdout.decode(errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
                runs.append((args, None, out))
            if runs[-1][1] != 0:
                break
    finally:
        shutil.rmtree(data, ignore_errors=True)
    return _cli_result(cfg, runs, time.monotonic() - start)


# ---------------------------------------------------------------- build and smoke test
@dataclass
class SmokeResult:
    ok: bool
    stage: str                       # docker | build | run | http | done
    message: str
    status_code: int | None = None
    duration: float = 0.0
    build_output: str = ""
    logs: str = ""
    steps: list[str] = field(default_factory=list)


def _docker(args: list[str], cwd: Path | None = None, timeout: int = 60) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], cwd=cwd, capture_output=True, text=True,
                          timeout=timeout, encoding="utf-8", errors="replace")


def docker_status() -> tuple[bool, str]:
    """(engine reachable, message)."""
    if shutil.which("docker") is None:
        return False, "Docker is not installed."
    try:
        res = _docker(["version", "--format", "{{.Server.Version}}"], timeout=20)
    except (subprocess.TimeoutExpired, OSError) as exc:
        return False, f"Docker did not respond ({exc})."
    if res.returncode != 0:
        return False, "Docker is installed but the engine is not running (start Docker Desktop)."
    return True, f"Docker engine {res.stdout.strip()}"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def build_and_smoke(project_dir: Path, cfg: DeployConfig, progress=lambda _: None) -> SmokeResult:
    """docker build -> docker run (temporary, no volume) -> HTTP GET healthcheck_path.
    For a CLI app: docker build -> each smoke command via `docker run --rm`, sharing a
    temporary volume at data_dir."""
    start = time.monotonic()
    ok, msg = docker_status()
    if not ok:
        return SmokeResult(False, "docker", msg)
    tag = f"aise-{image_name(Path(project_dir).name)}:smoke"
    name = f"aise-smoke-{image_name(Path(project_dir).name)}-{int(time.time())}"
    progress("Building the image (docker build)...")
    try:
        res = _docker(["build", "-f", DOCKERFILE, "-t", tag, "."], cwd=project_dir, timeout=BUILD_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return SmokeResult(False, "build", "docker build timed out.", duration=time.monotonic() - start)
    build_out = (res.stdout + res.stderr)[-MAX_LOG_CHARS:]
    if res.returncode != 0:
        return SmokeResult(False, "build", "docker build failed.", build_output=build_out,
                           duration=time.monotonic() - start)
    if cfg.is_cli:
        return _smoke_cli(cfg, tag, name, build_out, start, progress)
    host_port = _free_port()
    progress(f"Starting the container on 127.0.0.1:{host_port}...")
    res = _docker(["run", "-d", "--rm", "--name", name, "-p", f"127.0.0.1:{host_port}:{cfg.port}", tag])
    if res.returncode != 0:
        return SmokeResult(False, "run", "docker run failed: " + (res.stderr or res.stdout)[-500:],
                           build_output=build_out, duration=time.monotonic() - start)
    url = f"http://127.0.0.1:{host_port}{cfg.healthcheck_path}"
    status, error = None, ""
    try:
        progress(f"Waiting for {url}...")
        deadline = time.monotonic() + STARTUP_TIMEOUT_S
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(url, timeout=3) as resp:
                    status = resp.status
                    break
            except urllib.error.HTTPError as exc:
                status = exc.code
                break
            except (urllib.error.URLError, ConnectionError, TimeoutError, OSError) as exc:
                error = str(exc)
                time.sleep(1)
        logs = _docker(["logs", name], timeout=20)
        log_text = (logs.stdout + logs.stderr)[-MAX_LOG_CHARS:]
    finally:
        _docker(["rm", "-f", name], timeout=60)
    duration = time.monotonic() - start
    if status is None:
        return SmokeResult(False, "http", f"No HTTP answer from {cfg.healthcheck_path} within "
                           f"{STARTUP_TIMEOUT_S} s ({error}).", build_output=build_out, logs=log_text,
                           duration=duration)
    if not 200 <= status < 400:
        return SmokeResult(False, "http", f"GET {cfg.healthcheck_path} answered {status}.",
                           status_code=status, build_output=build_out, logs=log_text, duration=duration)
    return SmokeResult(True, "done", f"Image built, container started, GET {cfg.healthcheck_path} "
                       f"answered {status}.", status_code=status, build_output=build_out,
                       logs=log_text, duration=duration)


def _smoke_cli(cfg: DeployConfig, tag: str, name: str, build_out: str, start: float,
               progress) -> SmokeResult:
    volume = f"{name}-data"
    mount = ["-v", f"{volume}:{cfg.data_dir}"] if cfg.data_dir else []
    runs: list[Run] = []
    try:
        if cfg.data_dir:
            _docker(["volume", "create", volume], timeout=30)
        for i, args in enumerate(cfg.smoke_commands, start=1):
            progress(f"docker run --rm {tag} {' '.join(args)} ({i}/{len(cfg.smoke_commands)})...")
            try:
                res = _docker(["run", "--rm", *mount, tag, *args], timeout=STARTUP_TIMEOUT_S)
                runs.append((args, res.returncode, res.stdout + res.stderr))
            except subprocess.TimeoutExpired:
                runs.append((args, None, ""))
            if runs[-1][1] != 0:
                break
    finally:
        if cfg.data_dir:
            _docker(["volume", "rm", "-f", volume], timeout=60)
    result = _cli_result(cfg, runs, time.monotonic() - start, build_output=build_out)
    if result.ok:
        result.message = "Image built; " + result.message
    elif result.stage == "start":
        result.stage = "run"
    return result
