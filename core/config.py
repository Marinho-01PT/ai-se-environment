"""Runtime configuration loaded from .env (never hard-code secrets)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parent.parent

load_dotenv(REPO_ROOT / ".env")

DEFAULT_MODEL = "deepseek/deepseek-v4.1-flash-1017"
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"

_TRUTHY = {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    openrouter_api_key: str | None
    model: str
    base_url: str
    workspace_dir: Path
    llm_cache: bool


def get_settings() -> Settings:
    workspace = Path(os.getenv("WORKSPACE_DIR", "workspace"))
    if not workspace.is_absolute():
        workspace = REPO_ROOT / workspace
    return Settings(
        openrouter_api_key=os.getenv("OPENROUTER_API_KEY") or None,
        model=os.getenv("OPENAI_MODEL") or DEFAULT_MODEL,
        base_url=OPENROUTER_BASE_URL,
        workspace_dir=workspace,
        llm_cache=os.getenv("LLM_CACHE", "false").strip().lower() in _TRUTHY,
    )
