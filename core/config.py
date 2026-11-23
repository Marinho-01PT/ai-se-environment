"""Runtime configuration loaded from .env (never hard-code secrets)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parent.parent

load_dotenv(REPO_ROOT / ".env")


@dataclass(frozen=True)
class Settings:
    openai_api_key: str | None
    model: str
    workspace_dir: Path


def get_settings() -> Settings:
    workspace = Path(os.getenv("WORKSPACE_DIR", "workspace"))
    if not workspace.is_absolute():
        workspace = REPO_ROOT / workspace
    return Settings(
        openai_api_key=os.getenv("OPENAI_API_KEY") or None,
        model=os.getenv("OPENAI_MODEL", "gpt-4.1"),
        workspace_dir=workspace,
    )
