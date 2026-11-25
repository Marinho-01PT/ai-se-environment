"""UI tests: drive the real Streamlit script with the LLM mocked."""

from pathlib import Path

import httpx2 as httpx
import openai
import pytest
from streamlit.testing.v1 import AppTest

from core import artefact_store
from tests.conftest import questions_reply, spec_reply

APP = str(Path(__file__).resolve().parent.parent / "app" / "main.py")


@pytest.fixture
def app(tmp_path, monkeypatch, fake_llm):
    monkeypatch.setenv("WORKSPACE_DIR", str(tmp_path / "ws"))
    artefact_store.create_project("demo")
    return AppTest.from_file(APP, default_timeout=30).run()


def all_text(at: AppTest) -> str:
    parts = [m.value for m in at.markdown] + [c.value for c in at.caption]
    return "\n".join(parts)


def test_questions_then_requirements(app, fake_llm):
    assert not app.exception
    assert "Waiting for your system description" in all_text(app)

    fake_llm.script(questions_reply(2))
    app.chat_input[0].set_value("A to-do app").run()
    assert not app.exception
    assert "Question number 1?" in all_text(app)
    answer_fields = [t for t in app.text_area if t.label.startswith("Q")]
    assert len(answer_fields) == 2
    assert "Blank = assume: Default assumption number 1" in answer_fields[0].placeholder

    fake_llm.script(spec_reply())
    answer_fields[0].input("Web UI, single user")
    next(b for b in app.button if b.label == "Submit answers").click().run()
    assert not app.exception
    assert any("revision 1 written" in s.value for s in app.success)
    assert "REQ-001: Create task" in all_text(app)
    assert "A1: Web UI, single user" in fake_llm.prompts[-1]


def test_budget_error_is_shown_without_traceback(app, fake_llm):
    req = httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions")
    fake_llm.script(openai.APIStatusError("x", response=httpx.Response(402, request=req), body=None))
    app.chat_input[0].set_value("A to-do app").run()

    assert not app.exception
    assert any("daily OpenRouter budget" in e.value for e in app.error)
    assert "has not been processed yet" in all_text(app)
    assert any(b.label == "Retry" for b in app.button)


def test_invalid_edit_shows_error_and_valid_edit_saves(app, fake_llm):
    fake_llm.script(spec_reply())
    app.chat_input[0].set_value("Detailed description").run()
    editor = next(t for t in app.text_area if t.label == "requirements.md")
    original = editor.value

    editor.input("## Summary\n\nbroken").run()
    next(b for b in app.button if b.label == "Save").click().run()
    assert not app.exception
    assert any("Not saved" in e.value and "missing section" in e.value for e in app.error)

    editor = next(t for t in app.text_area if t.label == "requirements.md")
    editor.input(original.replace("Create task", "Create a task")).run()
    next(b for b in app.button if b.label == "Save").click().run()
    assert not app.exception
    assert any("Saved as revision 2" in s.value for s in app.success)


def test_approve_p1_from_requirements_tab(app, fake_llm):
    approve = [b for b in app.button if b.label.startswith("Approve P1")]
    assert approve and all(b.disabled for b in approve)

    fake_llm.script(spec_reply())
    app.chat_input[0].set_value("Detailed description").run()
    next(b for b in app.button if b.key == "approve_tab").click().run()
    assert not app.exception
    assert any("P1 approved" in s.value for s in app.success)
    # the chat now works on the design (P2)
    assert any("Chat · P2" in s.value for s in app.subheader)
    assert "design" in app.chat_input[0].placeholder
