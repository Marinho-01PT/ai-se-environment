# ai-se-environment

An AI-assisted software engineering environment. LLM agents guide a developer through seven phases: requirements, UML design, design refinement, code generation, testing, deployment and maintenance. The developer approves each phase before the next one starts.

> Status: P1 (requirements), P2 (UML design as Mermaid diagrams) P3 (design review and refinement), P4 (Python code generation), P5 (generated tests with an automatic fix loop) and P6 (container deployment with start check) work end to end. P7 (maintenance) is not implemented yet.

## Requirements
- Python 3.12
- An OpenRouter API key (the course provides one per group, with a daily budget)

## Install
```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env      # then set OPENROUTER_API_KEY
python scripts/check_llm.py   # sends one test prompt; prints the reply
```

Set `LLM_CACHE=true` in `.env` to cache responses in `workspace/<project>/.llm_cache/`. This saves budget and makes demos reproducible.

## Run
```bash
streamlit run app/main.py
```
The app opens at http://localhost:8501. Create a project in the sidebar. Its artefacts are written to `workspace/<project>/`.

## Test
```bash
pytest
```

See [CLAUDE.md](CLAUDE.md) for the architecture and conventions.
