"""Requirements artefacts: requirements.json (source of truth) + requirements.md (rendered).

- `commit_spec` assigns stable IDs against the previous document and writes both files.
- `render_markdown` / `parse_markdown` round-trip, so developer edits to the Markdown can be
  validated and folded back into the JSON without drift.

ID stability rules (`assign_ids`):
1. An item keeps an id that exists in the previous document, unless its content shares
   (almost) no words with the previous item of that id. This protects against an LLM
   recycling a deleted item's id for something unrelated.
2. Items without a usable id are matched to unclaimed previous items by word overlap.
3. Anything left is new and gets the next number from the registry.
4. Previous ids that end up unused are retired and never handed out again.
Similarity = Jaccard overlap of stemmed content words (title + statement), ignoring
boilerplate ("the system shall allow ...") and words that occur in most requirements.
Every decision is recorded in the document's `changes` list, so nothing happens silently.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path

from pydantic import BaseModel, Field, ValidationError

from se_agents.requirements_agent import (
    AcceptanceCriterion,
    FunctionalRequirement,
    NonFunctionalRequirement,
    RequirementsReply,
)

JSON_FILE = "requirements.json"
MD_FILE = "requirements.md"
SCHEMA_VERSION = 1

KEEP_ID_MIN_SIMILARITY = 0.1      # keep a model-provided id unless content is unrelated
MATCH_MIN_SIMILARITY = 0.6        # re-attach an id-less item to a previous one
DOMAIN_WORD_SHARE = 0.6           # words in >= 60% of requirements are ignored


class IdRegistry(BaseModel):
    next_req: int = 1
    next_nfr: int = 1
    retired: list[str] = Field(default_factory=list)


class RequirementsDocument(BaseModel):
    schema_version: int = SCHEMA_VERSION
    project: str
    revision: int
    updated_at: str
    source: str                   # "agent" | "edit"
    spec: RequirementsReply       # all ids assigned
    id_registry: IdRegistry
    changes: list[str] = Field(default_factory=list)   # id changes in this revision


class RequirementsParseError(ValueError):
    """The edited Markdown does not follow the expected structure."""

    def __init__(self, message: str, line: int | None = None):
        self.line = line
        super().__init__(f"Line {line}: {message}" if line else message)


# ---------------------------------------------------------------- persistence
def load_document(project_dir: Path) -> RequirementsDocument | None:
    path = Path(project_dir) / JSON_FILE
    if not path.exists():
        return None
    return RequirementsDocument.model_validate_json(path.read_text(encoding="utf-8"))


def read_markdown(project_dir: Path) -> str | None:
    path = Path(project_dir) / MD_FILE
    return path.read_text(encoding="utf-8") if path.exists() else None


def _atomic_write(path: Path, text: str) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def save_document(project_dir: Path, doc: RequirementsDocument) -> None:
    project_dir = Path(project_dir)
    project_dir.mkdir(parents=True, exist_ok=True)
    _atomic_write(project_dir / JSON_FILE, doc.model_dump_json(indent=2) + "\n")
    _atomic_write(project_dir / MD_FILE, render_markdown(doc))


def commit_spec(project_dir: Path, spec: RequirementsReply, source: str) -> RequirementsDocument:
    """Assign stable ids against the previous document, bump the revision, write both files."""
    project_dir = Path(project_dir)
    previous = load_document(project_dir)
    spec, registry, changes = assign_ids(
        spec,
        previous.spec if previous else None,
        previous.id_registry if previous else IdRegistry(),
    )
    doc = RequirementsDocument(
        project=project_dir.name,
        revision=(previous.revision + 1) if previous else 1,
        updated_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        source=source,
        spec=spec,
        id_registry=registry,
        changes=changes,
    )
    save_document(project_dir, doc)
    return doc


# ---------------------------------------------------------------- ID assignment
_STOPWORDS = frozenset("""
a an the and or of to for in on at by with from as is are be been being it its this that these
those their them they his her our your my me we you i can could should shall must will would may
might not no all any each one some such than then so if when while into onto via per able allow
allows allowed let lets system application app""".split())


def _stem(token: str) -> str:
    if len(token) > 3 and token.endswith("s"):
        token = token[:-1]
    return token[:6]


def _tokens(text: str) -> set[str]:
    return {_stem(t) for t in re.findall(r"[a-z0-9]+", text.casefold()) if t not in _STOPWORDS}


def _item_tokens(item: FunctionalRequirement | NonFunctionalRequirement) -> set[str]:
    return _tokens(f"{item.title} {item.statement}")


def _domain_words(token_sets: list[set[str]]) -> set[str]:
    """Words present in most requirements of the previous spec (e.g. 'task' in a to-do app)
    say nothing about identity; ignore them when comparing."""
    if len(token_sets) < 3:
        return set()
    counts: dict[str, int] = {}
    for tokens in token_sets:
        for t in tokens:
            counts[t] = counts.get(t, 0) + 1
    return {t for t, c in counts.items() if c / len(token_sets) >= DOMAIN_WORD_SHARE}


def jaccard(a: set[str], b: set[str]) -> float:
    return len(a & b) / len(a | b) if a and b else 0.0


def _assign(items: list, previous: list, prefix: str, next_num: int, retired: set[str],
            changes: list[str]):
    """Return (items with final ids, remap llm_id->final_id, next_num)."""
    prev_by_id = {p.id: p for p in previous if p.id}
    domain = _domain_words([_item_tokens(x) for x in previous])  # established spec only
    new_tok = [_item_tokens(x) - domain for x in items]
    prev_tok = {pid: _item_tokens(p) - domain for pid, p in prev_by_id.items()}
    final_ids: list[str | None] = [None] * len(items)
    claimed: set[str] = set()

    # 1) keep known ids whose content is still related
    for i, item in enumerate(items):
        pid = item.id
        if pid in prev_by_id and pid not in claimed:
            if jaccard(new_tok[i], prev_tok[pid]) >= KEEP_ID_MIN_SIMILARITY:
                final_ids[i] = pid
                claimed.add(pid)

    # 2) match the rest to unclaimed previous items (best pairs first)
    pairs = sorted(
        ((jaccard(new_tok[i], prev_tok[pid]), i, pid)
         for i in range(len(items)) if final_ids[i] is None
         for pid in prev_by_id if pid not in claimed),
        reverse=True,
    )
    for score, i, pid in pairs:
        if score >= MATCH_MIN_SIMILARITY and final_ids[i] is None and pid not in claimed:
            final_ids[i] = pid
            claimed.add(pid)
            if items[i].id and items[i].id != pid:
                changes.append(f"{items[i].title}: kept {pid} (model proposed {items[i].id})")

    # 3) new ids for everything else
    for i, item in enumerate(items):
        if final_ids[i] is None:
            candidate = f"{prefix}-{next_num:03d}"
            while candidate in retired or candidate in claimed or candidate in prev_by_id:
                next_num += 1
                candidate = f"{prefix}-{next_num:03d}"
            final_ids[i] = candidate
            claimed.add(candidate)
            next_num += 1
            if previous:
                note = f"added {candidate}: {item.title}"
                if item.id in prev_by_id:
                    note += (f" (model reused {item.id} for unrelated content; "
                             f"{item.id} is retired)")
                changes.append(note)

    for pid in sorted(set(prev_by_id) - claimed):
        retired.add(pid)
        changes.append(f"removed {pid}: {prev_by_id[pid].title} (id retired)")

    remap = {item.id: fid for item, fid in zip(items, final_ids) if item.id}
    new_items = [item.model_copy(update={"id": fid}) for item, fid in zip(items, final_ids)]
    return new_items, remap, next_num


def assign_ids(
    spec: RequirementsReply, previous: RequirementsReply | None, registry: IdRegistry
) -> tuple[RequirementsReply, IdRegistry, list[str]]:
    """Return (spec with final ids, updated registry, human-readable list of id changes)."""
    retired = set(registry.retired)
    changes: list[str] = []
    functional, fr_map, next_req = _assign(
        spec.functional, previous.functional if previous else [], "REQ",
        registry.next_req, retired, changes,
    )
    non_functional, nfr_map, next_nfr = _assign(
        spec.non_functional, previous.non_functional if previous else [], "NFR",
        registry.next_nfr, retired, changes,
    )
    remap = {**fr_map, **nfr_map}
    valid = {r.id for r in functional} | {n.id for n in non_functional}
    assumptions = []
    for a in spec.assumptions:
        related = [remap.get(r, r) for r in a.related]
        related = list(dict.fromkeys(r for r in related if r in valid))
        assumptions.append(a.model_copy(update={"related": related}))
    new_spec = spec.model_copy(
        update={"functional": functional, "non_functional": non_functional,
                "assumptions": assumptions}
    )
    new_registry = IdRegistry(
        next_req=max(next_req, registry.next_req),
        next_nfr=max(next_nfr, registry.next_nfr),
        retired=sorted(retired),
    )
    return new_spec, new_registry, changes


# ---------------------------------------------------------------- Markdown rendering
EDIT_HINT = (
    "<!-- Edit freely, but keep the structure: section headings, '### ID: Title' lines and the "
    "'- **Field:** value' lines. To add a requirement use '### NEW: Title'. "
    "Every requirement needs at least one 'N. **Given** ... **When** ... **Then** ...' line. -->"
)


def _one_line(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _render_criteria(criteria: list[AcceptanceCriterion]) -> list[str]:
    lines = ["", "**Acceptance criteria**", ""]
    for n, ac in enumerate(criteria, start=1):
        lines.append(
            f"{n}. **Given** {_one_line(ac.given)} **When** {_one_line(ac.when)} "
            f"**Then** {_one_line(ac.then)}"
        )
    return lines


def render_markdown(doc: RequirementsDocument) -> str:
    s = doc.spec
    out = [
        f"# Requirements: {doc.project}",
        "",
        f"_Revision {doc.revision} · updated {doc.updated_at} · source: {doc.source}_",
        "",
        EDIT_HINT,
        "",
        "## Summary",
        "",
        _one_line(s.summary),
        "",
        "## Actors",
        "",
    ]
    out += [f"- **{_one_line(a.name)}**: {_one_line(a.description)}" for a in s.actors]

    out += ["", "## Functional Requirements"]
    for r in s.functional:
        out += [
            "",
            f"### {r.id}: {_one_line(r.title)}",
            "",
            f"- **Priority:** {r.priority}",
            f"- **Actors:** {', '.join(_one_line(a) for a in r.actors)}",
            f"- **Statement:** {_one_line(r.statement)}",
            f"- **Rationale:** {_one_line(r.rationale)}",
        ]
        out += _render_criteria(r.acceptance_criteria)

    out += ["", "## Non-Functional Requirements"]
    if not s.non_functional:
        out += ["", "_None._"]
    for n in s.non_functional:
        out += [
            "",
            f"### {n.id}: {_one_line(n.title)}",
            "",
            f"- **Category:** {n.category}",
            f"- **Statement:** {_one_line(n.statement)}",
        ]
        out += _render_criteria(n.acceptance_criteria)

    out += ["", "## Assumptions", ""]
    if not s.assumptions:
        out.append("_None._")
    for a in s.assumptions:
        related = f"; related: {', '.join(a.related)}" if a.related else ""
        out.append(f"- {_one_line(a.text)} _(source: {a.source}{related})_")

    out += ["", "## Out of Scope", ""]
    out += [f"- {_one_line(o)}" for o in s.out_of_scope] or ["_None._"]
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------- Markdown parsing
SECTION_KEYS = {
    "summary": "summary",
    "actors": "actors",
    "functional requirements": "functional",
    "non-functional requirements": "non_functional",
    "assumptions": "assumptions",
    "out of scope": "out_of_scope",
}
_ITEM_RE = re.compile(r"^###\s+(?P<id>REQ-\d{3}|NFR-\d{3}|NEW)\s*:\s*(?P<title>.+?)\s*$", re.I)
_FIELD_RE = re.compile(r"^[-*]\s+\*\*(?P<key>[^*:]+):\*\*\s*(?P<value>.*)$")
_AC_RE = re.compile(
    r"^\d+\.\s+\*\*Given\*\*\s+(?P<given>.+?)\s+\*\*When\*\*\s+(?P<when>.+?)\s+"
    r"\*\*Then\*\*\s+(?P<then>.+?)\s*$",
    re.I,
)
_ACTOR_RE = re.compile(r"^[-*]\s+\*\*(?P<name>[^*]+)\*\*\s*:\s*(?P<desc>.+)$")
_ASSUMPTION_RE = re.compile(
    r"^[-*]\s+(?P<text>.+?)\s*(?:_\(source:\s*(?P<source>[\w]+)\s*(?:;\s*related:\s*(?P<related>[^)]*))?\)_)?\s*$"
)
_BULLET_RE = re.compile(r"^[-*]\s+(?P<text>.+)$")


def _is_placeholder(line: str) -> bool:
    return line.strip() in {"_None._", "*None.*"}


def parse_markdown(text: str) -> RequirementsReply:
    """Parse Markdown in the format produced by render_markdown back into a spec.

    Ids may be None (for '### NEW: ...'); run the result through assign_ids/commit_spec.
    Raises RequirementsParseError with a line number for structural problems.
    """
    section: str | None = None
    seen_sections: set[str] = set()
    summary: list[str] = []
    actors: list[dict] = []
    assumptions: list[dict] = []
    out_of_scope: list[str] = []
    items: dict[str, list[dict]] = {"functional": [], "non_functional": []}
    current: dict | None = None
    in_comment = False

    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        # skip HTML comments (possibly multi-line)
        if in_comment:
            in_comment = "-->" not in line
            continue
        if line.startswith("<!--"):
            in_comment = "-->" not in line
            continue
        if not line or line.startswith("# ") or (line.startswith("_Revision") and section is None):
            continue

        if line.startswith("## "):
            name = line[3:].strip().casefold()
            if name not in SECTION_KEYS:
                raise RequirementsParseError(
                    f"unknown section '{line[3:].strip()}'. Allowed: "
                    + ", ".join(k.title() for k in SECTION_KEYS), lineno)
            section = SECTION_KEYS[name]
            seen_sections.add(section)
            current = None
            continue

        if section is None:
            raise RequirementsParseError("text before the first '## ' section", lineno)
        if _is_placeholder(line):
            continue

        if section == "summary":
            summary.append(line)
        elif section == "actors":
            m = _ACTOR_RE.match(line)
            if not m:
                raise RequirementsParseError("actor lines must look like '- **Name**: description'", lineno)
            actors.append({"name": m["name"], "description": m["desc"]})
        elif section == "assumptions":
            m = _ASSUMPTION_RE.match(line)
            if not m:
                raise RequirementsParseError("assumption lines must start with '- '", lineno)
            related = [r.strip() for r in (m["related"] or "").split(",") if r.strip()]
            assumptions.append({"text": m["text"], "source": m["source"] or "inferred",
                                "related": related})
        elif section == "out_of_scope":
            m = _BULLET_RE.match(line)
            if not m:
                raise RequirementsParseError("out-of-scope lines must start with '- '", lineno)
            out_of_scope.append(m["text"])
        else:  # functional / non_functional
            if line.startswith("###"):
                m = _ITEM_RE.match(line)
                expected = "REQ" if section == "functional" else "NFR"
                if not m:
                    raise RequirementsParseError(
                        f"requirement headings must look like '### {expected}-001: Title' "
                        "or '### NEW: Title'", lineno)
                rid = m["id"].upper()
                if rid != "NEW" and not rid.startswith(expected):
                    raise RequirementsParseError(
                        f"{rid} is in the wrong section (expected {expected}-...)", lineno)
                current = {"id": None if rid == "NEW" else rid, "title": m["title"],
                           "acceptance_criteria": [], "_line": lineno}
                items[section].append(current)
                continue
            if current is None:
                raise RequirementsParseError("content outside a '### ' requirement block", lineno)
            if line.casefold().strip("*: ") == "acceptance criteria":
                continue
            if m := _FIELD_RE.match(line):
                key = m["key"].strip().casefold()
                value = m["value"].strip()
                if key == "actors":
                    current["actors"] = [a.strip() for a in value.split(",") if a.strip()]
                elif key in {"priority", "category"}:
                    current[key] = value.casefold()
                elif key in {"statement", "rationale"}:
                    current[key] = value
                else:
                    raise RequirementsParseError(f"unknown field '{m['key']}'", lineno)
            elif m := _AC_RE.match(line):
                current["acceptance_criteria"].append(
                    {"given": m["given"], "when": m["when"], "then": m["then"]})
            else:
                raise RequirementsParseError(
                    "expected a '- **Field:** value' line or an acceptance criterion "
                    "'N. **Given** ... **When** ... **Then** ...'", lineno)

    missing = {"summary", "actors", "functional"} - seen_sections
    if missing:
        raise RequirementsParseError(
            "missing section(s): " + ", ".join(sorted(m.replace("_", " ").title() for m in missing)))

    data = {
        "status": "requirements",
        "summary": " ".join(summary),
        "actors": actors,
        "functional": [{k: v for k, v in i.items() if k != "_line"} for i in items["functional"]],
        "non_functional": [{k: v for k, v in i.items() if k != "_line"}
                           for i in items["non_functional"]],
        "assumptions": assumptions,
        "out_of_scope": out_of_scope,
    }
    try:
        return RequirementsReply.model_validate(data)
    except ValidationError as err:
        raise RequirementsParseError(_friendly_validation(err, data, items)) from err


def _friendly_validation(err: ValidationError, data: dict, items: dict) -> str:
    msgs = []
    for e in err.errors():
        loc = e["loc"]
        where = ".".join(str(p) for p in loc)
        if len(loc) >= 2 and loc[0] in ("functional", "non_functional") and isinstance(loc[1], int):
            item = items[loc[0]][loc[1]]
            where = f"{item['id'] or 'NEW: ' + item['title']} (line {item['_line']})"
            if len(loc) > 2:
                where += f" field '{loc[2]}'"
        msgs.append(f"{where}: {e['msg']}")
    return "Invalid requirements: " + "; ".join(msgs)

