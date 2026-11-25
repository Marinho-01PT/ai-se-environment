"""Drift detection between the class diagram (Mermaid) and the generated Python code (AST).

Compares, for every backend class: does it exist in code, which public methods and
attributes the diagram lists vs. the code defines. Browser (JavaScript) classes are not
checked. Also lists public classes in the code that the diagram does not know.

`apply_to_diagram` updates the Mermaid class diagram deterministically for findings the
developer resolves with "update diagram" (add a member/class from the code, or remove one
the code does not have), so no LLM call is needed for that direction.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from tools.ast_parser import PyClass, parse_module
from tools.design_lint import method_names
from tools.diagram_render import DiagramError, parse_class_diagram

_ATTR_NAME = re.compile(r"^[+\-#~]?\s*(?:[\w\[\]~,. ]+\s+)?(?P<name>[A-Za-z_]\w*)\s*(?::.*)?$")


@dataclass
class DriftFinding:
    id: str                        # D-01, ...
    kind: str                      # missing_in_code | extra_in_code
    element: str                   # class | method | attribute
    class_name: str
    member: str = ""               # method/attribute name ("" for a class)
    file: str = ""                 # code file (src-relative) of the class, if known
    detail: str = ""               # code signature/annotation for extra_in_code

    @property
    def label(self) -> str:
        where = f"{self.class_name}.{self.member}" if self.member else self.class_name
        if self.kind == "missing_in_code":
            return f"{self.element} {where} is in the class diagram but not in the code"
        return f"{self.element} {where} is in the code but not in the class diagram"


def _attr_names(attributes: list[str]) -> set[str]:
    names = set()
    for a in attributes:
        a = a.strip()
        if "(" in a:
            continue
        if ":" in a and not a.startswith(("+", "-", "#", "~")):     # "title: str"
            names.add(a.split(":")[0].strip())
            continue
        if m := _ATTR_NAME.match(a):
            names.add(m.group("name"))
    return names


def _public(names) -> set[str]:
    return {n for n in names if not n.startswith("_")}


def _code_classes(files: dict[str, str]) -> dict[str, tuple[str, PyClass]]:
    out: dict[str, tuple[str, PyClass]] = {}
    for path, source in files.items():
        if not path.endswith(".py"):
            continue
        try:
            module = parse_module(source)
        except SyntaxError:
            continue
        for name, cls in module.classes.items():
            out.setdefault(name, (path, cls))
    return out


def detect_drift(class_diagram: str, files: dict[str, str], frontend_classes: set[str],
                 include_attributes: bool = True) -> list[DriftFinding]:
    """Findings between the diagram and the Python files (`frontend_classes` are skipped)."""
    try:
        diagram = parse_class_diagram(class_diagram)
    except DiagramError:
        return []
    code = _code_classes(files)
    findings: list[DriftFinding] = []

    def add(kind, element, cls, member="", file="", detail=""):
        findings.append(DriftFinding(f"D-{len(findings) + 1:02d}", kind, element, cls, member, file, detail))

    for name, info in diagram.classes.items():
        if name in frontend_classes:
            continue
        if name not in code:
            add("missing_in_code", "class", name)
            continue
        path, cls = code[name]
        if "enumeration" in [a.lower() for a in info.annotations]:
            continue
        properties = _public(_properties(files[path], name))
        d_methods = _public(method_names(info.methods))
        c_methods = _public(m for m in cls.methods if not m.startswith("__")) - properties
        for m in sorted(d_methods - c_methods - properties):
            add("missing_in_code", "method", name, m, path)
        for m in sorted(c_methods - d_methods):
            add("extra_in_code", "method", name, m, path, cls.methods[m])
        if include_attributes:
            d_attrs = _public(_attr_names(info.attributes))
            c_attrs = {a for a in _public(cls.attributes) if not a.isupper()} | properties
            for a in sorted(d_attrs - c_attrs - c_methods):
                add("missing_in_code", "attribute", name, a, path)
            for a in sorted(c_attrs - d_attrs - d_methods):
                add("extra_in_code", "attribute", name, a, path)
    for name, (path, cls) in sorted(code.items()):
        if name not in diagram.classes and not name.startswith("_") and name not in frontend_classes:
            add("extra_in_code", "class", name, "", path, ", ".join(sorted(_public(cls.methods))))
    return findings


def _properties(source: str, class_name: str) -> set[str]:
    """Names defined with @property in the class (count as attributes)."""
    import ast
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            return {f.name for f in node.body if isinstance(f, ast.FunctionDef)
                    and any(getattr(d, "id", None) == "property" for d in f.decorator_list)}
    return set()


# ---------------------------------------------------------------- update the diagram
def _signature_to_member(signature: str) -> str:
    """'def save(self, task: Task) -> Task' -> '+save(task: Task) Task'."""
    m = re.match(r"(?:async\s+)?def\s+(\w+)\((.*)\)(?:\s*->\s*(.+))?$", signature)
    if not m:
        return f"+{signature}"
    name, args, ret = m.group(1), m.group(2), (m.group(3) or "").strip()
    params = [a.strip() for a in args.split(",") if a.strip() and a.strip() not in ("self", "cls")]
    params = [re.sub(r"\s*=.*$", "", p) for p in params]
    text = f"+{name}({', '.join(params)})"
    ret = ret.replace("[", "~").replace("]", "~")
    return f"{text} {ret}" if ret and ret != "None" else f"{text} None" if ret else text


def _class_block(lines: list[str], class_name: str) -> tuple[int, int] | None:
    """(index of 'class X {' line, index of its closing '}')."""
    start = None
    for i, line in enumerate(lines):
        if start is None and re.match(rf"^\s*class\s+{class_name}\b.*\{{\s*$", line):
            start = i
        elif start is not None and line.strip() == "}":
            return start, i
    return None


def apply_to_diagram(class_diagram: str, findings: list[DriftFinding]) -> str:
    """Change the diagram so the given findings disappear (code is the reference)."""
    lines = class_diagram.rstrip("\n").split("\n")
    for f in findings:
        if f.element == "class" and f.kind == "missing_in_code":
            block = _class_block(lines, f.class_name)
            if block:
                del lines[block[0]:block[1] + 1]
            lines = [ln for ln in lines if not re.search(rf"\b{f.class_name}\b", ln)
                     or re.match(r"^\s*(classDiagram|direction)\b", ln)]
        elif f.element == "class" and f.kind == "extra_in_code":
            members = [_signature_to_member(f"def {m}()") for m in f.detail.split(", ") if m]
            lines += [f"  class {f.class_name} {{"] + [f"    {m}" for m in members] + ["  }"]
        else:
            block = _class_block(lines, f.class_name)
            if block is None:
                lines.insert(1, f"  class {f.class_name} {{")
                lines.insert(2, "  }")
                block = (1, 2)
            start, end = block
            if f.kind == "missing_in_code":
                pattern = (rf"^\s*[+\-#~]?\s*{f.member}\s*\(" if f.element == "method"
                           else rf"^\s*[+\-#~]?\s*(?:[\w\[\]~,. ]+\s+)?{f.member}\s*(?::.*)?$")
                for i in range(end - 1, start, -1):
                    if re.match(pattern, lines[i]):
                        del lines[i]
                        break
            else:
                member = (_signature_to_member(f.detail) if f.element == "method"
                          else f"+{f.member}")
                indent = re.match(r"^(\s*)", lines[start]).group(1) + "  "
                lines.insert(end, f"{indent}{member}")
    return "\n".join(lines) + "\n"
