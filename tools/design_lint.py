"""Deterministic design checks (no LLM, no budget) used by the P3 review.

They find cross-diagram inconsistencies that a model easily overlooks:
- a sequence diagram calls a method that the receiving class does not declare;
- a sequence participant is not a class of the class diagram;
- a class has no relation and does not take part in the sequence diagram;
- a class is not traced to any requirement.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from tools.diagram_render import DiagramError, parse_class_diagram

_PARTICIPANT = re.compile(r"^(?P<kind>participant|actor)\s+(?P<id>\w+)(?:\s+as\s+(?P<name>.+))?$")
_MESSAGE = re.compile(
    r"^(?P<a>\w+)\s*(?P<arrow>-->>|->>|-->|->|--x|-x|--\)|-\))\s*[+-]?(?P<b>\w+)\s*:\s*(?P<text>.*)$"
)
_CALL = re.compile(r"^(?P<name>\w+)\s*\(")
_METHOD_NAME = re.compile(r"^[+\-#~]?\s*(?P<name>\w+)\s*\(")


@dataclass
class Finding:
    category: str            # consistency | traceability | cohesion
    severity: str            # high | medium | low
    title: str
    detail: str
    affects: list[str] = field(default_factory=list)   # diagram kinds


@dataclass
class SequenceDiagram:
    participants: dict[str, str] = field(default_factory=dict)   # alias -> name
    actors: set[str] = field(default_factory=set)                # aliases of actors
    calls: list[tuple[str, str, str]] = field(default_factory=list)  # (from, to, method)


def parse_sequence(text: str) -> SequenceDiagram:
    seq = SequenceDiagram()
    for raw in text.splitlines():
        line = raw.strip()
        if m := _PARTICIPANT.match(line):
            alias = m.group("id")
            seq.participants[alias] = (m.group("name") or alias).strip()
            if m.group("kind") == "actor":
                seq.actors.add(alias)
        elif m := _MESSAGE.match(line):
            for alias in (m.group("a"), m.group("b")):
                seq.participants.setdefault(alias, alias)
            call = _CALL.match(m.group("text").strip())
            if call and not m.group("arrow").startswith("--"):   # dashed = reply
                seq.calls.append((m.group("a"), m.group("b"), call.group("name")))
    return seq


def method_names(methods: list[str]) -> set[str]:
    return {m.group("name") for s in methods if (m := _METHOD_NAME.match(s.strip()))}


def lint_design(diagrams: dict[str, str | None], class_reqs: dict[str, list[str]]) -> list[Finding]:
    """Findings for the stored design. `class_reqs` maps class name -> traced REQ/NFR ids."""
    try:
        classes = parse_class_diagram(diagrams.get("class") or "").classes
    except DiagramError:
        return []   # syntax problems are reported by the Mermaid check
    seq = parse_sequence(diagrams.get("sequence") or "")
    findings: list[Finding] = []

    missing: dict[tuple[str, str], int] = {}
    for _, target, method in seq.calls:
        cls = seq.participants.get(target, target)
        if target in seq.actors or cls not in classes:
            continue
        if method not in method_names(classes[cls].methods):
            missing[(cls, method)] = missing.get((cls, method), 0) + 1
    for (cls, method), count in missing.items():
        findings.append(Finding(
            "consistency", "high", f"{cls}.{method}() is called but not declared",
            f"The sequence diagram calls {method}() on {cls} ({count}x), but the class diagram "
            f"does not declare that method. Add it to {cls} or change the message.",
            ["sequence", "class"]))

    for alias, name in seq.participants.items():
        if alias not in seq.actors and name not in classes:
            findings.append(Finding(
                "consistency", "medium", f"Sequence participant {name} is not a class",
                f"'{name}' takes part in the sequence diagram but is not declared in the class "
                "diagram. Use a class name or declare it as an actor.",
                ["sequence", "class"]))

    related = {c for r in parse_class_diagram(diagrams["class"]).relations for c in (r.source, r.target)}
    in_sequence = {seq.participants.get(a, a) for a in seq.participants}
    for name in classes:
        if name not in related and name not in in_sequence:
            findings.append(Finding(
                "cohesion", "low", f"{name} is isolated",
                f"{name} has no relation to another class and does not appear in the sequence "
                "diagram. Connect it or remove it if it is not needed.", ["class"]))
        if not class_reqs.get(name):
            findings.append(Finding(
                "traceability", "low", f"{name} is not traced to a requirement",
                f"No requirement id is linked to {name}. Link the requirements it realises or "
                "remove the class if it serves none.", ["class"]))
    return findings
