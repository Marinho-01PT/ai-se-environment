"""P4 Code agent: generates the source code in src/ from the approved design.

Two kinds of calls:
1. `run_plan_agent` (structured, one call): a file plan that assigns every class of the
   class diagram to exactly one file, plus package name, framework, entrypoint and pip
   dependencies. The plan is checked against the class diagram (repair retry on errors).
2. `run_file_agent` (one call per file, plain text): the complete content of one file.
   The reply is checked in code (Python syntax, planned classes defined); on a problem the
   error goes back to the model once, then CodeGenerationError is raised.

Python backend + static HTML/JS frontend: UI classes become JavaScript classes in files
under <package>/static/, served by the backend. The web framework comes from the design,
otherwise FastAPI.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from core.llm import LLMError, make_agent, run_structured_sync, run_text_sync
from se_agents.design_agent import DesignReply
from se_agents.requirements_agent import RequirementsReply
from tools.ast_parser import parse_module, syntax_error
from tools.frontend_check import unloaded_scripts

MAX_FILES = 25
FRAMEWORKS = ("flask", "fastapi")
ALLOWED_EXTENSIONS = (".py", ".html", ".js", ".css")
_PATH_RE = re.compile(r"^[a-z_][a-z0-9_]*(/[A-Za-z0-9_.\-]+)+$")

Text = Annotated[str, Field(min_length=1)]


class CodeGenerationError(LLMError):
    """The model did not produce a valid file after one repair attempt."""


class _Model(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="ignore")


# ---------------------------------------------------------------- plan models
class PlannedFile(_Model):
    path: str = Field(description="Relative to src/, e.g. 'calendar_app/services/event_service.py'.")
    purpose: Text = Field(description="One sentence: what this file contains.")
    classes: list[str] = Field(default_factory=list,
                               description="Class-diagram classes implemented in this file.")
    req_ids: list[str] = Field(default_factory=list)
    depends_on: list[str] = Field(default_factory=list,
                                  description="Planned files whose interfaces this file uses.")

    @property
    def language(self) -> str:
        return {".py": "python", ".html": "html", ".js": "javascript", ".css": "css"}[
            Path(self.path).suffix]


class CodePlan(_Model):
    package: str = Field(pattern=r"^[a-z_][a-z0-9_]*$", description="Python package name.")
    framework: Literal["flask", "fastapi"]
    entrypoint: str = Field(description="Planned module that starts the app, e.g. '<package>/__main__.py'.")
    run_command: Text = Field(description="Command run from src/, e.g. 'python -m calendar_app'.")
    dependencies: list[str] = Field(min_length=1, description="pip requirement specifiers.")
    files: list[PlannedFile] = Field(min_length=1, max_length=MAX_FILES)

    def file(self, path: str) -> PlannedFile | None:
        return next((f for f in self.files if f.path == path), None)

    def order(self) -> list[PlannedFile]:
        """Files in dependency order (dependencies first). Assumes no cycles."""
        done: list[str] = []
        pending = {f.path: f for f in self.files}
        while pending:
            ready = [p for p, f in pending.items() if all(d in done or d not in pending
                                                          for d in f.depends_on)]
            for p in sorted(ready):
                done.append(p)
                del pending[p]
        return [self.file(p) for p in done]

    def _extra_problems(self) -> list[str]:
        return []

    @model_validator(mode="after")
    def _check(self) -> CodePlan:
        if problems := plan_problems(self) + self._extra_problems():
            raise ValueError("; ".join(problems))
        return self


def _has_cycle(plan: CodePlan) -> bool:
    graph = {f.path: [d for d in f.depends_on if plan.file(d)] for f in plan.files}
    state: dict[str, int] = {}

    def visit(node: str) -> bool:
        if state.get(node) == 1:
            return True
        if state.get(node) == 2:
            return False
        state[node] = 1
        if any(visit(n) for n in graph[node]):
            return True
        state[node] = 2
        return False

    return any(visit(n) for n in graph)


def plan_problems(plan: CodePlan) -> list[str]:
    problems: list[str] = []
    paths = [f.path for f in plan.files]
    if dupes := sorted({p for p in paths if paths.count(p) > 1}):
        problems.append(f"duplicate paths: {', '.join(dupes)}")
    for p in paths:
        if not _PATH_RE.match(p) or ".." in p:
            problems.append(f"invalid path '{p}' (relative, lowercase package first, no '..')")
        elif not p.endswith(ALLOWED_EXTENSIONS):
            problems.append(f"'{p}': only {', '.join(ALLOWED_EXTENSIONS)} files can be planned")
        elif not p.startswith(plan.package + "/"):
            problems.append(f"'{p}' must be inside the package folder '{plan.package}/'")
    if plan.entrypoint not in paths or not plan.entrypoint.endswith(".py"):
        problems.append(f"entrypoint '{plan.entrypoint}' must be a planned .py file")
    for f in plan.files:
        if unknown := [d for d in f.depends_on if d not in paths]:
            problems.append(f"{f.path}: depends_on unknown files {unknown}")
        if f.classes and f.path.endswith((".html", ".css")):
            problems.append(f"{f.path}: classes can only be implemented in .py or .js files")
    if _has_cycle(plan):
        problems.append("depends_on contains a cycle")
    if not any(plan.framework in d.lower() for d in plan.dependencies):
        problems.append(f"dependencies must include {plan.framework}")
    return problems


def plan_model_for(class_names: list[str]) -> type[CodePlan]:
    """A CodePlan that must place every class of the class diagram in exactly one file."""

    class CodePlanForDesign(CodePlan):
        model_config = ConfigDict(title="CodePlan")

        def _extra_problems(self) -> list[str]:
            placed = [c for f in self.files for c in f.classes]
            problems = []
            if missing := [c for c in class_names if c not in placed]:
                problems.append(f"classes not assigned to any file: {', '.join(missing)}")
            if unknown := sorted({c for c in placed if c not in class_names}):
                problems.append(f"unknown classes (not in the class diagram): {', '.join(unknown)}")
            if dupes := sorted({c for c in placed if placed.count(c) > 1}):
                problems.append(f"classes assigned to more than one file: {', '.join(dupes)}")
            return problems

    return CodePlanForDesign


# ---------------------------------------------------------------- instructions
PLAN_INSTRUCTIONS = """\
You are a senior Python developer planning the source tree for an approved UML design.
The code generator will then write each planned file in a separate step, so the plan must
be complete and unambiguous.

Rules:
- Target: Python 3.12 backend plus a static HTML/JavaScript frontend served by the backend.
- Framework: use the web framework named in the design (summary, deployment diagram or
  guidance). If none is named, use "fastapi". Allowed: "flask" or "fastapi".
- Everything lives in one package folder named after the system in snake_case
  (e.g. calendar_app/). Organise by layer: <package>/domain/, <package>/services/,
  <package>/persistence/, <package>/api/ (create sub-packages as needed; __init__.py files
  are added automatically, do not plan them).
- Every class of the class diagram is assigned to exactly one file:
  - backend classes to .py files (one main class per module; small related classes such as
    exceptions or value objects may share a module);
  - browser/UI classes (pages, dialogs, panels, banners) to JavaScript files under
    <package>/static/ (e.g. <package>/static/app.js); add <package>/static/index.html
    (and optionally styles.css) without classes.
- Plan <package>/app.py with an app factory `create_app(...)` that wires all components and
  accepts the database path (or other storage location) as a parameter, so tests can pass a
  temporary path. Plan <package>/__main__.py as the entrypoint: it reads host, port and
  database path from defaults/environment and starts the server. run_command is then
  "python -m <package>".
- dependencies: only what is really needed, with version ranges (e.g. "flask>=3.0,<4").
  Use the standard library where possible (sqlite3, datetime, json, logging).
- depends_on: the planned files whose classes/functions this file imports or calls
  (for JavaScript: the API module whose endpoints it calls). No cycles.
- req_ids: the requirement ids the file helps realise (from the class trace).
"""

FILE_INSTRUCTIONS = """\
You are a senior Python developer. You write ONE complete source file of a project, exactly
as planned, consistent with the UML design, the requirements and the interfaces of the
files it depends on.

Rules for every file:
- Complete, working code. No placeholders, no "TODO", no "...", no pseudo code.
- Implement the behaviour the requirements and acceptance criteria describe, including the
  exact error messages and edge cases. Methods and attributes follow the class diagram
  (names in snake_case, same parameters); add private helpers where useful.
- Reference requirement ids in docstrings or comments where they are implemented,
  e.g. "Validate the title (REQ-002)."
Python files:
- Python 3.12, `from __future__ import annotations`, type hints, docstrings, standard
  library first. Only import third-party packages listed in the plan's dependencies.
- Import project modules absolutely: `from <package>.domain.event import Event`, and only
  names that exist in the given interfaces (or that this plan makes the file define).
- No code runs at import time except definitions (the entrypoint uses
  `if __name__ == "__main__":`). Never hard-code absolute paths; static files are found
  relative to the package (pathlib.Path(__file__).parent / "static").
JavaScript/HTML/CSS files:
- Plain browser JavaScript (ES2020 classes, fetch, no build step, no external CDN), calling
  the backend's JSON API exactly as the API module defines it.
- Every .js file is a classic script, NOT an ES module: wrap it in an IIFE and publish its
  classes/functions on `window` (e.g. `window.EventFormDialog = EventFormDialog;`). Use
  other scripts only through the window names shown in their interfaces.
- An HTML page is written first and is the DOM contract: give every element a script needs
  a stable id, and load EVERY planned script with its own `<script src="...">` tag
  (no type="module"), in dependency order (API client first, bootstrap script last), with
  URLs relative to the page (index.html lives in <package>/static/, so `js/app.js` means
  <package>/static/js/app.js).
- A script finds elements ONLY by the ids listed in the page interface it is given; never
  invent ids or create the page structure a second time.
Reply with the file content only, in ONE fenced code block.
"""


# ---------------------------------------------------------------- prompt building
def code_spec(spec: RequirementsReply) -> dict:
    """Requirements for the code generator, including the acceptance criteria."""
    return {
        "summary": spec.summary,
        "functional": [
            {"id": r.id, "title": r.title, "statement": r.statement, "priority": r.priority,
             "acceptance_criteria": [f"Given {c.given}, when {c.when}, then {c.then}"
                                     for c in r.acceptance_criteria]}
            for r in spec.functional
        ],
        "non_functional": [{"id": r.id, "statement": r.statement} for r in spec.non_functional],
        "assumptions": [a.text for a in spec.assumptions],
    }


def design_for_prompt(design: DesignReply) -> str:
    trace = [{"class": c.name, "responsibility": c.responsibility, "req_ids": c.req_ids}
             for c in design.classes]
    return "\n\n".join([
        f"Summary: {design.summary}",
        "Classes:\n" + json.dumps(trace, indent=1),
        "Class diagram (Mermaid):\n" + design.class_diagram,
        "Sequence diagram (Mermaid):\n" + design.sequence_diagram,
        "Deployment diagram (Mermaid):\n" + design.deployment_diagram,
    ])


@dataclass
class PlanInput:
    spec: RequirementsReply
    design: DesignReply
    guidance: list[str] = field(default_factory=list)
    current: CodePlan | None = None
    feedback: list[str] = field(default_factory=list)


def build_plan_prompt(inp: PlanInput) -> str:
    parts = ["## Requirements", json.dumps(code_spec(inp.spec), indent=1),
             "## Approved design", design_for_prompt(inp.design)]
    if inp.guidance:
        parts += ["## Developer guidance"] + [f"- {g}" for g in inp.guidance]
    if inp.current is not None:
        parts.append("## Current plan\n" + inp.current.model_dump_json(indent=1))
    if inp.feedback:
        parts += ["## Developer feedback to apply now"] + [f"- {f}" for f in inp.feedback]
    parts.append("## Task\nReturn the complete file plan.")
    return "\n\n".join(parts)


@dataclass
class FileInput:
    spec: RequirementsReply
    design: DesignReply
    plan: CodePlan
    file: PlannedFile
    interfaces: dict[str, str] = field(default_factory=dict)   # path -> interface/content
    current: str | None = None                                 # existing content (regeneration)
    feedback: list[str] = field(default_factory=list)


def build_file_prompt(inp: FileInput) -> str:
    plan_overview = [{"path": f.path, "purpose": f.purpose, "classes": f.classes}
                     for f in inp.plan.files]
    parts = [
        "## Requirements", json.dumps(code_spec(inp.spec), indent=1),
        "## Approved design", design_for_prompt(inp.design),
        f"## Project plan\npackage: {inp.plan.package}, framework: {inp.plan.framework}, "
        f"entrypoint: {inp.plan.entrypoint}, run: {inp.plan.run_command}\n"
        f"dependencies: {', '.join(inp.plan.dependencies)}\n" + json.dumps(plan_overview, indent=1),
    ]
    if inp.interfaces:
        parts.append("## Interfaces of files this file depends on (already generated)")
        for path, text in inp.interfaces.items():
            lang = "python" if path.endswith(".py") else ""
            parts.append(f"### {path}\n```{lang}\n{text}\n```")
    if inp.current is not None:
        parts.append(f"## Current content of {inp.file.path}\n```\n{inp.current}\n```")
    if inp.feedback:
        parts += ["## Developer feedback to apply now"] + [f"- {f}" for f in inp.feedback]
    f = inp.file
    parts.append(
        f"## Task\nWrite the complete file `{f.path}`.\nPurpose: {f.purpose}\n"
        f"Classes to implement: {', '.join(f.classes) or '(none)'}\n"
        f"Requirements: {', '.join(f.req_ids) or '(see plan)'}")
    return "\n\n".join(parts)


# ---------------------------------------------------------------- reply handling
_FENCE = re.compile(r"```([\w+-]*)[ \t]*\n(.*?)\n?```", re.DOTALL)
_LANG_ALIASES = {"python": {"python", "py"}, "javascript": {"javascript", "js"},
                 "html": {"html"}, "css": {"css"}}


def extract_code(reply: str, language: str | None = None) -> str:
    """The largest fenced block in `language` (else the largest block), or the whole reply."""
    blocks = _FENCE.findall(reply)
    aliases = _LANG_ALIASES.get(language or "", set())
    tagged = [code for tag, code in blocks if tag.lower() in aliases]
    candidates = tagged or [code for _, code in blocks]
    text = max(candidates, key=len) if candidates else reply
    return text.strip("\n") + "\n"


def file_problems(file: PlannedFile, content: str, plan: CodePlan | None = None) -> list[str]:
    if not content.strip():
        return ["the file is empty"]
    if file.path.endswith(".html") and plan is not None:
        scripts = [f.path for f in plan.order() if f.path.endswith(".js")]
        if missing := unloaded_scripts(file.path, content, scripts, f"{plan.package}/static"):
            return [f"the page must load every planned script with its own <script src> tag; "
                    f"missing: {', '.join(missing)}"]
    if file.path.endswith(".py"):
        if err := syntax_error(content):
            return [f"Python syntax error at {err}"]
        defined = set(parse_module(content).classes)
        if missing := [c for c in file.classes if c not in defined]:
            return [f"classes not defined in this file: {', '.join(missing)}"]
    elif file.path.endswith(".js"):
        if missing := [c for c in file.classes if not re.search(rf"\bclass\s+{c}\b", content)]:
            return [f"JavaScript classes not defined: {', '.join(missing)}"]
    elif file.path.endswith(".html") and "<html" not in content.lower():
        return ["the HTML file has no <html> element"]
    return []


# ---------------------------------------------------------------- run
def wire_frontend(plan: CodePlan) -> CodePlan:
    """The HTML page is the DOM contract: pages are generated first (they know every planned
    script from the plan and must load all of them), and every script and stylesheet depends
    on the pages, so it is written against the page's real element ids."""
    pages = [f.path for f in plan.files if f.path.endswith(".html")]
    files = []
    for f in plan.files:
        if f.path.endswith(".html"):
            deps = [d for d in f.depends_on if not d.endswith((".js", ".css", ".html"))]
        elif f.path.endswith((".js", ".css")):
            deps = list(dict.fromkeys(pages + f.depends_on))
        else:
            deps = f.depends_on
        files.append(f.model_copy(update={"depends_on": deps}))
    return plan.model_copy(update={"files": files})


def run_plan_agent(inp: PlanInput, project_dir: Path | None = None) -> CodePlan:
    agent = make_agent("Code Planner", PLAN_INSTRUCTIONS)
    names = [c.name for c in inp.design.classes]
    plan = run_structured_sync(agent, build_plan_prompt(inp), plan_model_for(names), project_dir)
    return wire_frontend(plan)


def run_file_agent(inp: FileInput, project_dir: Path | None = None) -> str:
    agent = make_agent("Code Generator", FILE_INSTRUCTIONS)
    prompt = build_file_prompt(inp)
    content = extract_code(run_text_sync(agent, prompt, project_dir), inp.file.language)
    if not (problems := file_problems(inp.file, content, inp.plan)):
        return content
    repair = (f"{prompt}\n\nYour previous version of the file:\n```\n{content}```\n\n"
              f"It has these problems: {'; '.join(problems)}\n"
              "Return the corrected complete file in one fenced code block.")
    content = extract_code(run_text_sync(agent, repair, project_dir), inp.file.language)
    if problems := file_problems(inp.file, content, inp.plan):
        raise CodeGenerationError(
            f"The generated {inp.file.path} is still invalid after one repair attempt "
            f"({'; '.join(problems)}). Retry, or give feedback for this file.")
    return content
