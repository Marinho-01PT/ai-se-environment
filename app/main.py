"""Streamlit UI: project selection, chat, phase gating and artefact tabs.

Run with:  streamlit run app/main.py
"""

from __future__ import annotations

import logging
import re
import sys
from collections.abc import Callable
from pathlib import Path

# `streamlit run app/main.py` puts app/ on sys.path; add the repo root so
# `core`, `se_agents` and `tools` are importable.
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import streamlit as st  # noqa: E402

from core import artefact_store, conversation, requirements_flow, requirements_store  # noqa: E402
from core.config import get_settings  # noqa: E402
from core.llm import LLMError  # noqa: E402
from core.orchestrator import PHASES, Orchestrator, Phase, PhaseError, PhaseStatus  # noqa: E402
from core.requirements_flow import P1State  # noqa: E402
from core.requirements_store import RequirementsParseError  # noqa: E402
from se_agents.requirements_agent import MAX_QUESTION_ROUNDS, QuestionsReply  # noqa: E402

log = logging.getLogger("aise.app")

st.set_page_config(page_title="AI-SE Environment", layout="wide")
settings = get_settings()


# ---------------------------------------------------------------- helpers
def flash(level: str, text: str) -> None:
    """Queue a message to show after the next rerun."""
    st.session_state.setdefault("flash", []).append((level, text))


def show_flash() -> None:
    for level, text in st.session_state.pop("flash", []):
        {"error": st.error, "warning": st.warning, "success": st.success}.get(level, st.info)(text)


def run_step(first_label: str, step: Callable, *args) -> None:
    """Run a P1 workflow step with a live status line; errors become st.error, never tracebacks."""
    with st.status(first_label, expanded=False) as status:
        try:
            result = step(project_dir, *args, progress=lambda m: status.update(label=m))
        except LLMError as exc:
            status.update(label="The agent call failed", state="error")
            flash("error", exc.user_message)
        except Exception as exc:  # noqa: BLE001 - shown to the user, logged with traceback
            log.exception("P1 step failed")
            status.update(label="Unexpected error", state="error")
            flash("error", f"Unexpected error: {exc}")
        else:
            status.update(label="Done", state="complete")
            if result.reopened:
                flash("warning", "P1 was approved and has been reopened (later phases reset to draft).")
            if result.document is not None:
                flash("success", f"Requirements revision {result.document.revision} written.")
    st.rerun()


def strip_comments(md: str) -> str:
    return re.sub(r"<!--.*?-->", "", md, flags=re.DOTALL)


def render_questions(q: QuestionsReply) -> None:
    st.markdown(f"**What I understood so far:** {q.understanding}")
    st.markdown("**Before I write the requirements, I need to clarify:**")
    for i, item in enumerate(q.questions, start=1):
        st.markdown(f"{i}. {item.question}  \n"
                    f"   <small>Why it matters: {item.reason}</small>", unsafe_allow_html=True)


def render_message(m: conversation.Message) -> None:
    role = "assistant" if m.role == "assistant" else "user"
    with st.chat_message(role):
        if m.kind == "questions":
            render_questions(QuestionsReply.model_validate(m.payload))
        elif m.kind == "feedback":
            st.markdown(f"**Feedback:** {m.text}")
        elif m.kind == "edit":
            st.caption(m.text)
        else:
            st.markdown(m.text)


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

    st.caption(f"Model: `{settings.model}` via OpenRouter"
               + (" · cache on" if settings.llm_cache else ""))
    if not settings.openrouter_api_key:
        st.warning("OPENROUTER_API_KEY not set (copy .env.example to .env).")

if not selected:
    st.info("Create or select a project in the sidebar to start.")
    st.stop()

project_dir = artefact_store.project_dir(selected)
orch = Orchestrator(project_dir)
current = orch.current_phase


def approve_button(phase: Phase, key: str) -> None:
    missing = orch.missing_artefacts(phase)
    if st.button(f"Approve {phase.value} ({phase.title})", type="primary", key=key,
                 disabled=not orch.can_approve(phase),
                 help=f"Missing: {', '.join(missing)}" if missing else None):
        try:
            orch.approve(phase)
            flash("success", f"{phase.value} approved.")
        except PhaseError as exc:
            flash("error", str(exc))
        st.rerun()


with st.sidebar:
    st.subheader("Phases")
    for phase in PHASES:
        status = orch.status(phase)
        icon = "✅" if status is PhaseStatus.APPROVED else (
            "▶️" if phase == current else "⏳")
        st.write(f"{icon} **{phase.value}** {phase.title} · _{status.value}_")
    if current is not None:
        approve_button(current, key="approve_sidebar")
    else:
        st.success("All phases approved.")

# ---------------------------------------------------------------- main
st.header(selected)
st.caption(f"Current phase: {f'{current.value} {current.title}' if current else 'complete'}")
show_flash()

p1_approved = orch.status(Phase.P1) is PhaseStatus.APPROVED
state = requirements_flow.p1_state(project_dir)
doc = requirements_store.load_document(project_dir)

chat_col, tabs_col = st.columns([2, 3])

with chat_col:
    st.subheader("Chat · P1 Requirements")
    status_line = {
        P1State.NEEDS_DESCRIPTION: "🟢 Waiting for your system description.",
        P1State.AWAITING_ANSWERS: (
            f"❓ Waiting for your answers (question round "
            f"{requirements_flow.question_rounds_used(project_dir)}/{MAX_QUESTION_ROUNDS})."),
        P1State.READY_TO_GENERATE: "⚠️ Your last input has not been processed yet.",
        P1State.HAS_REQUIREMENTS: (
            f"✅ Requirements revision {doc.revision if doc else '?'} ready."
            + (" P1 approved." if p1_approved else " Review them in the Requirements tab.")),
    }[state]
    st.caption(status_line)

    history = st.container(height=520)
    with history:
        for message in conversation.load(project_dir):
            render_message(message)

    if state is P1State.AWAITING_ANSWERS:
        pending = requirements_flow.pending_questions(project_dir)
        form_id = f"answers::{selected}::{len(conversation.load(project_dir))}"
        with st.form(form_id):
            st.markdown("**Your answers.** Leave a field blank to accept the shown assumption.")
            answers = [
                st.text_area(f"Q{i}. {q.question}", key=f"{form_id}::q{i}", height=68,
                             placeholder=f"Blank = assume: {q.default_assumption}", help=q.reason)
                for i, q in enumerate(pending.questions, start=1)
            ]
            c1, c2 = st.columns(2)
            submit = c1.form_submit_button("Submit answers", type="primary")
            skip = c2.form_submit_button("Generate now with assumptions")
        if submit:
            run_step(requirements_flow.STATUS_ANALYSING, requirements_flow.submit_answers, answers)
        elif skip:
            run_step(requirements_flow.STATUS_GENERATING, requirements_flow.generate_now)

    if state is P1State.READY_TO_GENERATE:
        c1, c2 = st.columns(2)
        if c1.button("Retry", type="primary"):
            run_step(requirements_flow.STATUS_ANALYSING, requirements_flow.retry)
        if c2.button("Generate now with assumptions"):
            run_step(requirements_flow.STATUS_GENERATING, requirements_flow.generate_now)

    placeholder = {
        P1State.NEEDS_DESCRIPTION: "Describe the system you want to build…",
        P1State.AWAITING_ANSWERS: "…or answer the questions in your own words",
        P1State.READY_TO_GENERATE: "Add more information…",
        P1State.HAS_REQUIREMENTS: "Give feedback to regenerate the requirements…",
    }[state]
    if p1_approved:
        st.caption("P1 is approved. Use 'Regenerate with feedback' in the Requirements tab "
                   "to reopen it.")
    if prompt := st.chat_input(placeholder, disabled=p1_approved):
        run_step(requirements_flow.STATUS_ANALYSING, requirements_flow.submit_message, prompt)

with tabs_col:
    tab_names = ["Requirements", "Design", "Code", "Tests", "Deployment", "Traceability"]
    tabs = dict(zip(tab_names, st.tabs(tab_names)))

    with tabs["Requirements"]:
        markdown = requirements_store.read_markdown(project_dir)
        if doc is None or markdown is None:
            st.info("No requirements yet. Describe your system in the chat to start.")
        else:
            spec = doc.spec
            st.caption(
                f"Revision {doc.revision} · {len(spec.functional)} functional · "
                f"{len(spec.non_functional)} non-functional · {len(spec.assumptions)} "
                f"assumptions · last change by {doc.source}")
            if doc.changes:
                with st.expander(f"ID changes in revision {doc.revision} ({len(doc.changes)})"):
                    st.markdown("\n".join(f"- {c}" for c in doc.changes))

            if p1_approved:
                st.success("P1 approved. Saving edits or regenerating will reopen P1 and "
                           "reset later phases to draft.")
            elif current is Phase.P1:
                approve_button(Phase.P1, key="approve_tab")

            view, edit, regen = st.tabs(["View", "Edit", "Regenerate"])
            with view:
                with st.container(height=600):
                    st.markdown(strip_comments(markdown))
                c1, c2 = st.columns(2)
                c1.download_button("Download requirements.md", markdown,
                                   file_name="requirements.md", mime="text/markdown")
                c2.download_button("Download requirements.json", doc.model_dump_json(indent=2),
                                   file_name="requirements.json", mime="application/json")

            with edit:
                st.caption("Keep the structure (headings, `### ID: Title`, `- **Field:** value`). "
                           "Use `### NEW: Title` to add a requirement; deleting one retires its ID.")
                edited = st.text_area("requirements.md", markdown, height=520,
                                      key=f"md_edit::{selected}::{doc.revision}",
                                      label_visibility="collapsed")
                if st.button("Save", type="primary", disabled=edited == markdown):
                    try:
                        result = requirements_flow.save_markdown_edit(project_dir, edited)
                    except RequirementsParseError as exc:
                        st.error(f"Not saved. {exc}")
                    except Exception as exc:  # noqa: BLE001
                        log.exception("Saving requirements failed")
                        st.error(f"Not saved. Unexpected error: {exc}")
                    else:
                        if result.reopened:
                            flash("warning", "P1 has been reopened (later phases reset to draft).")
                        flash("success", f"Saved as revision {result.document.revision}.")
                        st.rerun()

            with regen:
                with st.form("regenerate", clear_on_submit=False):
                    feedback = st.text_area(
                        "Feedback for the agent",
                        placeholder="e.g. Split REQ-003 into create and edit; add an admin role; "
                                    "the app must work offline.")
                    go = st.form_submit_button("Regenerate with feedback", type="primary")
                if go:
                    if not feedback.strip():
                        st.warning("Please describe what should change.")
                    else:
                        run_step(requirements_flow.STATUS_REGENERATING,
                                 requirements_flow.regenerate_with_feedback, feedback)

    for name in tab_names[1:]:
        with tabs[name]:
            st.info(f"{name} artefacts will appear here.")
