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
core/code_flow.py      P4 workflow: file plan -> one call per file -> static check; regenerate
                       or edit single files
core/code_store.py     src/ files + codegen.json (plan, per-file status, static problems)
se_agents/code_agent.py    P4 plan/file models, checks, instructions, prompts
tools/ast_parser.py    static analysis of generated Python (interfaces, imports, REQ refs)
tools/frontend_check.py    HTML/JS wiring checks, html_interface (DOM contract), js_interface
core/test_flow.py      P5 workflow: test plan -> test files -> venv setup -> pytest run ->
                       auto-fix loop (triage: code or test wrong?)
core/test_store.py     tests/ files + testing.json (plan, file status, last run, fix rounds)
se_agents/test_agent.py    P5 test plan / test file / triage models, checks, prompts
tools/pytest_runner.py per-project venv (.venv) and pytest subprocess with JUnit parsing
core/deploy_flow.py    P6 workflow: deploy config -> rendered container files -> start check
                       (required) -> deployment fix -> optional Docker smoke test; deploy.json
se_agents/deploy_agent.py  P6 DeployConfig model/checks (kind web | cli), HTTP-server
                       detection, config + deployment-fix prompts
tools/docker_tools.py  render Dockerfile/compose/README/.dockerignore, static check,
                       local start check, docker build + smoke test
core/maintenance_flow.py   P7 workflow: change requests (impact analysis -> apply through
                       requirements, design, code, tests -> verify) and drift resolution
se_agents/maintenance_agent.py  P7 ImpactAnalysis model/checks, instructions, prompt
tools/drift.py         class diagram vs code drift detection, deterministic diagram update
tools/diagram_render.py    Mermaid syntax check, class-diagram parser, HTML rendering
tools/file_io.py       sandboxed read/write relative to the project dir (SandboxError)
core/artefact_store.py create/list projects, read/write artefacts under workspace/<project>/
core/traceability.py   REQ-ID -> use case -> class -> code file -> test file matrix,
                       persisted as traceability.json; impact_of() for P7
workspace/<project>/   generated artefacts (one folder per project)
docs/ai-log.md         log of AI assistance used while building this project
tests/                 tests for this tool itself (not generated project tests)
```

Data flow: UI → orchestrator (which phase is active) → phase agent → tools → artefact store → UI tabs.

### Phase gating rules (`core/orchestrator.py`)
- The current phase is the first phase that is not yet approved. Only the current phase can be approved.
- `reopen(phase)` sets that phase and every later phase back to `draft`. It is used for refinement (P3) and for change propagation (P7).
- State lives in `workspace/<project>/state.json`. Writes go through the orchestrator only.
- A phase can only be approved once its `REQUIRED_ARTEFACTS` exist. For P1 these are `requirements.json` and `requirements.md`; for P2 `design/design.json` and the four `design/*.mmd`; for P3 `design/review.json`; for P4 `codegen.json`; for P5 `testing.json`; for P6 `deploy.json` and the Dockerfile/compose file; for P7 `maintenance.json`. `GATE_CHECKS` adds conditions beyond files (P3: every suggestion decided and accepted ones applied; P4: all files generated, no static problems; P5: all test files written and a green run of exactly the current src/ and tests/; P6: no static problems, a passed start check and green tests of the current files, no failed smoke test of the current files; P7: no open change request, a drift check of the current design and code without undecided findings, and the P5/P6 checks).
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

### P4 Code generation
- **Target:** always Python. Backend classes become Python modules; browser/UI classes become JavaScript classes under `<package>/static/` (plus `index.html`), served by the backend. Web framework: the one named in the design, else FastAPI (`flask` or `fastapi`).
- **Plan** (`code_flow.create_plan`, needs P3 approved; one structured call, `se_agents/code_agent.run_plan_agent`): `CodePlan` with package, framework, entrypoint (`<package>/__main__.py`), run command, pip dependencies and `files` (path relative to `src/`, purpose, classes, req_ids, depends_on). `plan_model_for(class_names)` rejects plans that miss a class, place one twice or name unknown ones; `plan_problems` rejects unsafe paths, files outside the package, unknown depends_on, cycles and a missing framework dependency. The plan asks for `create_app(...)` taking the storage path, so P5 tests can use a temp path.
- **Files** (`generate_pending`): one plain-text call per file in dependency order (`CodePlan.order`), reply = one fenced block (`extract_code` prefers the file's language). The prompt contains the requirements with acceptance criteria, the design (class/sequence/deployment Mermaid + class trace), the plan and the **interfaces** (`tools/ast_parser.interface`, signatures only) of the files it depends on. `file_problems` checks Python syntax, planned classes defined (JS: `class Name`), HTML has `<html>`; one repair call, then `CodeGenerationError` (an `LLMError`). Every valid file is saved at once, so an error only stops the loop; calling it again continues. `limit=1` generates the next file only.
- **Storage** (`core/code_store.py`): files under `src/`, `__init__.py` for package folders and `src/requirements.txt` written automatically; `codegen.json` in the project root holds the plan, design/requirements revisions, per-file status (pending/generated/edited, sha256) and the problems of the last static check (`check`: file problems + `internal_import_problems`).
- **Changes:** `replan_with_feedback` keeps files whose path and classes are unchanged and deletes files no longer planned; `regenerate_file` (current content + feedback; logged as kind "note" so it doesn't mark the plan pending); `save_file_edit` (checked like generated code, `CodeEditError`). Changing approved code reopens P4. `is_stale` compares the design revision.
- **Gate:** `REQUIRED_ARTEFACTS[P4] = codegen.json` plus `GATE_CHECKS[P4]`: no pending files and no static check problems.
- **Frontend wiring** (`tools/frontend_check.py`): every JS file is a classic script (IIFE publishing on `window`), no ES modules. `wire_frontend` makes the HTML page the DOM contract: pages are generated first (they must load every planned script with `<script src>`, checked per file via `unloaded_scripts` → repair round), and every JS/CSS file depends on the pages and gets `html_interface` (all element ids + loaded scripts) instead of the raw HTML. JS dependencies get `js_interface` (classes, methods, `window.X =` globals). Once all files exist, `frontend_problems` checks that every `<script src>`/stylesheet exists, no CDN is used and every planned script is loaded by a page. Applied to stored plans too (`_file_input`).
- Generated code is never executed in P4 (only parsed); P5 runs it in tests. The browser frontend is not covered by P5 (Python only).

### P5 Testing
- **Plan** (`test_flow.create_plan`, needs P4 approved; one structured call): `TestPlan` with exactly one `tests/conftest.py` (kind "fixtures": app factory on `tmp_path`, test client), acceptance files per use case (Given/When/Then through the framework test client) and unit files for domain/services. `plan_model_for_tests` requires every functional REQ in an acceptance file, known REQ ids and targets that are planned code files. The prompt includes the interfaces of the app factory and API modules.
- **Test files** (`generate_pending`): one call per file, conftest first. The prompt contains the file's requirements (with acceptance criteria), the interfaces of its targets (+ app/API for acceptance tests) and the conftest. `check_test_file`: syntax, at least one `def test_`, every planned REQ id referenced (docstrings start with the id), imports of the project package resolve against src/. One repair call, then `TestGenerationError`.
- **Environment** (`setup_environment`, explicit button only, because it downloads the plan's packages from PyPI): `tools/pytest_runner.ensure_venv` creates `workspace/<project>/.venv` (gitignored) with `src/requirements.txt` + pytest (+ httpx for FastAPI); a stamp file skips reinstalling unchanged requirements.
- **Run** (`run_tests`): `python -m pytest tests` in that venv as a subprocess (cwd = project, `PYTHONPATH=src`, no bytecode, no cache, 300 s timeout), results parsed from JUnit XML. Stored in `testing.json` with a fingerprint (`file_io.fingerprint`) of src/ and tests/.
- **Fix loop** (`auto_fix`, at most `MAX_FIX_ROUNDS = 3`): triage call (`FixPlan`: analysis + at most 5 fixes, each file once, target "test" for tests/ and "code" otherwise, only known paths) with the failures, the failing test files, the code files named in the tracebacks and the tests' targets; then each named file is regenerated with the fix instructions (code through the P4 file agent, status "edited", static check re-run; tests status "fixed"); then the tests run again. Stops when green. Every round is stored and posted to the chat.
- Code changed by P5 does not reopen P4 (P5 owns it, like P3 owns design refinement); changing tests or code after P5 approval reopens P5.
- **Gate:** `REQUIRED_ARTEFACTS[P5] = testing.json` plus `GATE_CHECKS[P5]`: no pending test files, last run green and its fingerprint equals the current src/ + tests/.
- Names starting with `test`/`Test` in production modules get `__test__ = False` (or are named `check_test_file`, `plan_model_for_tests`) so pytest does not collect them when tests import them.

### P6 Deployment
- **Config** (`deploy_flow.create_config`, needs P5 approved; one structured call): `DeployConfig` with `kind` "web" or "cli", an exec-form start command `["python", "-m", <package>, ...]`, env vars the entrypoint really reads and `data_dir` for persistent data.
  - "web": port, health-check path, `local_only` + reason. `config_problems`: the app must listen on 0.0.0.0 inside the container and the port is passed to it.
  - "cli" (a command-line tool, e.g. `python -m todo add "milk"`): no port; `smoke_commands` (argument lists run in order, e.g. `[["add", "smoke test"], ["list"]]`) and an optional `smoke_expect` text for the last output.
  - Both: the data path points into `data_dir`, no secret-like variables with values.
  - **web or cli:** `http_server_modules` scans src/ for web-server imports (flask, fastapi, uvicorn, http.server, ...). The result goes into the prompt, and `config_model_for(package, http_server=False)` rejects "web" (repair retry). This stops the agent from inventing `--host/--port` options for a CLI.
  - The prompt contains the NFRs, assumptions, deployment diagram, HTTP-server finding, entrypoint source, app factory interface and requirements.txt.
- **Rendering** (`tools/docker_tools.render_all`, fixed templates, no LLM): `deploy/Dockerfile` (python:3.12-slim, deps layer first, non-root user owning `data_dir`, VOLUME; web: EXPOSE, HEALTHCHECK, exec-form CMD; cli: exec-form ENTRYPOINT and no CMD, so `docker compose run --rm app list` appends the command), `deploy/docker-compose.yml` (build context `..`, named volume; web: port `127.0.0.1:P:P` when `local_only` and a restart policy; cli: no ports, no restart), `deploy/README.md` (cli: `run --rm` examples), `.dockerignore` (allow-list: only `src/`).
- **Static check** (`check_files`, also for manual edits of Dockerfile/compose): FROM first with a pinned tag, non-root USER, no remote ADD, deps from src/requirements.txt, no secret-like ENV; web: HEALTHCHECK, EXPOSE, exec-form CMD running the package; cli: exec-form ENTRYPOINT running the package. Compose builds from `..` and mounts the volume; web: publishes the port (on 127.0.0.1 when `local_only`); cli: publishes no ports. `src/<package>/__main__.py` exists.
- **Start check** (required, no Docker; runs after every config change): `local_start_check` runs the container's start command in the P5 venv with the same arguments and env (free port, temporary data folder) and GETs the health-check path. It caught the real case where generated code refused to bind 0.0.0.0 because of a loopback NFR. For "cli", `local_cli_check` runs start command + each smoke command in order on one temporary data folder; it passes when every command exits 0 and the last output contains `smoke_expect`. Port and data path are substituted by `adapt_start_value` (port only as a whole value or after `:`/`=`, never inside the data path).
- **Deployment fix** (`fix_for_deployment`): one structured call (`DEPLOY_FIX_INSTRUCTIONS`, reuses P5's `FixPlan`, code files only) with the failure log and the entrypoint/app/traceback files; the named files are regenerated through the P4 file agent, then the P5 test suite and the start check run again. P5 stays approved; code changes are owned by P6.
- **Smoke test** (optional button, needs a running Docker engine): `build_and_smoke` = docker build, temporary container on a free 127.0.0.1 port, HTTP GET, logs, cleanup; for "cli" each smoke command runs via `docker run --rm` on a temporary named volume at `data_dir`, which is removed afterwards. A failed smoke test of the current files blocks approval; "Docker not running" does not.
- **Gate:** `REQUIRED_ARTEFACTS[P6]` = deploy.json, Dockerfile, compose; `GATE_CHECKS[P6]`: no static problems, passed start check with the current fingerprint of src/ + deploy/, P5's checks on the current code (green run), no failed current smoke test.

### P7 Maintenance
- **Ownership rule across phases:** a later phase may change earlier artefacts without reopening the earlier phase (P3 the design, P5/P6 the code, P7 everything); its own gate then re-checks the result. Only changing a phase's own artefacts after its approval reopens it.
- **Change requests** (`maintenance_flow`, needs P6 approved): `analyse_change` = one structured call (`ImpactAnalysis`: requirement changes add/modify/remove, design changes, affected classes, EXISTING code and test files with instructions, risks). `analysis_model_for` rejects unknown ids, classes and paths, and demands code and test files for behaviour changes. The prompt contains the traceability matrix (`traceability.save_matrix`).
- `apply_change` runs the steps requirements (requirements agent with the change as feedback, no questions, stable ids; new ids recorded) -> design (design agent) -> code (one call per named file via the P4 file agent) -> tests (new requirement ids are added to the first named test file in the test plan, then one call per named test file) -> verify (test run, fix loop if red, start check if P6 exists, drift check). Each step is stored; after an error `apply_change` resumes at the failed step. `discard_change` for analysed/failed requests.
- **Drift** (`tools/drift.py`, no LLM): for every backend class of the class diagram (JS/frontend classes skipped): missing class, public methods and attributes missing in the code or extra in the code (properties count as attributes, ALL_CAPS constants and private names are ignored), plus public code classes the diagram lacks. The developer sets a resolution per finding (or for all undecided): "diagram" -> `apply_to_diagram` edits the Mermaid deterministically (and `design_store.update_classes` keeps the class trace in sync), "code" -> one code-agent call per file, then tests and start check, "ignore" (kept across later checks).
- **Gate:** `REQUIRED_ARTEFACTS[P7] = maintenance.json` plus `GATE_CHECKS[P7]`: no change request in analysed/applying/failed, a drift check with the current fingerprint of src/ + design/ and no undecided finding, P5's checks, and P6's start/static checks if deployed. Approving P7 completes all phases; a new change request reopens P7.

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
- Unit tests must not hit the network or spend budget (an autouse fixture in `tests/conftest.py` makes any real LLM call fail). Use the `fake_llm` fixture (`tests/conftest.py`), which scripts the replies of `core.llm._call_agent` and records the prompts, so tests go through the real `run_structured`. UI tests drive `app/main.py` with `streamlit.testing.v1.AppTest` (`tests/test_app_p1.py` … `test_app_p7.py`). `tests/conftest.py` has `spec_reply()` and a matching `design_reply()`; `tests/codegen_fixtures.py` has a matching code plan and file replies.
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
On Windows activate with `.venv\Scripts\Activate.ps1` (create the venv with `py -3.12 -m venv .venv`).
