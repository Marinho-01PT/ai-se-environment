"""Tests for core.llm without network: _call_agent is replaced by a scripted fake."""

import asyncio

import httpx2 as httpx  # transport used by openai>=3
import openai
import pytest
from pydantic import BaseModel

from core import llm


class Req(BaseModel):
    id: str
    text: str


class FakeAgent:
    name = "fake"
    model = "test-model"
    instructions = "be helpful"


def script(monkeypatch, *outcomes):
    """Make _call_agent return/raise the given outcomes in order; record prompts."""
    calls: list[str] = []
    queue = list(outcomes)

    async def fake(agent, prompt):
        calls.append(prompt)
        item = queue.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    monkeypatch.setattr(llm, "_call_agent", fake)
    monkeypatch.setattr(llm.asyncio, "sleep", _no_sleep)
    return calls


async def _no_sleep(_s):
    return None


def api_error(status: int) -> openai.APIStatusError:
    request = httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions")
    response = httpx.Response(status, request=request)
    return openai.APIStatusError("boom", response=response, body=None)


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def cache_off(monkeypatch):
    monkeypatch.setenv("LLM_CACHE", "false")


# ---- structured output -------------------------------------------------
def test_structured_parses_fenced_json(monkeypatch):
    script(monkeypatch, 'Sure!\n```json\n{"id": "REQ-001", "text": "Login"}\n```')
    out = run(llm.run_structured(FakeAgent(), "go", Req))
    assert out == Req(id="REQ-001", text="Login")


def test_structured_retries_once_with_validation_error(monkeypatch):
    calls = script(monkeypatch, '{"id": "REQ-001"}', '{"id": "REQ-001", "text": "Login"}')
    out = run(llm.run_structured(FakeAgent(), "go", Req))
    assert out.text == "Login"
    assert len(calls) == 2
    assert "failed validation" in calls[1] and "text" in calls[1]


def test_structured_gives_up_after_one_repair(monkeypatch):
    script(monkeypatch, "not json", '{"id": 1}')
    with pytest.raises(llm.StructuredOutputError):
        run(llm.run_structured(FakeAgent(), "go", Req))


# ---- retries / errors --------------------------------------------------
def test_transient_errors_are_retried(monkeypatch):
    calls = script(monkeypatch, api_error(503), api_error(429), "hello")
    assert run(llm.run_text(FakeAgent(), "hi")) == "hello"
    assert len(calls) == 3


def test_402_is_budget_error_without_retry(monkeypatch):
    calls = script(monkeypatch, api_error(402))
    with pytest.raises(llm.LLMBudgetError, match="402"):
        run(llm.run_text(FakeAgent(), "hi"))
    assert len(calls) == 1


def test_persistent_429_becomes_budget_error(monkeypatch):
    calls = script(monkeypatch, *[api_error(429)] * llm.MAX_ATTEMPTS)
    with pytest.raises(llm.LLMBudgetError, match="429"):
        run(llm.run_text(FakeAgent(), "hi"))
    assert len(calls) == llm.MAX_ATTEMPTS


def test_400_is_not_retried(monkeypatch):
    calls = script(monkeypatch, api_error(400))
    with pytest.raises(llm.LLMError):
        run(llm.run_text(FakeAgent(), "hi"))
    assert len(calls) == 1


# ---- cache -------------------------------------------------------------
def test_cache_replays_response(monkeypatch, tmp_path):
    monkeypatch.setenv("LLM_CACHE", "true")
    calls = script(monkeypatch, "first")
    assert run(llm.run_text(FakeAgent(), "hi", tmp_path)) == "first"
    assert run(llm.run_text(FakeAgent(), "hi", tmp_path)) == "first"
    assert len(calls) == 1
    assert len(list((tmp_path / ".llm_cache").glob("*.json"))) == 1


def test_cache_disabled_by_default(monkeypatch, tmp_path):
    calls = script(monkeypatch, "a", "b")
    run(llm.run_text(FakeAgent(), "hi", tmp_path))
    assert run(llm.run_text(FakeAgent(), "hi", tmp_path)) == "b"
    assert len(calls) == 2
    assert not (tmp_path / ".llm_cache").exists()


def test_sync_bridge(monkeypatch):
    script(monkeypatch, '{"id": "REQ-002", "text": "x"}')
    assert llm.run_structured_sync(FakeAgent(), "go", Req).id == "REQ-002"
