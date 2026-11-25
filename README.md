# ai-se-environment

An AI-assisted software engineering environment. LLM agents guide a developer through seven phases: requirements, UML design, design refinement, code generation, testing, deployment and maintenance. The developer approves each phase before the next one starts.

> Status: all seven phases work end to end: P1 requirements, P2 UML design (Mermaid), P3 design review and refinement, P4 Python code generation, P5 generated tests with an automatic fix loop, P6 container deployment with a start check, P7 change requests and drift detection.

## Requirements
- Python 3.12
- An OpenRouter API key (the course provides one per group, with a daily budget)
- Optional: Docker Desktop, for the build and smoke test in P6

## Install

macOS / Linux:
```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env          # then set OPENROUTER_API_KEY
python scripts/check_llm.py   # sends one test prompt; prints the reply
```

Windows (PowerShell):
```powershell
py -3.12 -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env   # then set OPENROUTER_API_KEY
python scripts\check_llm.py
```

Set `LLM_CACHE=true` in `.env` to cache responses in `workspace/<project>/.llm_cache/`. This saves budget and makes demos reproducible.

## Run
```bash
streamlit run app/main.py
```
The app opens at http://localhost:8501. Create a project in the sidebar. Its artefacts are written to `workspace/<project>/`:

| Phase | Artefacts |
|---|---|
| P1 | `requirements.json`, `requirements.md` |
| P2/P3 | `design/*.mmd`, `design/design.json`, `design/review.json`, `design/history/` |
| P4 | `src/` (generated code), `codegen.json` |
| P5 | `tests/`, `testing.json`, `.venv/` (the project's own test environment) |
| P6 | `deploy/Dockerfile`, `deploy/docker-compose.yml`, `deploy/README.md`, `deploy.json` |
| P7 | `maintenance.json`, `traceability.json` |

LLM calls per phase (rough, for planning the daily budget): P1–P3 one call per step; P4 one plan call plus one per file; P5 one plan call, one per test file and up to 3 fix rounds; P6 one call (plus one per deployment fix); P7 one analysis call plus one per updated artefact.

## Test
```bash
pytest
```
The tests never call the real LLM (it is mocked; a safety net makes real calls fail).

See [CLAUDE.md](CLAUDE.md) for the architecture and conventions.
