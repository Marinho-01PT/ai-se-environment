# ai-se-environment

An AI-assisted software engineering environment. LLM agents guide a developer through seven phases: requirements, UML design, design refinement, code generation, testing, deployment and maintenance. The developer approves each phase before the next one starts.

> Status: scaffolding only. The UI, the phase state machine and the project workspaces work; agent logic does not exist yet.

## Requirements
- Python 3.12
- An OpenAI API key

## Install
```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env      # then set OPENAI_API_KEY (and optionally OPENAI_MODEL)
```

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
