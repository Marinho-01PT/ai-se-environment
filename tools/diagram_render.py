"""Mermaid helpers: a lightweight syntax check, a class-diagram parser and HTML rendering.

The check is not a full Mermaid parser (that needs the JavaScript library). It catches the
mistakes LLMs typically make: a wrong or missing header, Markdown fences, unbalanced
brackets/quotes, unquoted brackets inside labels, unclosed `subgraph`/`loop` blocks and
lines a class diagram cannot contain. The browser renders with the real Mermaid library
and shows its error if something still slips through.

`parse_class_diagram` extracts classes, members and relations. P7 drift detection compares
this structure with the generated code.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass, field

DiagramKind = str  # "use_case" | "class" | "sequence" | "deployment"

DIAGRAM_KINDS: tuple[DiagramKind, ...] = ("use_case", "class", "sequence", "deployment")
DIAGRAM_TITLES: dict[DiagramKind, str] = {
    "use_case": "Use case diagram",
    "class": "Class diagram",
    "sequence": "Sequence diagram",
    "deployment": "Deployment diagram",
}

MERMAID_CDN = "https://cdn.jsdelivr.net/npm/mermaid@11/dist/mermaid.esm.min.mjs"

_FLOWCHART_HEADER = re.compile(r"^(flowchart|graph)(\s+(TB|TD|BT|RL|LR))?\s*;?$")
_HEADERS: dict[DiagramKind, re.Pattern[str]] = {
    "use_case": _FLOWCHART_HEADER,
    "deployment": _FLOWCHART_HEADER,
    "class": re.compile(r"^classDiagram(-v2)?\s*$"),
    "sequence": re.compile(r"^sequenceDiagram\s*$"),
}
_EXPECTED_HEADER: dict[DiagramKind, str] = {
    "use_case": "flowchart LR",
    "deployment": "flowchart TB",
    "class": "classDiagram",
    "sequence": "sequenceDiagram",
}

_OPENERS = {"(": ")", "[": "]", "{": "}"}
_CLOSERS = {v: k for k, v in _OPENERS.items()}
_SEQ_BLOCKS = re.compile(r"^(loop|alt|opt|par|critical|break|rect|box)\b")


class DiagramError(ValueError):
    """A Mermaid diagram failed the syntax check."""

    def __init__(self, kind: DiagramKind, problems: list[str]):
        self.kind = kind
        self.problems = problems
        super().__init__(f"{DIAGRAM_TITLES.get(kind, kind)}: " + "; ".join(problems))


# ---------------------------------------------------------------- generic helpers
def _content_lines(text: str) -> list[tuple[int, str]]:
    """(line number, stripped line) for every non-empty, non-comment line."""
    out = []
    for n, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if line and not line.startswith("%%"):
            out.append((n, line))
    return out


def _strip_quoted(line: str) -> str:
    return re.sub(r'"[^"]*"', '""', line)


def _check_brackets(n: int, line: str, labels_need_quotes: bool) -> list[str]:
    """Balanced (), [], {} outside quotes; with `labels_need_quotes`, a bracket inside an
    unquoted label (e.g. `A[Save (draft)]`) is reported, since Mermaid rejects it."""
    stack: list[str] = []
    prev = ""
    for ch in _strip_quoted(line):
        if ch in _OPENERS:
            if labels_need_quotes and stack and prev not in _OPENERS and prev not in "/\\":
                return [f"line {n}: unquoted bracket inside a label; wrap the label in "
                        f'double quotes, e.g. A["text (detail)"]']
            stack.append(ch)
        elif ch in _CLOSERS:
            if not stack or stack[-1] != _CLOSERS[ch]:
                return [f"line {n}: unbalanced '{ch}'"]
            stack.pop()
        prev = ch
    return [f"line {n}: unclosed '{stack[-1]}'"] if stack else []


def _check_quotes(n: int, line: str) -> list[str]:
    return [f"line {n}: odd number of double quotes"] if line.count('"') % 2 else []


# ---------------------------------------------------------------- per-kind checks
def _check_flowchart(lines: list[tuple[int, str]]) -> list[str]:
    problems: list[str] = []
    depth = 0
    for n, line in lines[1:]:
        problems += _check_quotes(n, line)
        if line.count('"') % 2 == 0:
            problems += _check_brackets(n, line, labels_need_quotes=True)
            if _strip_quoted(line).count("|") % 2:
                problems.append(f"line {n}: unbalanced '|' around an edge label")
        if re.match(r"^subgraph\b", line):
            depth += 1
        elif line == "end":
            depth -= 1
            if depth < 0:
                problems.append(f"line {n}: 'end' without a matching 'subgraph'")
                depth = 0
    if depth > 0:
        problems.append(f"{depth} 'subgraph' block(s) not closed with 'end'")
    return problems


def _check_sequence(lines: list[tuple[int, str]]) -> list[str]:
    problems: list[str] = []
    depth = 0
    for n, line in lines[1:]:
        problems += _check_quotes(n, line)
        if ";" in line:
            problems.append(f"line {n}: ';' ends a statement in Mermaid; use ',' instead")
        if _SEQ_BLOCKS.match(line):
            depth += 1
        elif line == "end":
            depth -= 1
            if depth < 0:
                problems.append(f"line {n}: 'end' without a matching loop/alt/opt/par block")
                depth = 0
    if depth > 0:
        problems.append(f"{depth} loop/alt/opt/par block(s) not closed with 'end'")
    return problems


def _check_class(text: str, lines: list[tuple[int, str]]) -> list[str]:
    problems: list[str] = []
    try:
        diagram = parse_class_diagram(text)
    except DiagramError as exc:
        return exc.problems
    if not diagram.classes:
        problems.append("no classes declared")
    return problems


_CHECKS = {
    "use_case": lambda text, lines: _check_flowchart(lines),
    "deployment": lambda text, lines: _check_flowchart(lines),
    "sequence": lambda text, lines: _check_sequence(lines),
    "class": _check_class,
}


def check_mermaid(kind: DiagramKind, text: str) -> list[str]:
    """Problems found in `text` (empty list = looks valid)."""
    if kind not in _HEADERS:
        raise ValueError(f"Unknown diagram kind: {kind}")
    if "```" in text:
        return ["remove the Markdown code fences (```); give plain Mermaid source"]
    lines = _content_lines(text)
    if not lines:
        return ["the diagram is empty"]
    n, header = lines[0]
    if not _HEADERS[kind].match(header):
        return [f"line {n}: must start with '{_EXPECTED_HEADER[kind]}', found '{header[:40]}'"]
    return _CHECKS[kind](text, lines)


def validate_mermaid(kind: DiagramKind, text: str) -> None:
    """Raise DiagramError if `check_mermaid` finds problems."""
    if problems := check_mermaid(kind, text):
        raise DiagramError(kind, problems)


# ---------------------------------------------------------------- class diagram parsing
@dataclass
class ClassInfo:
    name: str
    attributes: list[str] = field(default_factory=list)
    methods: list[str] = field(default_factory=list)
    annotations: list[str] = field(default_factory=list)   # e.g. interface, enumeration


@dataclass
class Relation:
    source: str
    arrow: str
    target: str
    label: str = ""


@dataclass
class ClassDiagram:
    classes: dict[str, ClassInfo] = field(default_factory=dict)
    relations: list[Relation] = field(default_factory=list)


_NAME = r"(?P<name>\w+)(?:~[^~]+~)?"
_CLASS_DECL = re.compile(rf'^class\s+{_NAME}\s*(?:\["[^"]*"\])?\s*(?::::\w+)?\s*(?P<open>\{{)?\s*(?P<close>\}})?$')
_RELATION = re.compile(
    r'^(?P<a>\w+)(?:~[^~]+~)?\s*(?:"[^"]*"\s*)?'
    r"(?P<arrow>(?:<\||\*|o|<)?(?:--|\.\.)(?:\|>|\*|o|>)?)"
    r'\s*(?:"[^"]*"\s*)?(?P<b>\w+)(?:~[^~]+~)?(?:\s*:\s*(?P<label>.*))?$'
)
_MEMBER = re.compile(r"^(?P<cls>\w+)\s*:\s*(?P<member>.+)$")
_ANNOTATION = re.compile(r"^<<(?P<ann>[^>]+)>>\s*(?P<cls>\w+)?$")
_IGNORED = re.compile(r"^(direction\s+\w+|note\b|classDef\b|cssClass\b|style\b|click\b|link\b|callback\b)")
_NAMESPACE = re.compile(r"^namespace\s+\w+\s*\{$")


def _add_member(info: ClassInfo, member: str) -> None:
    member = member.strip()
    if not member:
        return
    ann = _ANNOTATION.match(member)
    if ann and not ann.group("cls"):
        info.annotations.append(ann.group("ann").strip())
    elif "(" in member:
        info.methods.append(member)
    else:
        info.attributes.append(member)


def parse_class_diagram(text: str) -> ClassDiagram:
    """Parse a Mermaid classDiagram. Raises DiagramError on lines it cannot understand."""
    diagram = ClassDiagram()
    problems: list[str] = []
    lines = _content_lines(text)
    current: ClassInfo | None = None   # class whose { body } is open
    namespaces = 0

    def get(name: str) -> ClassInfo:
        return diagram.classes.setdefault(name, ClassInfo(name))

    for n, line in lines[1:]:
        if current is not None:
            if line == "}":
                current = None
            elif "{" in line or "}" in line:
                problems.append(f"line {n}: braces inside the body of class {current.name}")
            else:
                _add_member(current, line)
            continue
        if line == "}":
            if namespaces:
                namespaces -= 1
            else:
                problems.append(f"line {n}: '}}' without an open class body")
        elif m := _CLASS_DECL.match(line):
            info = get(m.group("name"))
            if m.group("open") and not m.group("close"):
                current = info
        elif _NAMESPACE.match(line):
            namespaces += 1
        elif m := _ANNOTATION.match(line):
            if m.group("cls"):
                get(m.group("cls")).annotations.append(m.group("ann").strip())
            else:
                problems.append(f"line {n}: annotation without a class name")
        elif m := _RELATION.match(line):
            get(m.group("a"))
            get(m.group("b"))
            diagram.relations.append(
                Relation(m.group("a"), m.group("arrow"), m.group("b"), (m.group("label") or "").strip()))
        elif m := _MEMBER.match(line):
            _add_member(get(m.group("cls")), m.group("member"))
        elif not _IGNORED.match(line):
            problems.append(f"line {n}: cannot parse '{line[:60]}'")
    if current is not None:
        problems.append(f"class {current.name}: body not closed with '}}'")
    if namespaces:
        problems.append("namespace block not closed with '}'")
    if problems:
        raise DiagramError("class", problems)
    return diagram


# ---------------------------------------------------------------- rendering
def render_html(source: str) -> str:
    """An HTML snippet that renders `source` with Mermaid in the browser (loaded from a CDN).
    Rendering errors are shown inside the snippet instead of a blank frame. Rendering waits
    until the frame is visible: Streamlit builds hidden tabs with zero width, and Mermaid
    would lay the diagram out at 0 px there."""
    return f"""<div id="diagram" class="mermaid" style="font-family:sans-serif;background:#fff;padding:8px;border-radius:6px">{html.escape(source)}</div>
<pre id="error" style="color:#b00020;white-space:pre-wrap;font-size:13px"></pre>
<script type="module">
  const visible = () => new Promise((resolve) => {{
    if (document.documentElement.clientWidth > 0) return resolve();
    const ro = new ResizeObserver(() => {{
      if (document.documentElement.clientWidth > 0) {{ ro.disconnect(); resolve(); }}
    }});
    ro.observe(document.documentElement);
  }});
  try {{
    const {{ default: mermaid }} = await import("{MERMAID_CDN}");
    await visible();
    mermaid.initialize({{ startOnLoad: false, securityLevel: "strict", theme: "default" }});
    await mermaid.run({{ querySelector: "#diagram" }});
  }} catch (err) {{
    document.getElementById("error").textContent =
      "Mermaid could not render this diagram (see the source below): " + (err?.message ?? err);
  }}
</script>"""
