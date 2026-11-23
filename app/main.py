"""Streamlit UI: project selection, chat, phase gating and artefact tabs.

Run with:  streamlit run app/main.py
"""

from __future__ import annotations

import sys
from pathlib import Path

# `streamlit run app/main.py` puts app/ on sys.path; add the repo root so
# `core`, `se_agents` and `tools` are importable.
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import streamlit as st  # noqa: E402

from core import artefact_store  # noqa: E402
from core.config import get_settings  # noqa: E402
from core.orchestrator import PHASES, Orchestrator, PhaseStatus  # noqa: E402

st.set_page_config(page_title="AI-SE Environment", layout="wide")

settings = get_settings()

# ---------------------------------------------------------------- sidebar
with st.sidebar:
    st.title("AI-SE Environment")

    projects = artefact_store.list_projects()
    selected = st.selectbox(
        "Project",
        options=projects,
        index=None if not projects else 0,
        placeholder="No projects yet",
    )

    with st.form("new_project", clear_on_submit=True):
        new_name = st.text_input("New project name")
        if st.form_submit_button("Create project") and new_name:
            try:
                artefact_store.create_project(new_name)
                Orchestrator(artefact_store.project_dir(new_name.strip()))
                st.rerun()
            except ValueError as exc:
                st.error(str(exc))

    st.caption(f"Model: `{settings.model}`")
    if not settings.openai_api_key:
        st.warning("OPENAI_API_KEY not set (copy .env.example to .env).")

if not selected:
    st.info("Create or select a project in the sidebar to start.")
    st.stop()

orch = Orchestrator(artefact_store.project_dir(selected))

# ---------------------------------------------------------------- phases
with st.sidebar:
    st.subheader("Phases")
    for phase in PHASES:
        status = orch.status(phase)
        icon = "✅" if status is PhaseStatus.APPROVED else (
            "▶️" if phase == orch.current_phase else "⏳")
        st.write(f"{icon} **{phase.value}** {phase.title} · _{status.value}_")

    current = orch.current_phase
    if current is not None:
        if st.button(f"Approve {current.value} ({current.title})", type="primary"):
            orch.approve(current)
            st.rerun()
    else:
        st.success("All phases approved.")

# ---------------------------------------------------------------- main
st.header(selected)
phase_label = f"{current.value} {current.title}" if current else "complete"
st.caption(f"Current phase: {phase_label}")

chat_col, tabs_col = st.columns([2, 3])

with chat_col:
    st.subheader("Chat")
    history_key = f"chat::{selected}"
    st.session_state.setdefault(history_key, [])
    for msg in st.session_state[history_key]:
        with st.chat_message(msg["role"]):
            st.markdown(msg["content"])

    if prompt := st.chat_input("Message the assistant…"):
        st.session_state[history_key].append({"role": "user", "content": prompt})
        # Placeholder until agents are wired in.
        st.session_state[history_key].append(
            {"role": "assistant", "content": "_(Agents not implemented yet.)_"}
        )
        st.rerun()

with tabs_col:
    tab_names = ["Requirements", "Design", "Code", "Tests", "Deployment", "Traceability"]
    for tab, name in zip(st.tabs(tab_names), tab_names):
        with tab:
            st.info(f"{name} artefacts will appear here.")
