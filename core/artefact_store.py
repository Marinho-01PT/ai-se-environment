"""Artefact store: read/write generated artefacts under workspace/<project>/.

Layout of a project workspace:
    requirements.md
    design/*.mmd          (use_case, class, sequence, deployment)
    src/                  generated code
    tests/                generated tests
    deploy/               Dockerfile, docker-compose.yml
    traceability.json
    state.json            (owned by core.orchestrator)
"""

from __future__ import annotations

from pathlib import Path

from core.config import get_settings

PROJECT_SUBDIRS = ("design", "src", "tests", "deploy")


def workspace_root() -> Path:
    root = get_settings().workspace_dir
    root.mkdir(parents=True, exist_ok=True)
    return root


def list_projects() -> list[str]:
    return sorted(
        p.name for p in workspace_root().iterdir() if p.is_dir() and not p.name.startswith(".")
    )


def create_project(name: str) -> Path:
    """Create an empty project workspace (idempotent)."""
    name = name.strip()
    if not name or not all(c.isalnum() or c in "-_" for c in name):
        raise ValueError("Project name must be non-empty and use only letters, digits, '-' or '_'.")
    project_dir = workspace_root() / name
    for sub in PROJECT_SUBDIRS:
        (project_dir / sub).mkdir(parents=True, exist_ok=True)
    return project_dir


def project_dir(name: str) -> Path:
    return workspace_root() / name


# TODO: read/write helpers per artefact type (requirements, diagrams, code, tests, deploy)
