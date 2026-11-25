"""P6 Deployment agent: decides the container configuration; tools.docker_tools renders it.

One structured call returns a `DeployConfig` (port, start command, environment, data
volume, health-check path, whether the port is published on localhost only). The code
then renders deploy/Dockerfile, deploy/docker-compose.yml, deploy/README.md and
.dockerignore from fixed templates, so the files are always syntactically valid and follow
the same best practices (slim base image, non-root user, health check, no secrets).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, model_validator

from core.llm import make_agent, run_structured_sync
from se_agents.code_agent import CodePlan
from se_agents.requirements_agent import RequirementsReply

Text = Annotated[str, Field(min_length=1)]
SECRET_NAME = re.compile(r"(KEY|SECRET|PASSWORD|PASSWD|TOKEN|CREDENTIAL)", re.IGNORECASE)
_ENV_NAME = r"^[A-Z_][A-Z0-9_]*$"


class _Model(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="ignore")


class EnvVar(_Model):
    name: str = Field(pattern=_ENV_NAME)
    value: str
    purpose: Text


class DeployConfig(_Model):
    port: int = Field(ge=1024, le=65535, description="Port the app listens on inside the container.")
    start_command: list[str] = Field(min_length=1, description='Exec form, e.g. ["python", "-m", "pkg"].')
    env: list[EnvVar] = Field(default_factory=list)
    data_dir: str | None = Field(None, description="Absolute container path for persistent data, e.g. /data.")
    healthcheck_path: str = Field("/", description="HTTP path that answers 200 when the app is up.")
    local_only: bool = Field(description="Publish the port on the host's 127.0.0.1 only.")
    local_only_reason: Text = Field(description="Which requirement decides local_only (or why not).")
    notes: str = ""

    def _extra_problems(self) -> list[str]:
        return []

    @model_validator(mode="after")
    def _check(self) -> DeployConfig:
        problems = config_problems(self) + self._extra_problems()
        if problems:
            raise ValueError("; ".join(problems))
        return self


def config_problems(cfg: DeployConfig) -> list[str]:
    problems: list[str] = []
    text = " ".join(cfg.start_command + [e.value for e in cfg.env])
    if "0.0.0.0" not in text:
        problems.append("inside the container the app must listen on 0.0.0.0 "
                        "(set it in start_command or an environment variable)")
    if str(cfg.port) not in text:
        problems.append(f"port {cfg.port} must be passed to the app (start_command or env)")
    if cfg.data_dir is not None:
        if not cfg.data_dir.startswith("/") or cfg.data_dir == "/":
            problems.append("data_dir must be an absolute directory such as /data")
        elif not any(cfg.data_dir in e.value for e in cfg.env) and \
                not any(cfg.data_dir in a for a in cfg.start_command):
            problems.append(f"the app must store its data under {cfg.data_dir} "
                            "(point the database path there via env or start_command)")
    if not cfg.healthcheck_path.startswith("/"):
        problems.append("healthcheck_path must start with '/'")
    names = [e.name for e in cfg.env]
    if dupes := sorted({n for n in names if names.count(n) > 1}):
        problems.append(f"duplicate environment variables: {', '.join(dupes)}")
    if secrets := [e.name for e in cfg.env if SECRET_NAME.search(e.name) and e.value]:
        problems.append(f"never put secret values into the image or compose file: {', '.join(secrets)}")
    return problems


def config_model_for(package: str) -> type[DeployConfig]:
    """The start command must run the planned package."""

    class DeployConfigForProject(DeployConfig):
        model_config = ConfigDict(title="DeployConfig")

        def _extra_problems(self) -> list[str]:
            cmd = self.start_command
            if cmd[:3] != ["python", "-m", package]:
                return [f'start_command must start with ["python", "-m", "{package}"]']
            return []

    return DeployConfigForProject


INSTRUCTIONS = """\
You are a DevOps engineer containerising a generated Python web application. The files are
rendered from your configuration with fixed templates: python:3.12-slim, the code from src/
copied to /app (so `python -m <package>` works from /app), dependencies from
src/requirements.txt, a non-root user, a health check against `healthcheck_path`, and a
docker-compose service with a named volume mounted at `data_dir`.

Decide:
- port: the port the app listens on (keep the one the entrypoint uses by default).
- start_command: exec form starting with ["python", "-m", "<package>"], plus the arguments
  the entrypoint supports. Inside a container the app MUST listen on 0.0.0.0 (the default
  127.0.0.1 would be unreachable); pass host and port using the entrypoint's real options
  or environment variables (read its source).
- env: the environment variables the entrypoint reads, e.g. the database path inside
  data_dir. Never invent variables the code does not read, never put secrets into env.
- data_dir: where persistent data lives (e.g. /data for a SQLite file), or null if the app
  keeps no data.
- healthcheck_path: a GET path that answers 200 without side effects (usually "/").
- local_only: true if a requirement says the app must only be reachable from the local
  machine (then the port is published on the host's 127.0.0.1 only); otherwise false.
  Name the requirement in local_only_reason.
"""


@dataclass
class DeployInput:
    spec: RequirementsReply
    deployment_diagram: str
    code_plan: CodePlan
    entrypoint_source: str
    app_interface: str
    requirements_txt: str
    guidance: list[str] = field(default_factory=list)
    current: DeployConfig | None = None
    feedback: list[str] = field(default_factory=list)


def build_prompt(inp: DeployInput) -> str:
    nfr = [{"id": r.id, "statement": r.statement} for r in inp.spec.non_functional]
    parts = [
        "## Non-functional requirements\n" + json.dumps(nfr, indent=1),
        "## Assumptions\n" + "\n".join(f"- {a.text}" for a in inp.spec.assumptions),
        "## Deployment diagram (Mermaid)\n" + inp.deployment_diagram,
        f"## Code\npackage: {inp.code_plan.package}, framework: {inp.code_plan.framework}, "
        f"entrypoint: {inp.code_plan.entrypoint}, run: {inp.code_plan.run_command}",
        f"## src/requirements.txt\n{inp.requirements_txt}",
        f"## Entrypoint source ({inp.code_plan.entrypoint})\n```python\n{inp.entrypoint_source}\n```",
        f"## App factory interface\n```python\n{inp.app_interface}\n```",
    ]
    if inp.guidance:
        parts += ["## Developer guidance"] + [f"- {g}" for g in inp.guidance]
    if inp.current is not None:
        parts.append("## Current configuration\n" + inp.current.model_dump_json(indent=1))
    if inp.feedback:
        parts += ["## Developer feedback to apply now"] + [f"- {f}" for f in inp.feedback]
    parts.append("## Task\nReturn the deployment configuration.")
    return "\n\n".join(parts)


DEPLOY_FIX_INSTRUCTIONS = """\
You are a senior developer making generated Python code run in a container. The container
starts the app with the given start command and environment. Inside a container the app
must listen on 0.0.0.0; protection from the outside comes from how the port is published
(e.g. only on the host's 127.0.0.1), not from the bind address.

Find why the start failed (see the log) and fix the code with the smallest change:
- keep every requirement for normal local runs (e.g. keep 127.0.0.1 as the default and keep
  warnings), but allow the explicitly configured host/port/paths of the container;
- do not remove features or validation, do not change the API;
- name each file to change (at most 5, code files only, target "code") with concrete
  instructions.
"""


@dataclass
class DeployFixInput:
    spec: RequirementsReply
    config: DeployConfig
    log: str
    files: dict[str, str]          # code path -> content
    allowed_paths: list[str]


def build_fix_prompt(inp: DeployFixInput) -> str:
    nfr = [{"id": r.id, "statement": r.statement} for r in inp.spec.non_functional]
    parts = ["## Non-functional requirements\n" + json.dumps(nfr, indent=1),
             "## Container configuration\n" + inp.config.model_dump_json(indent=1),
             f"## Start log (failed)\n```\n{inp.log[-6000:]}\n```"]
    for path, text in inp.files.items():
        parts.append(f"## src/{path}  (fix path: {path})\n```python\n{text}\n```")
    parts.append("## Task\nReturn the fix plan.")
    return "\n\n".join(parts)


def run_deploy_fix_agent(inp: DeployFixInput, project_dir: Path | None = None):
    from se_agents.test_agent import fix_plan_model_for   # same FixPlan model as P5
    agent = make_agent("Deployment Fixer", DEPLOY_FIX_INSTRUCTIONS)
    return run_structured_sync(agent, build_fix_prompt(inp), fix_plan_model_for(inp.allowed_paths),
                               project_dir)


def run_deploy_agent(inp: DeployInput, project_dir: Path | None = None) -> DeployConfig:
    agent = make_agent("DevOps Engineer", INSTRUCTIONS)
    return run_structured_sync(agent, build_prompt(inp), config_model_for(inp.code_plan.package),
                               project_dir)
