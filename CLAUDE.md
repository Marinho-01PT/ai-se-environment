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
core/orchestrator.py   phase state machine P1..P7, status draft/approved -> state.json,
                       approval gate (REQUIRED_ARTEFACTS per phase)
core/conversation.py   typed chat history per project -> conversation.json
core/requirements_flow.py   P1 workflow (UI-agnostic): description -> questions <-> answers
                       -> requirements; regenerate with feedback; save Markdown edits
core/requirements_store.py  requirements.json <-> requirements.md (render + parse), stable IDs
se_agents/requirements_agent.py  P1 pydantic models, agent instructions, prompt builder
core/design_flow.py    P2 workflow (UI-agnostic): generate design (+ guidance), regenerate
                       with feedback, retry, save a manually edited diagram
core/design_store.py   design/*.mmd (diagrams, source of truth) + design/design.json (trace)
se_agents/design_agent.py  P2 models (DesignReply), consistency checks, instructions, prompt
core/review_flow.py    P3 workflow: review (lint + LLM) -> decide per suggestion -> apply
                       accepted ones in one design-agent call; design/review.json
se_agents/design_review_agent.py  P3 review models (ReviewReply), instructions, prompt
tools/design_lint.py   deterministic cross-diagram checks (no LLM)
tools/diagram_render.py    Mermaid syntax check, class-diagram parser, HTML rendering
tools/file_io.py       sandboxed read/write relative to the project dir (SandboxError)
core/artefact_store.py create/list projects, read/write artefacts under workspace/<project>/
core/traceability.py   REQ-ID -> use case -> class -> code -> test links (matrix so far;
                       traceability.json persistence still TODO)
workspace/<project>/   generated artefacts (one folder per project)
docs/ai-log.md         log of AI assistance used while building this project
tests/                 tests for this tool itself (not generated project tests)
```

Data flow: UI → orchestrator (which phase is active) → phase agent → tools → artefact store → UI tabs.

### Phase gating rules (`core/orchestrator.py`)
- The current phase is the first phase that is not yet approved. Only the current phase can be approved.
- `reopen(phase)` sets that phase and every later phase back to `draft`. It is used for refinement (P3) and for change propagation (P7).
- State lives in `workspace/<project>/state.json`. Writes go through the orchestrator only.
- A phase can only be approved once its `REQUIRED_ARTEFACTS` exist. For P1 these are `requirements.json` and `requirements.md`; for P2 `design/design.json` and the four `design/*.mmd`; for P3 `design/review.json`. `GATE_CHECKS` adds conditions beyond files (P3: every suggestion decided and accepted ones applied).
- Changing an approved phase's artefacts (by editing or regenerating) reopens that phase, which resets every later phase to draft.

### P1 Requirements
- **Agent output:** `RequirementsAgentReply` is a discriminated union on `status`.
  - `QuestionsReply`: `understanding` plus 1–5 `ClarifyingQuestion`s, each with `topic`, `question`, `reason` and `default_assumption`.
  - `RequirementsReply`: `summary`, `actors`, `functional` (REQ), `non_functional` (NFR), `assumptions`, `out_of_scope`.
  - Every REQ and NFR has at least one Given/When/Then `AcceptanceCriterion`. Validators reject duplicate IDs and actors that are used but not declared.
- **Flow:** the steps are `submit_description`, `submit_answers`, `submit_message` (free chat, routed by `p1_state`), `generate_now`, `regenerate_with_feedback`, `retry` and `save_markdown_edit`.
  - Each step saves the developer's input before calling the LLM. After an `LLMError` the input is kept, the state becomes `READY_TO_GENERATE`, and the UI offers a Retry button.
- **No silent inventions:** a blank answer means "use the default assumption".
  - `_ensure_assumptions` adds each such default to `assumptions` (`source="unanswered_question"`) if the model left it out.
- **Question cap:** at most `MAX_QUESTION_ROUNDS = 3` question rounds per generation.
  - After that, and for "Generate now" and regeneration, the output model becomes `RequirementsReply` alone. A questions reply then fails validation and triggers the repair retry.
- **Source of truth:** `requirements.json` (`RequirementsDocument`), which holds the revision, `id_registry` and `changes`. `requirements.md` is rendered from it.
  - When the developer edits the Markdown, it is parsed back by `parse_markdown`. Invalid structure raises `RequirementsParseError` with a line number, and nothing is written.
  - `### NEW: Title` adds a requirement. Deleting a requirement retires its ID.
- **Stable IDs** (`assign_ids`):
  1. A model-provided ID is kept unless its content shares almost no words with the previous item that had that ID. This catches recycled IDs.
  2. Items without an ID are matched to previous items by Jaccard overlap of content words. Boilerplate and words common across the spec are ignored.
  3. Anything left gets the next number.
  4. Removed IDs are retired forever.
  - Every ID decision is listed in `RequirementsDocument.changes`, and the UI shows it.
  - Known limit: a full rewording with synonyms (e.g. "delete" → "remove", nothing else in common) gets a new ID, and that is logged in `changes`.

### P2 UML design
- **Input:** the approved requirements (P1 must be approved), optional developer guidance (`request` messages), the current design and pending feedback when revising.
- **Agent output:** `DesignReply` with `summary`, `use_cases` (`UC-01`… with actors and REQ/NFR ids), `classes` (name, responsibility, REQ/NFR ids) and the four Mermaid diagrams as strings.
- **Checks that trigger the repair retry** (one model validator, so all problems go back in one round):
  - every diagram passes `tools.diagram_render.check_mermaid` (header, no fences, balanced brackets/quotes, no unquoted brackets in labels, closed `subgraph`/`loop`/`alt`, parseable class diagram, no `;` in sequence messages);
  - every use case id appears in the use case diagram; `classes` and the class diagram name exactly the same classes;
  - `reply_model_for(spec)`: every referenced REQ/NFR id exists, every functional REQ is covered by a use case.
- **Use case diagram:** Mermaid has none, so it is a `flowchart LR` with actor nodes and stadium nodes `UC01(["UC-01 Name"])` inside a system `subgraph`.
- **Source of truth:** the `.mmd` files (the developer can edit them in the Design tab); `design/design.json` (`DesignDocument`) holds revision, `requirements_revision`, summary and trace metadata.
  - A manual edit is syntax-checked first; on `DiagramError` nothing is written and P2 is not reopened.
  - Trace problems after an edit, or after the requirements changed, are shown as warnings (`design_store.consistency_warnings`), not blocked. `design_flow.is_stale` compares `requirements_revision` with the current requirements revision.
- **Flow:** `generate_design`, `regenerate_with_feedback`, `submit_message` (routed by `p2_state`), `retry`, `save_diagram_edit`. Same error/retry pattern as P1. Once P1 is approved, the chat column works on P2.
- **Rendering:** `render_html` loads Mermaid 11 from the jsDelivr CDN in the browser (offline: only the source is shown) and waits until the frame is visible, because Streamlit lays out hidden tabs at 0 px.
- **Active design phase** (`design_flow.active_phase`): design changes belong to P2 until P2 is approved, then to P3. Messages get that phase, and a change reopens that phase if it was approved (P2 stays approved during refinement).
- **History:** every design revision is copied to `design/history/rev-NNN/` (`design_store.list_revisions`, `diff_revisions`); designs from before the history get their current revision saved on the next change.

### P3 Design refinement
- **Review** (`core/review_flow.run_review`, needs P2 approved): `tools/design_lint.py` runs free deterministic checks (sequence message → method declared on the receiving class, sequence participants are classes, isolated classes, untraced classes), then `se_agents/design_review_agent.py` makes one LLM call (`ReviewReply`: assessment + at most 8 suggestions with category, severity, proposed change). The lint findings go into the prompt so the model doesn't repeat them.
- Suggestions `S-01`… are stored in `design/review.json` (`ReviewDocument`), sorted by severity, each with `source` "check" or "review" and `status` open/accepted/rejected/applied.
- **Decide** (`decide`, no LLM): accept or reject each suggestion. **Apply** (`apply_accepted`): one design-agent call through `design_flow.regenerate_with_feedback` with all accepted suggestions; the feedback message carries their ids in `payload.suggestions`, and `sync_applied` marks them applied once a design revision follows (also after a retried call). Ids restart per review, so only feedback after the latest review counts.
- **Gate:** `REQUIRED_ARTEFACTS[P3] = design/review.json` plus `GATE_CHECKS[P3]` (no undecided and no accepted-but-unapplied suggestions). `Orchestrator.blockers(phase)` lists everything that blocks approval. A review older than the current design is only a warning (`is_outdated`).
- Free chat feedback in P3 also revises the design (phase "P3").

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
- Unit tests must not hit the network or spend budget. Use the `fake_llm` fixture (`tests/conftest.py`), which scripts the replies of `core.llm._call_agent` and records the prompts, so tests go through the real `run_structured`. UI tests drive `app/main.py` with `streamlit.testing.v1.AppTest` (`tests/test_app_p1.py`, `test_app_p2.py`, `test_app_p3.py`). `tests/conftest.py` has `spec_reply()` and a matching `design_reply()`.
- Workflow logic belongs in `core/*_flow.py`, never in `app/main.py`. The UI only calls flow functions and displays the results.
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
