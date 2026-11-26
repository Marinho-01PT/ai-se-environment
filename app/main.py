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
import streamlit.components.v1 as components  # noqa: E402

from core import (  # noqa: E402
    artefact_store,
    code_flow,
    code_store,
    deploy_flow,
    conversation,
    design_flow,
    design_store,
    maintenance_flow,
    requirements_flow,
    requirements_store,
    review_flow,
    test_flow,
    test_store,
    traceability,
)
from core.config import get_settings  # noqa: E402
from core.design_flow import P2State  # noqa: E402
from core.llm import LLMError  # noqa: E402
from core.orchestrator import PHASES, Orchestrator, Phase, PhaseError, PhaseStatus  # noqa: E402
from core.requirements_flow import P1State  # noqa: E402
from core.requirements_store import RequirementsParseError  # noqa: E402
from se_agents.requirements_agent import MAX_QUESTION_ROUNDS, QuestionsReply  # noqa: E402
from tools.docker_tools import docker_status as _docker_status  # noqa: E402
from tools.pytest_runner import EnvironmentSetupError  # noqa: E402
from tools.diagram_render import (  # noqa: E402
    DIAGRAM_KINDS,
    DIAGRAM_TITLES,
    DiagramError,
    render_html,
)

log = logging.getLogger("aise.app")

st.set_page_config(page_title="AI-SE Environment", layout="wide")


@st.cache_data(ttl=30, show_spinner=False)
def docker_status() -> tuple[bool, str]:
    """Docker engine status, cached so reruns don't call `docker version` every time."""
    return _docker_status()
settings = get_settings()


# ---------------------------------------------------------------- helpers
def flash(level: str, text: str) -> None:
    """Queue a message to show after the next rerun."""
    st.session_state.setdefault("flash", []).append((level, text))


def show_flash() -> None:
    for level, text in st.session_state.pop("flash", []):
        {"error": st.error, "warning": st.warning, "success": st.success}.get(level, st.info)(text)


def run_step(first_label: str, step: Callable, *args) -> None:
    """Run a workflow step with a live status line; errors become st.error, never tracebacks."""
    with st.status(first_label, expanded=False) as status:
        try:
            result = step(project_dir, *args, progress=lambda m: status.update(label=m))
        except LLMError as exc:
            status.update(label="The agent call failed", state="error")
            flash("error", exc.user_message)
        except EnvironmentSetupError as exc:
            status.update(label="Environment setup failed", state="error")
            flash("error", f"{exc}\n\n```\n{exc.output[-1500:]}\n```")
        except Exception as exc:  # noqa: BLE001 - shown to the user, logged with traceback
            log.exception("Workflow step failed")
            status.update(label="Unexpected error", state="error")
            flash("error", f"Unexpected error: {exc}")
        else:
            status.update(label="Done", state="complete")
            show_step_result(result)
    st.rerun()


def show_step_result(result) -> None:
    if isinstance(result, review_flow.ReviewDocument):
        flash("success", f"Review written: {len(result.suggestions)} suggestion(s).")
        return
    phase = getattr(result, "phase", "P1")
    if result.reopened:
        flash("warning", f"{phase} was approved and has been reopened (later phases reset to draft).")
    if getattr(result, "document", None) is not None:
        flash("success", f"Requirements revision {result.document.revision} written.")
    if getattr(result, "design", None) is not None:
        flash("success", f"Design revision {result.design.revision} written.")
    if isinstance(result, maintenance_flow.StepResult):
        if result.reopened:
            flash("warning", "P7 was approved and has been reopened.")
        cr, m = result.change, result.maintenance
        if result.action == "analyse":
            flash("success", f"{cr.id} analysed: review the impact in the Maintenance tab.")
        elif result.action == "apply":
            flash("success" if cr.status == "applied" else "warning", f"{cr.id} {cr.status}: {cr.result}")
        elif result.action == "discard":
            flash("success", f"{cr.id} discarded.")
        elif result.action in ("drift", "resolve"):
            n = len(m.drift)
            flash("success" if n == 0 else "warning",
                  "Class diagram and code agree." if n == 0 else f"{n} drift finding(s).")
        return
    if isinstance(result, deploy_flow.StepResult):
        d = result.deploy
        if result.reopened:
            flash("warning", "P6 was approved and has been reopened.")
        if result.action in ("config", "start", "fix") and d is not None and d.start_check:
            ok = d.start_check.ok
            flash("success" if ok else "warning",
                  ("Configuration written. " if result.action == "config" else "")
                  + ("Start check passed." if ok else f"Start check failed: {d.start_check.message}"))
        elif result.action == "smoke" and d is not None and d.smoke:
            flash("success" if d.smoke.ok else "warning", f"Smoke test: {d.smoke.message}")
        elif result.action == "edit":
            flash("success", "File saved.")
        return
    if isinstance(result, test_flow.StepResult):
        t = result.testing
        if result.reopened:
            flash("warning", "P5 was approved and has been reopened.")
        if result.action == "fix":
            if result.rounds:
                flash("success" if t.last_run.green else "warning",
                      f"{len(result.rounds)} fix round(s): {result.rounds[0].before} → "
                      f"{result.rounds[-1].after}.")
            else:
                flash("success", f"Nothing to fix: {test_store.summary(t.last_run)}.")
        elif result.action == "generate":
            flash("success", f"Wrote {len(result.generated)} test file(s); {len(t.pending())} pending.")
        elif result.action == "run":
            flash("success" if t.last_run.green else "warning",
                  f"Test run: {test_store.summary(t.last_run)}.")
        elif result.action == "plan":
            flash("success", f"Test plan: {len(t.plan.files)} files.")
        elif result.action == "setup":
            flash("success", "Test environment ready.")
        elif result.action == "edit":
            flash("success", "Test file saved.")
        return
    if isinstance(result, code_flow.StepResult) and result.codegen is not None:
        doc_ = result.codegen
        if result.generated:
            flash("success", f"Generated {len(result.generated)} file(s); "
                             f"{len(doc_.pending())} pending.")
        else:
            flash("success", f"Code plan written: {len(doc_.plan.files)} files.")
        if doc_.problems:
            flash("warning", f"Static check: {len(doc_.problems)} problem(s), see the Code tab.")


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
            st.markdown(f"**{'Design feedback' if m.phase == 'P2' else 'Feedback'}:** {m.text}")
        elif m.kind == "request":
            st.markdown(f"**Design request:** {m.text}")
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
    blockers = orch.blockers(phase)
    if st.button(f"Approve {phase.value} ({phase.title})", type="primary", key=key,
                 disabled=not orch.can_approve(phase),
                 help=f"Blocked: {'; '.join(blockers)}" if blockers else None):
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
p2_approved = orch.status(Phase.P2) is PhaseStatus.APPROVED
p3_approved = orch.status(Phase.P3) is PhaseStatus.APPROVED
p4_approved = orch.status(Phase.P4) is PhaseStatus.APPROVED
p5_approved = orch.status(Phase.P5) is PhaseStatus.APPROVED
p6_approved = orch.status(Phase.P6) is PhaseStatus.APPROVED
p7_approved = orch.status(Phase.P7) is PhaseStatus.APPROVED
maintenance = maintenance_flow.load_document(project_dir)
p6 = deploy_flow.p6_state(project_dir)
deploy = deploy_flow.load_document(project_dir)
p5 = test_flow.p5_state(project_dir)
testing = test_store.load_document(project_dir)
p4 = code_flow.p4_state(project_dir)
codegen = code_store.load_document(project_dir)
review = review_flow.sync_applied(project_dir)   # also catches a retried apply call
state = requirements_flow.p1_state(project_dir)
doc = requirements_store.load_document(project_dir)
p2 = design_flow.p2_state(project_dir)
design_doc = design_store.load_document(project_dir)
# The chat works on P1 until the requirements are approved, then on the design (P2), and
# on the design refinement (P3) once the design is approved.
focus = (Phase.P7 if p6_approved else Phase.P6 if p5_approved else Phase.P5 if p4_approved else Phase.P4 if p3_approved else Phase.P3 if p2_approved else
         Phase.P2 if p1_approved else Phase.P1)

chat_col, tabs_col = st.columns([2, 3])


def chat_p1() -> None:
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
    show_history()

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
    if prompt := st.chat_input(placeholder, key="chat_P1"):
        run_step(requirements_flow.STATUS_ANALYSING, requirements_flow.submit_message, prompt)


def chat_p2() -> None:
    status_line = {
        P2State.NEEDS_DESIGN: ("🟢 Requirements approved. Click 'Generate design', or type "
                               "guidance for the architect first (e.g. 'use FastAPI and SQLite')."),
        P2State.READY_TO_GENERATE: "⚠️ Your last design input has not been processed yet.",
        P2State.HAS_DESIGN: (
            f"✅ Design revision {design_doc.revision if design_doc else '?'} ready."
            + (" P2 approved." if p2_approved else " Review it in the Design tab.")),
    }[p2]
    st.caption(status_line)
    show_history()

    if p2 is P2State.NEEDS_DESIGN and st.button("Generate design", type="primary"):
        run_step(design_flow.STATUS_GENERATING, design_flow.generate_design)
    if p2 is P2State.READY_TO_GENERATE and st.button("Retry", type="primary"):
        run_step(design_flow.STATUS_GENERATING, design_flow.retry)

    placeholder = {
        P2State.NEEDS_DESIGN: "Optional guidance for the design, then Enter to generate…",
        P2State.READY_TO_GENERATE: "Add more feedback…",
        P2State.HAS_DESIGN: "Give feedback to revise the design…",
    }[p2]
    if prompt := st.chat_input(placeholder, key="chat_P2"):
        run_step(design_flow.STATUS_GENERATING, design_flow.submit_message, prompt)


def chat_p3() -> None:
    if p2 is P2State.READY_TO_GENERATE:
        line = "⚠️ Your last design input has not been processed yet."
    elif review is None:
        line = "🟢 Design approved. Run the design review to get improvement suggestions."
    elif review.count("open"):
        line = f"📝 {review.count('open')} review suggestion(s) to decide in Design → Review."
    elif review.count("accepted"):
        line = f"🛠️ {review.count('accepted')} accepted suggestion(s) to apply in Design → Review."
    else:
        line = ("✅ All review suggestions handled."
                + (" P3 approved." if p3_approved else " Approve P3 or run another review."))
    st.caption(line)
    show_history()

    if p2 is P2State.READY_TO_GENERATE:
        if st.button("Retry", type="primary"):
            run_step(design_flow.STATUS_REGENERATING, design_flow.retry)
    elif review is None or review_flow.is_outdated(project_dir):
        if st.button("Run design review", type="primary", key="review_chat"):
            run_step(review_flow.STATUS_CHECKING, review_flow.run_review)
    if p3_approved:
        st.caption("P3 is approved. Revising the design reopens P3.")
    if prompt := st.chat_input("Give feedback to refine the design…", disabled=p3_approved,
                               key="chat_P3"):
        run_step(design_flow.STATUS_REGENERATING, design_flow.submit_message, prompt)


def chat_p4() -> None:
    line = {
        code_flow.P4State.NEEDS_PLAN: ("🟢 Design refined. Click 'Plan the code', or type guidance "
                                       "first (e.g. 'use pydantic for validation')."),
        code_flow.P4State.PLAN_PENDING: "⚠️ Your last plan input has not been processed yet.",
        code_flow.P4State.GENERATING: (
            f"🛠️ Plan ready: {len(codegen.pending()) if codegen else '?'} file(s) still to generate "
            "(one LLM call each)."),
        code_flow.P4State.COMPLETE: (
            "✅ All files generated." + (" P4 approved." if p4_approved else
                                        " Review them in the Code tab.")),
    }[p4]
    st.caption(line)
    show_history()
    if p4 is code_flow.P4State.NEEDS_PLAN and st.button("Plan the code", type="primary"):
        run_step(code_flow.STATUS_PLANNING, code_flow.create_plan)
    if p4 is code_flow.P4State.PLAN_PENDING and st.button("Retry", type="primary"):
        run_step(code_flow.STATUS_PLANNING, code_flow.retry_plan)
    if p4 is code_flow.P4State.GENERATING and codegen:
        n = len(codegen.pending())
        if st.button(f"Generate {n} pending file(s)", type="primary", key="generate_chat"):
            run_step("Generating files...", code_flow.generate_pending)
    placeholder = ("Optional guidance for the code plan…" if p4 is code_flow.P4State.NEEDS_PLAN
                   else "Feedback on the file plan (re-plans; unchanged files are kept)…")
    if p4_approved:
        st.caption("P4 is approved. Regenerating or editing a file reopens P4.")
    if prompt := st.chat_input(placeholder, disabled=p4_approved, key="chat_P4"):
        run_step(code_flow.STATUS_PLANNING, code_flow.submit_message, prompt)


def p5_next_action(key: str) -> None:
    """The one button that moves P5 forward from its current state."""
    if p5 is test_flow.P5State.NEEDS_PLAN:
        if st.button("Plan the tests", type="primary", key=f"plan_tests_{key}"):
            run_step(test_flow.STATUS_PLANNING, test_flow.create_plan)
    elif p5 is test_flow.P5State.PLAN_PENDING:
        if st.button("Retry", type="primary", key=f"retry_tests_{key}"):
            run_step(test_flow.STATUS_PLANNING, test_flow.retry_plan)
    elif p5 is test_flow.P5State.GENERATING and testing:
        if st.button(f"Write {len(testing.pending())} test file(s)", type="primary",
                     key=f"write_tests_{key}"):
            run_step("Writing tests...", test_flow.generate_pending)
    elif not test_flow.environment_ready(project_dir):
        if st.button("Set up test environment", type="primary", key=f"setup_env_{key}",
                     help="Creates .venv in the project and installs: "
                          + ", ".join(test_flow.packages(project_dir))):
            run_step(test_flow.STATUS_SETUP, test_flow.setup_environment)
    elif p5 is test_flow.P5State.READY_TO_RUN:
        if st.button("Run tests", type="primary", key=f"run_tests_{key}"):
            run_step(test_flow.STATUS_RUNNING, test_flow.run_tests)
    elif p5 is test_flow.P5State.FAILING:
        if st.button(f"Auto-fix (up to {test_flow.MAX_FIX_ROUNDS} rounds)", type="primary",
                     key=f"autofix_{key}"):
            run_step("Fixing failing tests...", test_flow.auto_fix)


def chat_p5() -> None:
    run = testing.last_run if testing else None
    line = {
        test_flow.P5State.NEEDS_PLAN: "🟢 Code approved. Plan the tests (optionally type guidance first).",
        test_flow.P5State.PLAN_PENDING: "⚠️ Your last test-plan input has not been processed yet.",
        test_flow.P5State.GENERATING: f"🛠️ {len(testing.pending()) if testing else '?'} test file(s) to write.",
        test_flow.P5State.READY_TO_RUN: "▶️ Tests are written or changed. Run them.",
        test_flow.P5State.FAILING: f"❌ Last run: {test_store.summary(run) if run else ''}.",
        test_flow.P5State.GREEN: (f"✅ Last run: {test_store.summary(run) if run else ''}."
                                  + (" P5 approved." if p5_approved else " Approve P5 in the Tests tab.")),
    }[p5]
    st.caption(line)
    show_history()
    p5_next_action("chat")
    if p5_approved:
        st.caption("P5 is approved. Changing tests or code reopens P5.")
    placeholder = ("Optional guidance for the test plan…" if p5 is test_flow.P5State.NEEDS_PLAN
                   else "Feedback on the test plan (re-plans; unchanged files are kept)…")
    if prompt := st.chat_input(placeholder, disabled=p5_approved, key="chat_P5"):
        run_step(test_flow.STATUS_PLANNING, test_flow.submit_message, prompt)


def p6_next_action(key: str) -> None:
    if p6 is deploy_flow.P6State.NEEDS_CONFIG:
        if st.button("Prepare deployment", type="primary", key=f"deploy_cfg_{key}"):
            run_step(deploy_flow.STATUS_CONFIG, deploy_flow.create_config)
    elif p6 is deploy_flow.P6State.CONFIG_PENDING:
        if st.button("Retry", type="primary", key=f"deploy_retry_{key}"):
            run_step(deploy_flow.STATUS_CONFIG, deploy_flow.retry)
    elif deploy is not None:
        check = deploy.start_check
        if check is None or not deploy_flow.start_check_is_current(project_dir, deploy):
            if st.button("Run start check", type="primary", key=f"start_check_{key}"):
                run_step(deploy_flow.STATUS_START, deploy_flow.run_start_check)
        elif not check.ok and check.stage != "env":
            if st.button("Fix code for deployment", type="primary", key=f"deploy_fix_{key}",
                         help="One fix call, then the test suite and the start check run again."):
                run_step("Fixing the code for the container...", deploy_flow.fix_for_deployment)


def chat_p6() -> None:
    check = deploy.start_check if deploy else None
    if p6 is deploy_flow.P6State.NEEDS_CONFIG:
        line = "🟢 Tests approved. Prepare the deployment (optionally type guidance first)."
    elif p6 is deploy_flow.P6State.CONFIG_PENDING:
        line = "⚠️ Your last deployment input has not been processed yet."
    elif check is None or not deploy_flow.start_check_is_current(project_dir, deploy):
        line = "▶️ Run the start check for the current files."
    elif not check.ok:
        line = f"❌ Start check failed: {check.message}"
    else:
        line = "✅ Start check passed." + (" P6 approved." if p6_approved else
                                          " Approve P6 in the Deployment tab.")
    st.caption(line)
    show_history()
    p6_next_action("chat")
    if p6_approved:
        st.caption("P6 is approved. Changing the configuration or code reopens P6.")
    placeholder = ("Optional guidance for the deployment…" if p6 is deploy_flow.P6State.NEEDS_CONFIG
                   else "Feedback on the container configuration…")
    if prompt := st.chat_input(placeholder, disabled=p6_approved, key="chat_P6"):
        run_step(deploy_flow.STATUS_CONFIG, deploy_flow.submit_message, prompt)


def chat_p7() -> None:
    rep = maintenance_flow.report(project_dir)
    if rep["open_changes"]:
        line = f"📝 Open change request(s): {', '.join(rep['open_changes'])} (Maintenance tab)."
    elif maintenance is None or not rep["drift_current"]:
        line = "🟢 Deployed. Describe a change request below, or run the drift check."
    elif rep["open_drift"]:
        line = f"🔍 {len(rep['open_drift'])} drift finding(s) need a decision (Maintenance tab)."
    else:
        line = "✅ No open changes, diagram and code agree." + (" P7 approved." if p7_approved else
                                                              " Approve P7 in the Maintenance tab.")
    st.caption(line)
    show_history()
    if maintenance is None or not rep["drift_current"]:
        if st.button("Run drift check", type="primary", key="drift_chat"):
            run_step(maintenance_flow.STATUS_DRIFT, maintenance_flow.run_drift_check)
    if prompt := st.chat_input("Describe a change request (e.g. 'events get a colour')…", key="chat_P7"):
        run_step(maintenance_flow.STATUS_ANALYSING, maintenance_flow.analyse_change, prompt)


def show_history() -> None:
    with st.container(height=520):
        for message in conversation.load(project_dir):
            render_message(message)


with chat_col:
    st.subheader(f"Chat · {focus.value} {focus.title}")
    if p1_approved:
        st.caption("P1 is approved. Use 'Regenerate with feedback' in the Requirements tab "
                   "to reopen it.")
    {Phase.P1: chat_p1, Phase.P2: chat_p2, Phase.P3: chat_p3, Phase.P4: chat_p4,
     Phase.P5: chat_p5, Phase.P6: chat_p6, Phase.P7: chat_p7}[focus]()

SEVERITY_ICON = {"high": "🔴", "medium": "🟠", "low": "🟡"}
DECISIONS = {"open": "Undecided", "accepted": "Accept", "rejected": "Reject"}


def review_panel() -> None:
    if not p2_approved:
        st.info("Approve the design (P2) first. P3 then reviews it and suggests improvements.")
        return
    if review is None:
        st.info("No review yet. The review runs free automatic checks plus one LLM call.")
        if st.button("Run design review", type="primary", key="review_tab_first"):
            run_step(review_flow.STATUS_CHECKING, review_flow.run_review)
        return

    st.caption(
        f"Review of design revision {review.design_revision} · {review.count('open')} undecided · "
        f"{review.count('accepted')} accepted · {review.count('rejected')} rejected · "
        f"{review.count('applied')} applied")
    if review_flow.is_outdated(project_dir):
        st.warning(f"The design changed since this review (now revision {design_doc.revision}). "
                   "Run a new review to check the changes.")
    st.markdown(f"**Assessment:** {review.assessment}")
    if not review.suggestions:
        st.success("No suggestions. The design looks good.")

    for s in review.suggestions:
        with st.container(border=True):
            source = "automatic check" if s.source == "check" else "LLM review"
            st.markdown(f"**{s.id} · {SEVERITY_ICON[s.severity]} {s.title}**  \n"
                        f"<small>{s.category} · {source} · affects {', '.join(s.affects)}"
                        + (f" · {', '.join(s.req_ids)}" if s.req_ids else "") + "</small>",
                        unsafe_allow_html=True)
            if s.source == "review":
                st.markdown(s.rationale)
            st.markdown(f"**Proposed change:** {s.proposed_change}")
            if s.status == "applied":
                st.success(f"Applied in design revision {s.applied_in}.")
                continue
            choice = st.radio("Decision", list(DECISIONS), format_func=DECISIONS.get,
                              index=list(DECISIONS).index(s.status), horizontal=True,
                              key=f"decision::{s.id}::{review.created_at}",
                              label_visibility="collapsed")
            if choice != s.status:
                review_flow.decide(project_dir, s.id, choice)
                st.rerun()

    accepted = review.count("accepted")
    note = st.text_input("Optional note for the architect when applying",
                         key=f"apply_note::{review.created_at}")
    c1, c2 = st.columns(2)
    if c1.button(f"Apply {accepted} accepted suggestion(s)", type="primary", disabled=not accepted):
        run_step(review_flow.STATUS_APPLYING, review_flow.apply_accepted, note)
    if c2.button("Run new review", key="review_tab_again"):
        run_step(review_flow.STATUS_CHECKING, review_flow.run_review)
    if current is Phase.P3:
        approve_button(Phase.P3, key="approve_review_tab")


def history_panel() -> None:
    revisions = design_store.list_revisions(project_dir)
    if len(revisions) < 2:
        st.info("The comparison appears once there are at least two design revisions.")
        return
    c1, c2 = st.columns(2)
    old = c1.selectbox("From revision", revisions, index=len(revisions) - 2, key="diff_old")
    new = c2.selectbox("To revision", revisions, index=len(revisions) - 1, key="diff_new")
    for kind in DIAGRAM_KINDS:
        diff = design_store.diff_revisions(project_dir, old, new, kind)
        with st.expander(f"{DIAGRAM_TITLES[kind]}" + (" · changed" if diff else " · unchanged"),
                         expanded=bool(diff)):
            if diff:
                st.code(diff, language="diff")
            else:
                st.caption("No changes.")


def design_tab() -> None:
    if design_doc is None:
        st.info("Approve the requirements (P1) first; the design is generated from them."
                if not p1_approved else
                "No design yet. Click 'Generate design' in the chat (optionally type guidance first).")
        return
    diagrams = design_store.read_diagrams(project_dir)
    st.caption(
        f"Revision {design_doc.revision} · based on requirements revision "
        f"{design_doc.requirements_revision} · {len(design_doc.use_cases)} use cases · "
        f"{len(design_doc.classes)} classes · last change by {design_doc.source}")
    st.markdown(design_doc.summary)
    if design_flow.is_stale(project_dir):
        st.warning(f"The requirements changed after this design was made (now revision "
                   f"{doc.revision}). Regenerate the design so it reflects them.")
    if warnings := design_store.consistency_warnings(project_dir, doc.spec if doc else None):
        with st.expander(f"⚠️ {len(warnings)} consistency warning(s)", expanded=True):
            st.markdown("\n".join(f"- {w}" for w in warnings))

    if p2_approved:
        st.success("P2 approved. Edits and regeneration are now P3 refinement"
                   + (" and will reopen P3." if p3_approved else "."))
    elif current is Phase.P2:
        approve_button(Phase.P2, key="approve_design_tab")

    view, trace, review_tab, history, edit, regen = st.tabs(
        ["Diagrams", "Trace", "Review", "History", "Edit", "Regenerate"])
    with review_tab:
        review_panel()
    with history:
        history_panel()
    with view:
        kind = st.radio("Diagram", DIAGRAM_KINDS, format_func=DIAGRAM_TITLES.get,
                        horizontal=True, key=f"diagram_view::{selected}")
        source = diagrams.get(kind) or ""
        components.html(render_html(source), height=540, scrolling=True)
        with st.expander("Mermaid source"):
            st.code(source, language="text")
        st.download_button(f"Download {kind}.mmd", source, file_name=f"{kind}.mmd",
                           mime="text/plain", key=f"download_mmd::{kind}")

    with trace:
        st.markdown("**Use cases**")
        st.dataframe([{"Use case": uc.id, "Name": uc.name, "Actors": ", ".join(uc.actors),
                       "Requirements": ", ".join(uc.req_ids)} for uc in design_doc.use_cases],
                     hide_index=True, use_container_width=True)
        st.markdown("**Classes**")
        st.dataframe([{"Class": c.name, "Responsibility": c.responsibility,
                       "Requirements": ", ".join(c.req_ids)} for c in design_doc.classes],
                     hide_index=True, use_container_width=True)

    with edit:
        edit_kind = st.selectbox("Diagram to edit", DIAGRAM_KINDS, format_func=DIAGRAM_TITLES.get,
                                 key=f"diagram_edit_kind::{selected}")
        original = diagrams.get(edit_kind) or ""
        st.caption("Plain Mermaid source. It is syntax-checked before saving. Keep use case ids "
                   "(UC-01…) in the labels and class names in sync with the Trace tab.")
        edited = st.text_area(f"design/{edit_kind}.mmd", original, height=420,
                              key=f"mmd_edit::{selected}::{edit_kind}::{design_doc.revision}",
                              label_visibility="collapsed")
        if st.button("Save diagram", type="primary", disabled=edited == original):
            try:
                result = design_flow.save_diagram_edit(project_dir, edit_kind, edited)
            except DiagramError as exc:
                st.error("Not saved. The Mermaid check found problems:\n"
                         + "\n".join(f"- {p}" for p in exc.problems))
            except Exception as exc:  # noqa: BLE001
                log.exception("Saving diagram failed")
                st.error(f"Not saved. Unexpected error: {exc}")
            else:
                show_step_result(result)
                st.rerun()

    with regen:
        with st.form("regenerate_design", clear_on_submit=False):
            feedback = st.text_area(
                "Feedback for the architect",
                placeholder="e.g. Split EventService into EventService and RecurrenceService; "
                            "show the delete flow in the sequence diagram.")
            go = st.form_submit_button("Regenerate design", type="primary")
        if go:
            if not feedback.strip():
                st.warning("Please describe what should change.")
            else:
                run_step(design_flow.STATUS_REGENERATING, design_flow.regenerate_with_feedback,
                         feedback)


STATUS_ICON = {"pending": "⏳", "generated": "✅", "edited": "✏️"}


def code_tab() -> None:
    if codegen is None:
        st.info("Approve the design refinement (P3) first; then plan the code in the chat."
                if not p3_approved else "No code plan yet. Click 'Plan the code' in the chat.")
        return
    plan = codegen.plan
    done = sum(1 for f in codegen.files if f.status != "pending")
    st.caption(f"Package `{plan.package}` · {plan.framework} · {done}/{len(plan.files)} files "
               f"generated · run from src/: `{plan.run_command}` · "
               f"dependencies: {', '.join(plan.dependencies)}")
    if code_flow.is_stale(project_dir):
        st.warning(f"The design changed after the code was planned (design revision "
                   f"{codegen.design_revision} → {design_doc.revision}). Re-plan or regenerate "
                   "the affected files.")
    if codegen.problems:
        with st.expander(f"⚠️ {len(codegen.problems)} static check problem(s)", expanded=True):
            st.markdown("\n".join(f"- {p}" for p in codegen.problems))
    elif done:
        st.success("Static check: no problems (syntax, planned classes, internal imports).")
    if p4_approved:
        st.success("P4 approved. Regenerating or editing a file reopens P4.")
    elif current is Phase.P4:
        approve_button(Phase.P4, key="approve_code_tab")

    plan_tab, files_tab = st.tabs(["Plan", "Files"])
    with plan_tab:
        st.dataframe([{"": STATUS_ICON[codegen.state(f.path).status], "File": f.path,
                       "Classes": ", ".join(f.classes), "Purpose": f.purpose,
                       "Requirements": ", ".join(f.req_ids)} for f in plan.order()],
                     hide_index=True, use_container_width=True)
        if pending := codegen.pending():
            c1, c2 = st.columns(2)
            if c1.button(f"Generate all {len(pending)} pending", type="primary", key="gen_all"):
                run_step("Generating files...", code_flow.generate_pending)
            if c2.button(f"Generate next: {pending[0].split('/')[-1]}", key="gen_next"):
                run_step("Generating file...", code_flow.generate_pending, 1)
        st.download_button("Download src/ as zip", code_store.zip_sources(project_dir),
                           file_name=f"{plan.package}-src.zip", mime="application/zip",
                           disabled=not done)

    with files_tab:
        generated = [f.path for f in plan.order() if codegen.state(f.path).status != "pending"]
        if not generated:
            st.info("No files generated yet.")
            return
        path = st.selectbox("File", generated, key=f"code_file::{selected}",
                            format_func=lambda p: f"{STATUS_ICON[codegen.state(p).status]} {p}")
        planned = plan.file(path)
        content = code_store.read_file(project_dir, path) or ""
        st.caption(f"{planned.purpose} · classes: {', '.join(planned.classes) or '–'} · "
                   f"{', '.join(planned.req_ids) or 'no requirement ids'}")
        view, edit, regen = st.tabs(["View", "Edit", "Regenerate"])
        with view:
            st.code(content, language=planned.language, line_numbers=True)
        with edit:
            sha = codegen.state(path).sha256 or ""
            edited = st.text_area(f"src/{path}", content, height=480,
                                  key=f"code_edit::{path}::{sha[:12]}",
                                  label_visibility="collapsed")
            if st.button("Save file", type="primary", disabled=edited == content):
                try:
                    result = code_flow.save_file_edit(project_dir, path, edited)
                except code_flow.CodeEditError as exc:
                    st.error("Not saved:\n" + "\n".join(f"- {p}" for p in exc.problems))
                except Exception as exc:  # noqa: BLE001
                    log.exception("Saving code failed")
                    st.error(f"Not saved. Unexpected error: {exc}")
                else:
                    show_step_result(result)
                    st.rerun()
        with regen:
            with st.form(f"regen_file::{path}"):
                fb = st.text_area("Feedback for this file (optional)",
                                  placeholder="e.g. Return 404 when the event does not exist.")
                go = st.form_submit_button("Regenerate file", type="primary")
            if go:
                run_step(f"Regenerating {path}...", code_flow.regenerate_file, path, fb)


OUTCOME_ICON = {"passed": "✅", "failed": "❌", "error": "💥", "skipped": "⏭️"}
TEST_STATUS_ICON = {"pending": "⏳", "generated": "✅", "edited": "✏️", "fixed": "🔧"}


def tests_tab() -> None:
    if testing is None:
        st.info("Approve the code (P4) first; then plan the tests in the chat."
                if not p4_approved else "No test plan yet. Click 'Plan the tests' in the chat.")
        return
    plan = testing.plan
    run = testing.last_run
    current_run = test_store.is_current(project_dir, testing)
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Passed", run.passed if run else "–")
    c2.metric("Failed", (run.failed + run.errors) if run else "–")
    c3.metric("Test files", f"{sum(1 for f in testing.files if f.status != 'pending')}/{len(plan.files)}")
    c4.metric("Fix rounds", len(testing.fix_rounds))
    if run and not current_run:
        st.warning("Code or tests changed since the last run. Run the tests again.")
    env_ok = test_flow.environment_ready(project_dir)
    st.caption(("🟢 Test environment ready" if env_ok else "⚪ Test environment not set up")
               + f" · workspace/{selected}/.venv · packages: {', '.join(test_flow.packages(project_dir))}")
    if p5_approved:
        st.success("P5 approved. Changing tests or code reopens P5.")
    elif current is Phase.P5:
        approve_button(Phase.P5, key="approve_tests_tab")
    p5_next_action("tab")

    results, rounds_tab, plan_tab, files_tab = st.tabs(["Results", "Fix rounds", "Plan", "Files"])
    with results:
        if run is None:
            st.info("No test run yet.")
        else:
            st.caption(f"{run.label} · {run.at} · {run.duration:.1f} s · exit code {run.exit_code}")
            st.dataframe([{"": OUTCOME_ICON.get(c.outcome, c.outcome), "Test": c.nodeid,
                           "Message": c.message[:200]} for c in
                          sorted(run.cases, key=lambda c: (c.outcome == "passed", c.nodeid))],
                         hide_index=True, use_container_width=True)
            for c in run.failures()[:10]:
                with st.expander(f"{OUTCOME_ICON[c.outcome]} {c.nodeid}"):
                    st.code(c.details or c.message, language="text")
            with st.expander("pytest output"):
                st.code(run.output or "(no output)", language="text")
            c1, c2 = st.columns(2)
            if c1.button("Run tests again", key="rerun_tests", disabled=not env_ok):
                run_step(test_flow.STATUS_RUNNING, test_flow.run_tests)
            if not run.green and c2.button("Auto-fix failures", key="autofix_results",
                                           disabled=not env_ok):
                run_step("Fixing failing tests...", test_flow.auto_fix)
    with rounds_tab:
        if not testing.fix_rounds:
            st.info("No fix rounds yet.")
        for fr in reversed(testing.fix_rounds):
            with st.container(border=True):
                st.markdown(f"**Round {fr.round}** · {fr.before} → **{fr.after}**  \n{fr.analysis}")
                for f in fr.fixes:
                    st.markdown(f"- `{f['path']}` ({f['target']}): {f['instructions']}")
    with plan_tab:
        st.dataframe([{"": TEST_STATUS_ICON[testing.state(f.path).status], "File": f.path,
                       "Kind": f.kind, "Requirements": ", ".join(f.req_ids),
                       "Targets": ", ".join(t.split("/")[-1] for t in f.targets),
                       "Purpose": f.purpose} for f in plan.order()],
                     hide_index=True, use_container_width=True)
    with files_tab:
        written = [f.path for f in plan.order() if testing.state(f.path).status != "pending"]
        if not written:
            st.info("No test files written yet.")
            return
        path = st.selectbox("Test file", written, key=f"test_file::{selected}",
                            format_func=lambda x: f"{TEST_STATUS_ICON[testing.state(x).status]} {x}")
        content = test_store.read_file(project_dir, path) or ""
        view, edit, regen = st.tabs(["View", "Edit", "Regenerate"])
        with view:
            st.code(content, language="python", line_numbers=True)
        with edit:
            sha = testing.state(path).sha256 or ""
            edited = st.text_area(path, content, height=480, key=f"test_edit::{path}::{sha[:12]}",
                                  label_visibility="collapsed")
            if st.button("Save test file", type="primary", disabled=edited == content):
                try:
                    result = test_flow.save_test_edit(project_dir, path, edited)
                except test_flow.TestEditError as exc:
                    st.error("Not saved:\n" + "\n".join(f"- {p}" for p in exc.problems))
                except Exception as exc:  # noqa: BLE001
                    log.exception("Saving test failed")
                    st.error(f"Not saved. Unexpected error: {exc}")
                else:
                    show_step_result(result)
                    st.rerun()
        with regen:
            with st.form(f"regen_test::{path}"):
                fb = st.text_area("Feedback for this test file (optional)")
                go = st.form_submit_button("Regenerate test file", type="primary")
            if go:
                run_step(f"Rewriting {path}...", test_flow.regenerate_test_file, path, fb)


def _check_line(label: str, record, current: bool) -> None:
    if record is None:
        st.caption(f"⚪ {label}: not run yet")
        return
    icon = "✅" if record.ok else "❌"
    st.caption(f"{icon} {label}: {record.message}" + ("" if current else " (outdated: files changed)"))


def deployment_tab() -> None:
    if deploy is None:
        st.info("Approve the tests (P5) first; then prepare the deployment in the chat."
                if not p5_approved else "No configuration yet. Click 'Prepare deployment' in the chat.")
        return
    cfg = deploy.config
    if cfg.is_cli:
        c1, c2, c3 = st.columns(3)
        c1.metric("Kind", "CLI tool")
        c2.metric("Smoke commands", len(cfg.smoke_commands))
        c3.metric("Data volume", cfg.data_dir or "–")
        st.caption(f"Entrypoint: `{' '.join(cfg.start_command)}` · run: "
                   "`docker compose -f deploy/docker-compose.yml run --rm app <command>` · smoke: "
                   + "; ".join(f"`{' '.join(c)}`" for c in cfg.smoke_commands)
                   + (f" · expects `{cfg.smoke_expect}`" if cfg.smoke_expect else ""))
    else:
        c1, c2, c3, c4 = st.columns(4)
        c1.metric("Kind", "Web service")
        c2.metric("Port", cfg.port)
        c3.metric("Published on", "127.0.0.1 only" if cfg.local_only else "all interfaces")
        c4.metric("Data volume", cfg.data_dir or "–")
        st.caption(f"Start: `{' '.join(cfg.start_command)}` · health check: `{cfg.healthcheck_path}` · "
                   f"{cfg.local_only_reason}")
    if deploy.problems:
        with st.expander(f"⚠️ {len(deploy.problems)} static check problem(s)", expanded=True):
            st.markdown("\n".join(f"- {p}" for p in deploy.problems))
    else:
        st.caption("✅ Static check: no problems")
    _check_line("Start check (required)", deploy.start_check,
                deploy_flow.start_check_is_current(project_dir, deploy))
    _check_line("Docker smoke test (optional)", deploy.smoke,
                deploy_flow.smoke_is_current(project_dir, deploy))
    if p6_approved:
        st.success("P6 approved. Changing the configuration or code reopens P6.")
    elif current is Phase.P6:
        approve_button(Phase.P6, key="approve_deploy_tab")
    p6_next_action("tab")

    files_tab, checks_tab, regen = st.tabs(["Files", "Checks", "Revise"])
    with files_tab:
        files = deploy_flow.read_files(project_dir)
        path = st.selectbox("File", list(files), key=f"deploy_file::{selected}")
        content = files[path] or ""
        if path in deploy_flow.EDITABLE:
            edited = st.text_area(path, content, height=380, key=f"deploy_edit::{path}::{deploy.updated_at}",
                                  label_visibility="collapsed")
            if st.button("Save file", type="primary", key="deploy_save", disabled=edited == content):
                try:
                    result = deploy_flow.save_file_edit(project_dir, path, edited)
                except deploy_flow.DeployEditError as exc:
                    st.error("Not saved:\n" + "\n".join(f"- {p}" for p in exc.problems))
                else:
                    show_step_result(result)
                    st.rerun()
        else:
            st.code(content, language="markdown" if path.endswith(".md") else "text")
    with checks_tab:
        docker_ok, docker_msg = docker_status()
        st.caption(("🟢 " if docker_ok else "⚪ ") + docker_msg)
        c1, c2 = st.columns(2)
        if c1.button("Run start check", key="start_check_again"):
            run_step(deploy_flow.STATUS_START, deploy_flow.run_start_check)
        if c2.button("Build & smoke test (Docker)", key="smoke_test", disabled=not docker_ok,
                     help="docker build, start a temporary container, GET the health-check path"):
            run_step(deploy_flow.STATUS_SMOKE, deploy_flow.run_smoke_test)
        for label, record in (("Start check", deploy.start_check), ("Smoke test", deploy.smoke)):
            if record is not None:
                with st.expander(f"{label} log ({record.at})", expanded=not record.ok):
                    st.code((record.build_output + "\n" + record.logs).strip() or "(no output)",
                            language="text")
        for fix in reversed(deploy.fixes):
            with st.container(border=True):
                st.markdown(f"**Deployment fix** · tests: {fix['tests']} · start check: "
                            f"{'passed' if fix['start_ok'] else 'failed'}  \n{fix['analysis']}")
                for f in fix["fixes"]:
                    st.markdown(f"- `{f['path']}`: {f['instructions']}")
    with regen:
        with st.form("revise_deploy"):
            fb = st.text_area("Feedback for the DevOps agent",
                              placeholder="e.g. Use port 9000; publish on all interfaces.")
            go = st.form_submit_button("Revise configuration", type="primary")
        if go:
            if not fb.strip():
                st.warning("Please describe what should change.")
            else:
                run_step(deploy_flow.STATUS_CONFIG, deploy_flow.revise_with_feedback, fb)


CR_ICON = {"analysed": "📝", "applying": "⏳", "applied": "✅", "failed": "⚠️", "discarded": "🗑️"}
STEP_ICON = {"pending": "⏳", "done": "✅", "failed": "❌"}
RESOLUTIONS = {"open": "Undecided", "diagram": "Update diagram", "code": "Fix code", "ignore": "Ignore"}


def maintenance_tab() -> None:
    if not p6_approved:
        st.info("Approve the deployment (P6) first. P7 then handles change requests and drift.")
        return
    rep = maintenance_flow.report(project_dir)
    if p7_approved:
        st.success("P7 approved (maintenance release). A new change request reopens P7.")
    elif current is Phase.P7:
        approve_button(Phase.P7, key="approve_maint_tab")
    changes_tab, drift_tab = st.tabs(["Change requests", "Drift"])

    with changes_tab:
        st.caption("Describe a change in the chat. P7 analyses its impact (requirements, design, "
                   "code, tests); after your review it updates every artefact and verifies the result.")
        if maintenance is None or not maintenance.changes:
            st.info("No change requests yet.")
        for cr in reversed(maintenance.changes if maintenance else []):
            a = cr.analysis
            with st.expander(f"{CR_ICON[cr.status]} {cr.id} · {cr.status} · {cr.request[:80]}",
                             expanded=cr.status in ("analysed", "failed")):
                st.markdown(f"**Impact:** {a.summary}")
                st.markdown("**Requirements:**\n" + "\n".join(
                    f"- {c.action} {c.id or '(new)'}: {c.description}" for c in a.requirement_changes))
                st.markdown(f"**Design:** {a.design_changes}")
                if a.code_files:
                    st.markdown("**Code files:**\n" + "\n".join(f"- `{f.path}`: {f.instructions}"
                                                                for f in a.code_files))
                if a.test_files:
                    st.markdown("**Test files:**\n" + "\n".join(f"- `{f.path}`: {f.instructions}"
                                                                for f in a.test_files))
                if a.risks:
                    st.markdown("**Risks:**\n" + "\n".join(f"- {r}" for r in a.risks))
                st.caption(" · ".join(f"{STEP_ICON[s.status]} {s.name}" + (f": {s.detail}" if s.detail else "")
                                      for s in cr.steps))
                if cr.status in ("analysed", "failed"):
                    c1, c2 = st.columns(2)
                    label = "Apply change" if cr.status == "analysed" else "Resume"
                    if c1.button(label, type="primary", key=f"apply::{cr.id}",
                                 help="Updates requirements, design, code and tests, then runs the "
                                      "tests (+ fix loop) and the start check."):
                        run_step(f"Applying {cr.id}...", maintenance_flow.apply_change, cr.id)
                    if c2.button("Discard", key=f"discard::{cr.id}"):
                        maintenance_flow.discard_change(project_dir, cr.id)
                        st.rerun()

    with drift_tab:
        checked = maintenance.drift_checked_at if maintenance else None
        st.caption("Compares the class diagram with the Python code (classes, public methods, "
                   "attributes). " + (f"Last check: {checked}" if checked else "Not checked yet.")
                   + ("" if rep["drift_current"] or not checked else " (outdated)"))
        if st.button("Run drift check", key="drift_tab"):
            run_step(maintenance_flow.STATUS_DRIFT, maintenance_flow.run_drift_check)
        items = maintenance.drift if maintenance else []
        if checked and not items:
            st.success("The class diagram and the code agree.")
        if items:
            c1, c2, c3 = st.columns(3)
            if c1.button("All undecided → update diagram", key="drift_all_diagram"):
                maintenance_flow.set_all_resolutions(project_dir, "diagram")
                st.rerun()
            if c2.button("All undecided → fix code", key="drift_all_code"):
                maintenance_flow.set_all_resolutions(project_dir, "code")
                st.rerun()
            if c3.button("All undecided → ignore", key="drift_all_ignore"):
                maintenance_flow.set_all_resolutions(project_dir, "ignore")
                st.rerun()
            for d in items:
                cols = st.columns([3, 2])
                cols[0].markdown(f"`{d.id}` {d.label}" + (f"  \n<small>{d.file}</small>" if d.file else ""),
                                 unsafe_allow_html=True)
                choice = cols[1].selectbox("Resolution", list(RESOLUTIONS), format_func=RESOLUTIONS.get,
                                           index=list(RESOLUTIONS).index(d.resolution),
                                           key=f"drift::{d.id}::{checked}::{d.resolution}", label_visibility="collapsed")
                if choice != d.resolution:
                    maintenance_flow.set_resolution(project_dir, d.id, choice)
                    st.rerun()
            chosen = sum(1 for d in items if d.resolution in ("diagram", "code"))
            if st.button(f"Apply {chosen} resolution(s)", type="primary", disabled=not chosen,
                         key="drift_apply"):
                run_step("Resolving drift...", maintenance_flow.apply_drift)


def traceability_tab() -> None:
    if doc is None:
        st.info("No requirements yet.")
        return
    rows = traceability.build_for_project(project_dir)
    if design_doc is None:
        st.caption("Use cases and classes appear here once the design (P2) exists.")
    else:
        uncovered = [r.req_id for r in rows if r.kind == "functional" and not r.use_cases]
        traced = sum(1 for r in rows if r.covered)
        tested = sum(1 for r in rows if r.tested)
        st.caption(f"{traced}/{len(rows)} requirements traced to the design · {tested}/{len(rows)} "
                   "referenced by tests"
                   + (f" · not covered by a use case: {', '.join(uncovered)}" if uncovered else ""))
    st.dataframe([{"Requirement": r.req_id, "Title": r.title,
                   "Use cases": ", ".join(r.use_cases), "Classes": ", ".join(r.classes),
                   "Code": ", ".join(f.split("/")[-1] for f in r.code_files),
                   "Tests": ", ".join(f.split("/")[-1] for f in r.test_files)}
                  for r in rows], hide_index=True, use_container_width=True)


with tabs_col:
    tab_names = ["Requirements", "Design", "Code", "Tests", "Deployment", "Maintenance", "Traceability"]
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

    with tabs["Design"]:
        design_tab()

    with tabs["Traceability"]:
        traceability_tab()

    with tabs["Code"]:
        code_tab()

    with tabs["Tests"]:
        tests_tab()

    with tabs["Deployment"]:
        deployment_tab()

    with tabs["Maintenance"]:
        maintenance_tab()
