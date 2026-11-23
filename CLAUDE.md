# CLAUDE.md

University project: an **AI-assisted software engineering environment**. It is a multi-agent, LLM-based tool that takes a developer through seven phases. The developer reviews, edits and approves each phase before the next one starts.

| Phase | Name | Agent | Main artefacts |
|---|---|---|---|
| P1 | Requirements | `se_agents/requirements_agent.py` | `requirements.md` (asks clarifying questions, assigns `REQ-001`… IDs) |
| P2 | UML design | `se_agents/design_agent.py` | `design/use_case.mmd`, `class.mmd`, `sequence.mmd`, `deployment.mmd` (Mermaid) |
| P3 | Design refinement | `se_agents/design_agent.py` | updated `design/*.mmd` (iterative loop with the developer) |
| P4 | Code generation | `se_agents/code_agent.py` | `src/` generated from the approved design |
| P5 | Testing | `se_agents/test_agent.py` | `tests/` derived from requirements/use cases; run, then a fix loop |
| P6 | Deployment | `se_agents/deploy_agent.py` | `deploy/Dockerfile`, `deploy/docker-compose.yml` |
| P7 | Maintenance | `se_agents/maintenance_agent.py` | propagates changes across all artefacts; detects drift between code and the class diagram |

## Stack
Python 3.12 · OpenAI Agents SDK (`openai-agents`, imported as `agents`) · Streamlit · Mermaid · pytest.

**LLM provider: OpenRouter** (`https://openrouter.ai/api/v1`). The default model is `deepseek/deepseek-v4.1-flash-1017`. The course disabled OpenAI keys, and each group gets a **daily budget**, so treat LLM calls as a scarce resource.
Configuration comes from `.env`: `OPENROUTER_API_KEY`, `OPENAI_MODEL`, `LLM_CACHE` and `WORKSPACE_DIR`. See `.env.example`.

## Architecture
```
app/main.py            Streamlit UI: sidebar (project + phase gate), chat, artefact tabs
se_agents/             one module per agent (NOT "agents/": that name would shadow the SDK)
tools/                 functions agents can call: diagram_render, pytest_runner,
                       docker_tools, file_io (sandboxed to workspace), ast_parser
core/config.py         loads .env -> Settings (api key, model, base url, cache flag, workspace dir)
core/llm.py            the ONLY way to call the LLM: OpenRouter client setup, make_agent,
                       run_text / run_structured (+ _sync variants), retries, cache
scripts/check_llm.py   one-prompt smoke test to verify the key/model work
core/orchestrator.py   phase state machine P1..P7, status draft/approved -> state.json
core/artefact_store.py create/list projects, read/write artefacts under workspace/<project>/
core/traceability.py   REQ-ID -> use case -> class -> code -> test links (traceability.json)
workspace/<project>/   generated artefacts (one folder per project)
docs/ai-log.md         log of AI assistance used while building this project
tests/                 tests for this tool itself (not generated project tests)
```

Data flow: UI → orchestrator (which phase is active) → phase agent → tools → artefact store → UI tabs.

### Phase gating rules (`core/orchestrator.py`)
- The current phase is the first phase that is not yet approved. Only the current phase can be approved.
- `reopen(phase)` sets that phase and every later phase back to `draft`. It is used for refinement (P3) and for change propagation (P7).
- State lives in `workspace/<project>/state.json`. Writes go through the orchestrator only.

### LLM layer (`core/llm.py`)
- **Setup:** `configure_llm()` creates an `AsyncOpenAI` client for OpenRouter and registers it with the SDK as the default client. It also selects the `chat_completions` API and disables tracing.
  - The client's own retries are off (`max_retries=0`). Retrying happens only in this layer.
- **Creating agents:** always use `make_agent(name, instructions, tools=...)`.
  - It passes an `OpenAIChatCompletionsModel` object, not a model string. The SDK reads `deepseek/...` as a provider prefix and fails with "Unknown prefix".
- **Structured output:** never use the SDK's `output_type`, because DeepSeek may not support strict `json_schema`. Use `run_structured(agent, prompt, PydanticModel, project_dir)`.
  - It adds the JSON schema to the prompt, extracts the JSON from the reply and validates it.
  - On a validation error it retries once, passing the error back to the model. If that also fails it raises `StructuredOutputError`.
- **Errors:**
  - Transient errors are retried with exponential backoff and jitter, honouring `Retry-After`. These are connection errors, timeouts, 5xx and 429. The limit is `MAX_ATTEMPTS = 4`.
  - HTTP 402 (daily budget used up) is raised at once as `LLMBudgetError`. So is a 429 that persists through all attempts.
  - Every error is an `LLMError` with a `.user_message`. The UI catches `LLMError` and shows that message with `st.error`, never a traceback.
- **Cache:** with `LLM_CACHE=true`, replies are stored in `workspace/<project>/.llm_cache/<sha256>.json`. The key is a hash of the model, agent name, instructions and prompt.
  - The cache is used only when a `project_dir` is passed. The folder is gitignored.
  - Use it during development and for reproducible demos. Delete the folder to force fresh calls.
- **Sync vs async:** Streamlit code calls the `*_sync` functions. They run on one long-lived background event loop, so the shared async client always stays on the same loop.

## Conventions
- Never commit `.env` or API keys. Read every setting through `core.config.get_settings()`. Never call `os.getenv` anywhere else.
- Never hard-code the model name. Use `Settings.model`.
- Never call `Runner.run` or the OpenAI client directly. Go through `core.llm`.
- Unit tests must not hit the network or spend budget. Monkeypatch `core.llm._call_agent`, as `tests/test_llm.py` does.
- Agents write only inside `workspace/<project>/`, and they write through `tools/file_io` / `core/artefact_store`.
- Diagrams are Mermaid source in `.mmd` files. Keep them parseable, since P7 drift detection relies on that.
- Every requirement has a stable ID (`REQ-001`). Use cases, code and tests reference these IDs so that traceability works.
- Use type hints, `from __future__ import annotations`, and `pathlib.Path`, and keep functions small.
- Tests: `pytest` from the repo root (`pytest.ini` sets `pythonpath = .`).
- Log notable AI-assisted work in `docs/ai-log.md`.

## Commands
```bash
source .venv/bin/activate
pip install -r requirements.txt
python scripts/check_llm.py   # verify OpenRouter key + model (spends one tiny call)
streamlit run app/main.py
pytest
```
