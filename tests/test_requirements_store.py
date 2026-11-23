import json

import pytest

from core import requirements_store as store
from core.requirements_store import IdRegistry, RequirementsParseError, assign_ids
from se_agents.requirements_agent import RequirementsReply
from tests.conftest import BASE_FRS, fr, nfr, spec_reply


def spec(**kw) -> RequirementsReply:
    return RequirementsReply.model_validate(spec_reply(**kw))


def ids(s: RequirementsReply) -> list[str]:
    return [r.id for r in s.functional]


# ---------------------------------------------------------------- persistence + rendering
def test_commit_writes_json_and_markdown(project):
    doc = store.commit_spec(project, spec(), source="agent")
    assert doc.revision == 1
    data = json.loads((project / "requirements.json").read_text())
    assert data["spec"]["functional"][0]["id"] == "REQ-001"
    md = (project / "requirements.md").read_text()
    assert "# Requirements: demo" in md
    assert "### REQ-001: Create task" in md
    assert "### NFR-001: List latency" in md
    assert "1. **Given** a logged-in user **When** they use 'Create task' **Then** it works" in md
    assert "_(source: inferred; related: REQ-001)_" in md
    assert "- Collaboration between users" in md


def test_revision_increments(project):
    store.commit_spec(project, spec(), source="agent")
    assert store.commit_spec(project, spec(), source="agent").revision == 2


def test_markdown_round_trip_is_lossless(project):
    doc = store.commit_spec(project, spec(), source="agent")
    parsed = store.parse_markdown(store.render_markdown(doc))
    assert parsed == doc.spec


def test_render_collapses_newlines_so_parsing_stays_line_based(project):
    item = fr("REQ-001", "Multi\nline", "The system shall\nwrap lines.")
    doc = store.commit_spec(project, spec(functional=[item]), source="agent")
    parsed = store.parse_markdown(store.render_markdown(doc))
    assert parsed.functional[0].statement == "The system shall wrap lines."


# ---------------------------------------------------------------- parsing edits
def test_parse_new_heading_gets_next_id(project):
    store.commit_spec(project, spec(), source="agent")
    md = store.read_markdown(project).replace(
        "## Non-Functional Requirements",
        "### NEW: Edit task\n\n- **Priority:** should\n- **Actors:** User\n"
        "- **Statement:** The system shall allow a user to edit a task title.\n"
        "- **Rationale:** Typos happen.\n\n**Acceptance criteria**\n\n"
        "1. **Given** a task **When** the user renames it **Then** the new title is shown\n\n"
        "## Non-Functional Requirements",
    )
    doc = store.commit_spec(project, store.parse_markdown(md), source="edit")
    assert ids(doc.spec) == ["REQ-001", "REQ-002", "REQ-003", "REQ-004"]


def test_parse_error_reports_line_number(project):
    doc = store.commit_spec(project, spec(), source="agent")
    lines = store.render_markdown(doc).splitlines()
    idx = next(i for i, l in enumerate(lines) if l.startswith("### REQ-002"))
    lines[idx] = "### Complete task"  # heading without id
    with pytest.raises(RequirementsParseError) as exc:
        store.parse_markdown("\n".join(lines))
    assert exc.value.line == idx + 1


def test_parse_error_for_missing_acceptance_criteria(project):
    doc = store.commit_spec(project, spec(), source="agent")
    md = "\n".join(l for l in store.render_markdown(doc).splitlines()
                   if "they use 'Complete task'" not in l)
    with pytest.raises(RequirementsParseError, match=r"REQ-002 \(line \d+\) field 'acceptance_criteria'"):
        store.parse_markdown(md)


def test_parse_rejects_nfr_id_in_functional_section(project):
    doc = store.commit_spec(project, spec(), source="agent")
    md = store.render_markdown(doc).replace("### REQ-002:", "### NFR-009:")
    with pytest.raises(RequirementsParseError, match="wrong section"):
        store.parse_markdown(md)


def test_parse_rejects_missing_section():
    with pytest.raises(RequirementsParseError, match="missing section"):
        store.parse_markdown("## Summary\n\nJust a summary.\n")


# ---------------------------------------------------------------- ID stability
def test_unchanged_requirements_keep_ids_when_reordered_and_extended():
    prev, reg, _ = assign_ids(spec(), None, IdRegistry())
    new = spec(functional=[
        BASE_FRS[2], BASE_FRS[0],                        # reordered, REQ-002 removed
        fr("REQ-004", "Search tasks", "The system shall let a user search tasks by title."),
    ])
    result, reg2, changes = assign_ids(new, prev, reg)
    assert ids(result) == ["REQ-003", "REQ-001", "REQ-004"]
    assert "REQ-002" in reg2.retired


def test_retired_id_is_never_reused():
    prev, reg, _ = assign_ids(spec(), None, IdRegistry())
    without_3 = spec(functional=BASE_FRS[:2])
    mid, reg, _ = assign_ids(without_3, prev, reg)          # REQ-003 retired
    added = spec(functional=BASE_FRS[:2] + [
        fr("REQ-003", "Export tasks", "The system shall export all tasks as a CSV file.")])
    result, reg, _ = assign_ids(added, mid, reg)
    assert ids(result) == ["REQ-001", "REQ-002", "REQ-004"]


def test_llm_recycling_an_id_for_unrelated_content_gets_new_id():
    prev, reg, _ = assign_ids(spec(), None, IdRegistry())
    new = spec(functional=[
        BASE_FRS[0], BASE_FRS[1],
        fr("REQ-003", "Export tasks", "The system shall export all tasks as a CSV file."),
    ])
    result, reg2, changes = assign_ids(new, prev, reg)
    assert ids(result) == ["REQ-001", "REQ-002", "REQ-004"]
    assert "REQ-003" in reg2.retired
    assert any("model reused REQ-003 for unrelated content" in c for c in changes)


def test_lost_ids_are_recovered_by_similarity():
    prev, reg, _ = assign_ids(spec(), None, IdRegistry())
    reworded = [dict(r, id=None) for r in BASE_FRS]
    reworded[1]["statement"] = "The system shall allow a user to mark a task as complete."
    result, _, _ = assign_ids(spec(functional=list(reversed(reworded))), prev, reg)
    assert ids(result) == ["REQ-003", "REQ-002", "REQ-001"]


def test_slightly_modified_requirement_keeps_id():
    prev, reg, _ = assign_ids(spec(), None, IdRegistry())
    changed = [dict(r) for r in BASE_FRS]
    changed[0] = fr("REQ-001", "Create task",
                    "The system shall allow a user to create a task with a title and a due date.")
    result, _, _ = assign_ids(spec(functional=changed), prev, reg)
    assert ids(result) == ["REQ-001", "REQ-002", "REQ-003"]


def test_first_generation_numbers_sequentially_even_with_odd_llm_ids():
    data = [dict(r, id=f"REQ-{n:03d}") for r, n in zip(BASE_FRS, (5, 9, 2))]
    result, reg, _ = assign_ids(spec(functional=data), None, IdRegistry())
    assert ids(result) == ["REQ-001", "REQ-002", "REQ-003"]
    assert reg.next_req == 4


def test_assumption_references_follow_id_remapping():
    data = [dict(r, id=f"REQ-{n:03d}") for r, n in zip(BASE_FRS, (5, 9, 2))]
    s = spec(functional=data, assumptions=[
        {"text": "x", "source": "inferred", "related": ["REQ-009", "REQ-404"]}])
    result, _, _ = assign_ids(s, None, IdRegistry())
    assert result.assumptions[0].related == ["REQ-002"]  # REQ-009 -> REQ-002; unknown dropped


def test_nfr_ids_are_stable_too():
    prev, reg, _ = assign_ids(spec(), None, IdRegistry())
    new = spec(non_functional=[
        nfr(None, "Encrypted storage", "The system shall store passwords hashed with bcrypt.",
            category="security"),
        nfr("NFR-001", "List latency", "The system shall render the task list within 1 s for 1000 tasks."),
    ])
    result, _, _ = assign_ids(new, prev, reg)
    assert [n.id for n in result.non_functional] == ["NFR-002", "NFR-001"]


def test_change_log_lists_added_and_removed(project):
    store.commit_spec(project, spec(), source="agent")
    new = spec(functional=[BASE_FRS[0], BASE_FRS[1],
                           fr(None, "Search tasks", "The system shall let a user search by title.")])
    doc = store.commit_spec(project, new, source="agent")
    assert "added REQ-004: Search tasks" in doc.changes
    assert "removed REQ-003: Delete task (id retired)" in doc.changes
    first = store.load_document(project)
    assert first.revision == 2
