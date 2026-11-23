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


@pytest.fixture
def fake_llm(monkeypatch) -> FakeLLM:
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
