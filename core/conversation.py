"""Per-project chat history, persisted in workspace/<project>/conversation.json.

Messages are typed (`kind`) so the phase workflows can rebuild the agent input from the
history (e.g. which questions were asked and how they were answered).
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

FILE = "conversation.json"

Role = Literal["user", "assistant"]
Kind = Literal[
    "description",   # user: initial system description
    "questions",     # assistant: payload = QuestionsReply
    "answers",       # user: payload = {"answers": [str|None,...]} or {"free_text": str}
    "note",          # user: extra information outside a question round
    "feedback",      # user: regeneration feedback
    "requirements",  # assistant: payload = {"revision": int, ...}
    "edit",          # user: manual edit of requirements.md / a design diagram saved
    "request",       # user (P2): generate the design, payload = {"guidance": str|None}
    "design",        # assistant (P2/P3): payload = {"revision": int}
    "review",        # assistant (P3): design review, payload = {"design_revision": int}
    "plan",          # assistant (P4): code plan created, payload = {"files": int}
    "code",          # assistant (P4/P5): files generated, payload = {"files": [path, ...]}
    "test_run",      # assistant (P5): pytest result, payload = {"passed", "failed", "errors"}
    "fix",           # assistant (P5): one fix-loop round, payload = {"round": int}
    "deploy",        # assistant (P6): container configuration written, payload = {"port": int}
    "smoke",         # assistant (P6): build + smoke test result, payload = {"ok", "stage"}
    "impact",        # assistant (P7): impact analysis of a change request, payload = {"change"}
    "change",        # assistant (P7): change request applied/failed, payload = {"change", "status"}
    "drift",         # assistant (P7): drift check / resolution, payload = {"findings": int}
]


class Message(BaseModel):
    role: Role
    kind: Kind
    text: str
    phase: str = "P1"
    payload: dict[str, Any] = Field(default_factory=dict)
    ts: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="seconds"))


def load(project_dir: Path) -> list[Message]:
    path = Path(project_dir) / FILE
    if not path.exists():
        return []
    raw = json.loads(path.read_text(encoding="utf-8"))
    return [Message.model_validate(m) for m in raw.get("messages", [])]


def append(project_dir: Path, message: Message) -> Message:
    project_dir = Path(project_dir)
    project_dir.mkdir(parents=True, exist_ok=True)
    messages = load(project_dir) + [message]
    path = project_dir / FILE
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(
        json.dumps({"messages": [m.model_dump(mode="json") for m in messages]}, indent=2) + "\n",
        encoding="utf-8",
    )
    tmp.replace(path)
    return message
