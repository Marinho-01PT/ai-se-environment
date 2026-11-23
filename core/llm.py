"""LLM access layer: OpenRouter setup, retries, response cache, structured output.

Every agent call goes through this module:

    agent = make_agent("Requirements", instructions)
    reqs = run_structured_sync(agent, prompt, RequirementsDoc, project_dir=...)

Why not the SDK's `output_type`? It sends a strict `json_schema` response format, which
DeepSeek (via OpenRouter) may not support. Instead we put the schema in the prompt,
then parse and validate the reply ourselves, retrying once with the validation error.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import random
import re
import threading
from collections.abc import Awaitable, Callable, Coroutine
from pathlib import Path
from typing import Any, TypeVar

import openai
from agents import (
    Agent,
    OpenAIChatCompletionsModel,
    Runner,
    set_default_openai_api,
    set_default_openai_client,
    set_tracing_disabled,
)
from openai import AsyncOpenAI
from pydantic import BaseModel, ValidationError

from core.config import get_settings

T = TypeVar("T", bound=BaseModel)

MAX_ATTEMPTS = 4          # 1 call + 3 retries on transient errors
BASE_DELAY_S = 1.0
MAX_DELAY_S = 20.0
CACHE_DIRNAME = ".llm_cache"


# ---------------------------------------------------------------- errors
class LLMError(Exception):
    """An LLM call failed. `user_message` is safe to show in the UI."""

    def __init__(self, user_message: str):
        super().__init__(user_message)
        self.user_message = user_message


class LLMBudgetError(LLMError):
    """Daily budget exhausted (HTTP 402) or rate limit still hit after retries (HTTP 429)."""


class LLMConfigError(LLMError):
    """Missing or invalid configuration (e.g. no API key, HTTP 401)."""


class StructuredOutputError(LLMError):
    """The model did not return valid JSON for the schema, even after one repair attempt."""


# ---------------------------------------------------------------- setup
_client: AsyncOpenAI | None = None


def configure_llm() -> AsyncOpenAI:
    """Point the OpenAI Agents SDK at OpenRouter. Safe to call repeatedly."""
    global _client
    if _client is not None:
        return _client
    settings = get_settings()
    if not settings.openrouter_api_key:
        raise LLMConfigError(
            "OPENROUTER_API_KEY is not set. Copy .env.example to .env and add your key."
        )
    client = AsyncOpenAI(
        base_url=settings.base_url,
        api_key=settings.openrouter_api_key,
        max_retries=0,  # retries are handled by _with_retries below
    )
    set_default_openai_client(client, use_for_tracing=False)
    set_default_openai_api("chat_completions")
    set_tracing_disabled(True)
    _client = client
    return client


def make_agent(name: str, instructions: str, **kwargs: Any) -> Agent:
    """Create an Agent using the configured model. Do not pass `output_type`; use
    run_structured instead.

    The model is passed as an OpenAIChatCompletionsModel object, not a string: the SDK
    treats "deepseek/..." as a provider prefix and rejects it ("Unknown prefix").
    """
    if "output_type" in kwargs:
        raise ValueError("Use run_structured() instead of output_type (DeepSeek compat).")
    model = OpenAIChatCompletionsModel(model=get_settings().model, openai_client=configure_llm())
    return Agent(name=name, instructions=instructions, model=model, **kwargs)


def _model_name(agent: Agent) -> str:
    return str(getattr(agent.model, "model", agent.model))


# ---------------------------------------------------------------- error mapping
def _status(exc: BaseException) -> int | None:
    return getattr(exc, "status_code", None)


def _is_transient(exc: BaseException) -> bool:
    if isinstance(exc, (openai.APIConnectionError, openai.APITimeoutError)):
        return True
    status = _status(exc)
    return status == 429 or (status is not None and status >= 500)


def _retry_after(exc: BaseException) -> float | None:
    response = getattr(exc, "response", None)
    value = response.headers.get("retry-after") if response is not None else None
    try:
        return float(value) if value is not None else None
    except ValueError:
        return None


def _to_llm_error(exc: BaseException) -> LLMError:
    status = _status(exc)
    if status == 402:
        return LLMBudgetError(
            "The group's daily OpenRouter budget is used up (HTTP 402). "
            "Try again tomorrow, or enable LLM_CACHE=true to replay cached responses."
        )
    if status == 429:
        return LLMBudgetError(
            "OpenRouter rate limit reached (HTTP 429), still failing after retries. "
            "Wait a minute and try again; if it persists the daily limit may be exhausted."
        )
    if status == 401:
        return LLMConfigError("OpenRouter rejected the API key (HTTP 401). Check OPENROUTER_API_KEY.")
    if status is not None:
        return LLMError(f"LLM request failed (HTTP {status}): {exc}")
    return LLMError(f"LLM request failed: {exc}")


async def _with_retries(call: Callable[[], Awaitable[str]]) -> str:
    """Retry transient errors with exponential backoff + jitter; map failures to LLMError."""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            return await call()
        except LLMError:
            raise
        except Exception as exc:  # noqa: BLE001 - mapped below
            if attempt == MAX_ATTEMPTS or not _is_transient(exc):
                raise _to_llm_error(exc) from exc
            delay = _retry_after(exc) or min(MAX_DELAY_S, BASE_DELAY_S * 2 ** (attempt - 1))
            await asyncio.sleep(delay + random.uniform(0, 0.5))
    raise AssertionError("unreachable")


# ---------------------------------------------------------------- cache
def _cache_key(agent: Agent, prompt: str) -> str:
    payload = json.dumps(
        {"model": _model_name(agent), "agent": agent.name,
         "instructions": str(agent.instructions), "prompt": prompt},
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _cache_path(project_dir: Path | None, key: str) -> Path | None:
    if project_dir is None or not get_settings().llm_cache:
        return None
    return Path(project_dir) / CACHE_DIRNAME / f"{key}.json"


# ---------------------------------------------------------------- calls
async def _call_agent(agent: Agent, prompt: str) -> str:
    """Single raw call through the SDK (patched in tests)."""
    configure_llm()
    result = await Runner.run(agent, prompt)
    return str(result.final_output)


async def run_text(agent: Agent, prompt: str, project_dir: Path | None = None) -> str:
    """Run an agent and return its text reply (with retries and optional cache)."""
    key = _cache_key(agent, prompt)
    path = _cache_path(project_dir, key)
    if path is not None and path.exists():
        return json.loads(path.read_text(encoding="utf-8"))["output"]

    output = await _with_retries(lambda: _call_agent(agent, prompt))

    if path is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"agent": agent.name, "model": _model_name(agent),
                        "prompt": prompt, "output": output}, indent=2),
            encoding="utf-8",
        )
    return output


_JSON_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL | re.IGNORECASE)


def extract_json(text: str) -> str:
    """Pull a JSON object out of a reply that may contain code fences or prose."""
    fenced = _JSON_FENCE.search(text)
    if fenced:
        return fenced.group(1).strip()
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        return text[start : end + 1]
    return text.strip()


def _schema_instructions(model: type[BaseModel]) -> str:
    schema = json.dumps(model.model_json_schema(), indent=2)
    return (
        "\n\nRespond with ONLY a single JSON object (no prose, no markdown) that is valid "
        f"against this JSON Schema:\n{schema}"
    )


async def run_structured(
    agent: Agent, prompt: str, output_model: type[T], project_dir: Path | None = None
) -> T:
    """Ask for JSON matching `output_model`, validate it, and retry once with the error."""
    full_prompt = prompt + _schema_instructions(output_model)
    reply = await run_text(agent, full_prompt, project_dir)
    try:
        return output_model.model_validate_json(extract_json(reply))
    except ValidationError as err:
        error_text = str(err)

    repair_prompt = (
        f"{full_prompt}\n\nYour previous reply was:\n{reply}\n\n"
        f"It failed validation with this error:\n{error_text}\n\n"
        "Return a corrected JSON object only."
    )
    reply = await run_text(agent, repair_prompt, project_dir)
    try:
        return output_model.model_validate_json(extract_json(reply))
    except ValidationError as err:
        if (path := _cache_path(project_dir, _cache_key(agent, repair_prompt))) is not None:
            path.unlink(missing_ok=True)  # don't replay a known-bad reply
        raise StructuredOutputError(
            f"The model's reply did not match {output_model.__name__} after one repair "
            f"attempt: {err.error_count()} validation error(s)."
        ) from err


# ---------------------------------------------------------------- sync bridge
# Streamlit is synchronous. A single long-lived event loop keeps the shared AsyncOpenAI
# client bound to one loop (asyncio.run per call would close it between calls).
_loop: asyncio.AbstractEventLoop | None = None
_loop_lock = threading.Lock()


def _background_loop() -> asyncio.AbstractEventLoop:
    global _loop
    with _loop_lock:
        if _loop is None:
            _loop = asyncio.new_event_loop()
            threading.Thread(target=_loop.run_forever, daemon=True, name="llm-loop").start()
        return _loop


def run_sync(coro: Coroutine[Any, Any, T]) -> T:
    return asyncio.run_coroutine_threadsafe(coro, _background_loop()).result()


def run_text_sync(agent: Agent, prompt: str, project_dir: Path | None = None) -> str:
    return run_sync(run_text(agent, prompt, project_dir))


def run_structured_sync(
    agent: Agent, prompt: str, output_model: type[T], project_dir: Path | None = None
) -> T:
    return run_sync(run_structured(agent, prompt, output_model, project_dir))
