"""Shared fixtures: a scripted fake LLM (no network, no budget) and reply builders."""

from __future__ import annotations

import copy
import json

import pytest

from core import llm


class FakeLLM:
    """Replaces core.llm._call_agent. Each call pops the next scripted reply (str/dict/exception)
    and records the prompt, so tests exercise the real run_structured path."""

    def __init__(self) -> None:
        self.replies: list = []
        self.prompts: list[str] = []

    def script(self, *replies) -> FakeLLM:
        self.replies.extend(replies)
        return self

    async def __call__(self, agent, prompt: str) -> str:
        self.prompts.append(prompt)
        if not self.replies:
            raise AssertionError("FakeLLM: unexpected extra LLM call")
        reply = self.replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return reply if isinstance(reply, str) else json.dumps(reply)


async def _no_real_llm(agent, prompt):
    raise AssertionError("A test tried to call the real LLM; use the fake_llm fixture.")


@pytest.fixture(autouse=True)
def _block_real_llm(monkeypatch):
    """Safety net: no test may spend budget, even if a fixture is undone by mistake."""
    monkeypatch.setattr(llm, "_call_agent", _no_real_llm)


@pytest.fixture
def fake_llm(monkeypatch, _block_real_llm) -> FakeLLM:
    fake = FakeLLM()
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setenv("LLM_CACHE", "false")
    monkeypatch.setattr(llm, "_client", None)
    monkeypatch.setattr(llm, "_call_agent", fake)
    monkeypatch.setattr(llm.asyncio, "sleep", _no_sleep)
    return fake


async def _no_sleep(_seconds):
    return None


@pytest.fixture
def project(tmp_path):
    d = tmp_path / "demo"
    d.mkdir()
    return d


# ---------------------------------------------------------------- reply builders
def questions_reply(n: int = 2) -> dict:
    topics = ["users_roles", "persistence", "ui", "data", "constraints", "edge_cases"]
    return {
        "status": "questions",
        "understanding": "A to-do list application.",
        "questions": [
            {
                "topic": topics[i % len(topics)],
                "question": f"Question number {i + 1}?",
                "reason": f"Reason {i + 1}.",
                "default_assumption": f"Default assumption number {i + 1} about the system",
            }
            for i in range(n)
        ],
    }


def fr(rid, title, statement, actors=("User",), priority="must"):
    return {
        "id": rid,
        "title": title,
        "statement": statement,
        "actors": list(actors),
        "priority": priority,
        "rationale": "Needed for the MVP.",
        "acceptance_criteria": [
            {"given": "a logged-in user", "when": f"they use '{title}'", "then": "it works"}
        ],
    }


def nfr(rid, title, statement, category="performance"):
    return {
        "id": rid,
        "title": title,
        "category": category,
        "statement": statement,
        "acceptance_criteria": [
            {"given": "1000 tasks", "when": "the list opens", "then": "it renders within 1 s"}
        ],
    }


BASE_FRS = [
    fr("REQ-001", "Create task", "The system shall allow a user to create a task with a title."),
    fr("REQ-002", "Complete task", "The system shall allow a user to mark a task as completed."),
    fr("REQ-003", "Delete task", "The system shall allow a user to delete one of their tasks."),
]


USE_CASE_DIAGRAM = """flowchart LR
  User["Actor: User"]
  subgraph System["To-do app"]
    UC01(["UC-01 Create task"])
    UC02(["UC-02 Complete task"])
    UC03(["UC-03 Delete task"])
  end
  User --> UC01
  User --> UC02
  User --> UC03
"""

CLASS_DIAGRAM = """classDiagram
  class Task {
    +int id
    +str title
    +bool done
    +complete() None
  }
  class TaskService {
    +create_task(title: str) Task
    +complete_task(task_id: int) Task
    +delete_task(task_id: int) None
  }
  class TaskRepository {
    +save(task: Task) Task
    +delete(task_id: int) None
  }
  TaskService --> TaskRepository : uses
  TaskRepository --> Task : stores
"""

SEQUENCE_DIAGRAM = """sequenceDiagram
  actor User
  participant S as TaskService
  participant R as TaskRepository
  Note over User,R: UC-01 Create task (REQ-001)
  User->>S: create_task(title)
  alt empty title
    S-->>User: ValidationError
  else valid
    S->>R: save(task)
    R-->>S: Task
    S-->>User: Task
  end
"""

DEPLOYMENT_DIAGRAM = """flowchart TB
  subgraph Laptop["User's laptop"]
    Browser["Web browser"]
    subgraph Server["Python process"]
      API["REST API"]
    end
    DB[("SQLite tasks.db")]
  end
  Browser -->|"HTTP/JSON"| API
  API -->|"SQL"| DB
"""


def design_reply(**overrides) -> dict:
    reply = {
        "summary": "Layered web app: REST API, service layer, SQLite repository.",
        "use_cases": [
            {"id": "UC-01", "name": "Create task", "actors": ["User"], "req_ids": ["REQ-001"]},
            {"id": "UC-02", "name": "Complete task", "actors": ["User"], "req_ids": ["REQ-002"]},
            {"id": "UC-03", "name": "Delete task", "actors": ["User"], "req_ids": ["REQ-003"]},
        ],
        "classes": [
            {"name": "Task", "responsibility": "A to-do item.", "req_ids": ["REQ-001"]},
            {"name": "TaskService", "responsibility": "Task use cases.",
             "req_ids": ["REQ-001", "REQ-002", "REQ-003"]},
            {"name": "TaskRepository", "responsibility": "Persists tasks.", "req_ids": ["NFR-001"]},
        ],
        "use_case_diagram": USE_CASE_DIAGRAM,
        "class_diagram": CLASS_DIAGRAM,
        "sequence_diagram": SEQUENCE_DIAGRAM,
        "deployment_diagram": DEPLOYMENT_DIAGRAM,
    }
    reply.update(overrides)
    return copy.deepcopy(reply)


def spec_reply(functional=None, non_functional=None, assumptions=None) -> dict:
    return copy.deepcopy({
        "status": "requirements",
        "summary": "A simple to-do list for a single user.",
        "actors": [{"name": "User", "description": "Person managing their own tasks."}],
        "functional": BASE_FRS if functional is None else functional,
        "non_functional": (
            [nfr("NFR-001", "List latency",
                 "The system shall render the task list within 1 s for 1000 tasks.")]
            if non_functional is None else non_functional
        ),
        "assumptions": (
            [{"text": "Single user, local storage.", "source": "inferred", "related": ["REQ-001"]}]
            if assumptions is None else assumptions
        ),
        "out_of_scope": ["Collaboration between users"],
    })
