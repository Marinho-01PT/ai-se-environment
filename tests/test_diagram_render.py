"""Mermaid syntax check and class-diagram parser."""

import pytest

from tests.conftest import CLASS_DIAGRAM, DEPLOYMENT_DIAGRAM, SEQUENCE_DIAGRAM, USE_CASE_DIAGRAM
from tools.diagram_render import (
    DiagramError,
    check_mermaid,
    parse_class_diagram,
    render_html,
    validate_mermaid,
)


@pytest.mark.parametrize("kind, text", [
    ("use_case", USE_CASE_DIAGRAM), ("class", CLASS_DIAGRAM),
    ("sequence", SEQUENCE_DIAGRAM), ("deployment", DEPLOYMENT_DIAGRAM),
])
def test_valid_diagrams_pass(kind, text):
    assert check_mermaid(kind, text) == []


@pytest.mark.parametrize("kind, text, expected", [
    ("class", "flowchart LR\n A --> B", "must start with 'classDiagram'"),
    ("use_case", "```mermaid\nflowchart LR\n A --> B\n```", "code fences"),
    ("use_case", "  \n%% only a comment\n", "empty"),
    ("use_case", "flowchart LR\n A[Save (draft)] --> B", "unquoted bracket"),
    ("deployment", "flowchart TB\n subgraph S[\"Server\"]\n A[\"API\"]", "not closed with 'end'"),
    ("deployment", "flowchart TB\n A[\"API\" --> B", "unclosed '['"),
    ("use_case", 'flowchart LR\n A -->|"label B', "odd number of double quotes"),
    ("sequence", "sequenceDiagram\n A->>B: hi\n loop every day\n A->>B: ping", "not closed"),
    ("sequence", "sequenceDiagram\n A->>B: save; reload", "';'"),
    ("class", "classDiagram\n class A {\n +int x\n", "body not closed"),
    ("class", "classDiagram\n class A\n this is not mermaid", "cannot parse"),
])
def test_typical_mistakes_are_reported(kind, text, expected):
    problems = check_mermaid(kind, text)
    assert any(expected in p for p in problems), problems


def test_quoted_labels_may_contain_brackets():
    assert check_mermaid("use_case", 'flowchart LR\n A["Save (draft)"] --> B([stadium])') == []


def test_validate_raises_with_all_problems():
    with pytest.raises(DiagramError) as exc:
        validate_mermaid("sequence", "sequenceDiagram\n a; b\n alt x")
    assert len(exc.value.problems) == 2


def test_parse_class_diagram_extracts_members_and_relations():
    text = """classDiagram
      class Repo~T~ {
        <<interface>>
        +save(item: T) T
      }
      class Event {
        +int id
        +str title
      }
      Event : +reschedule(start: datetime) None
      Calendar "1" *-- "0..*" Event : contains
      Repo <|.. EventRepo
      direction LR
    """
    d = parse_class_diagram(text)
    assert set(d.classes) == {"Repo", "Event", "Calendar", "EventRepo"}
    assert d.classes["Event"].attributes == ["+int id", "+str title"]
    assert d.classes["Event"].methods == ["+reschedule(start: datetime) None"]
    assert d.classes["Repo"].annotations == ["interface"]
    rel = d.relations[0]
    assert (rel.source, rel.arrow, rel.target, rel.label) == ("Calendar", "*--", "Event", "contains")
    assert d.relations[1].arrow == "<|.."


def test_render_html_escapes_source():
    out = render_html('flowchart LR\n A["<script>x</script>"]')
    assert "<script>x</script>" not in out and "&lt;script&gt;" in out
    assert "mermaid" in out
