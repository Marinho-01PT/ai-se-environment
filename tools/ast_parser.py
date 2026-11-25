"""Static analysis of generated Python code (no code is executed).

Used by P4 to check generated files (syntax, planned classes present, internal imports
resolve), to give the code agent the interfaces of files it depends on, and by P7 to
compare the code with the class diagram (drift detection).
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass, field

REQ_REF = re.compile(r"\b(?:REQ|NFR)-\d{3}\b")


@dataclass
class PyClass:
    name: str
    bases: list[str] = field(default_factory=list)
    methods: dict[str, str] = field(default_factory=dict)      # name -> signature line
    attributes: list[str] = field(default_factory=list)        # annotated class/instance attrs


@dataclass
class PyModule:
    classes: dict[str, PyClass] = field(default_factory=dict)
    functions: dict[str, str] = field(default_factory=dict)    # name -> signature line
    imports: list[tuple[str, list[str], int]] = field(default_factory=list)  # (module, names, level)
    req_refs: set[str] = field(default_factory=set)


def syntax_error(source: str) -> str | None:
    """None if `source` parses, else a short message with the line number."""
    try:
        ast.parse(source)
    except SyntaxError as err:
        return f"line {err.lineno}: {err.msg}"
    return None


def _signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
    returns = f" -> {ast.unparse(node.returns)}" if node.returns else ""
    return f"{prefix} {node.name}({ast.unparse(node.args)}){returns}"


def _attributes(node: ast.ClassDef) -> list[str]:
    attrs: list[str] = []
    for item in node.body:
        if isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
            attrs.append(item.target.id)
    init = next((i for i in node.body if isinstance(i, ast.FunctionDef) and i.name == "__init__"), None)
    if init:
        for sub in ast.walk(init):
            targets = sub.targets if isinstance(sub, ast.Assign) else [sub.target] if isinstance(sub, ast.AnnAssign) else []
            for t in targets:
                if isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and t.value.id == "self":
                    if t.attr not in attrs:
                        attrs.append(t.attr)
    return attrs


def parse_module(source: str) -> PyModule:
    """Classes, functions, imports and REQ/NFR references of a module (raises SyntaxError)."""
    tree = ast.parse(source)
    mod = PyModule(req_refs=set(REQ_REF.findall(source)))
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            cls = PyClass(node.name, [ast.unparse(b) for b in node.bases], attributes=_attributes(node))
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    cls.methods[item.name] = _signature(item)
            mod.classes[node.name] = cls
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            mod.functions[node.name] = _signature(node)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            mod.imports.append((node.module or "", [a.name for a in node.names], node.level))
        elif isinstance(node, ast.Import):
            for a in node.names:
                mod.imports.append((a.name, [], 0))
    return mod


def interface(source: str) -> str:
    """A compact stub of the public interface (classes, method signatures, docstring first
    lines), given to the code agent for files the current file depends on."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return "# (file has a syntax error; interface unavailable)"
    lines: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            bases = f"({', '.join(ast.unparse(b) for b in node.bases)})" if node.bases else ""
            lines.append(f"class {node.name}{bases}:")
            if doc := ast.get_docstring(node):
                lines.append(f'    """{doc.splitlines()[0]}"""')
            for item in node.body:
                if isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
                    lines.append(f"    {ast.unparse(item)}")
                elif isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    deco = "".join(f"    @{ast.unparse(d)}\n" for d in item.decorator_list)
                    lines.append(f"{deco}    {_signature(item)}: ...")
            lines.append("")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and not node.name.startswith("_"):
            lines.append(f"{_signature(node)}: ...")
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            text = ast.unparse(node)
            if len(text) <= 120:
                lines.append(text)
    return "\n".join(lines).strip()


def module_name(path: str) -> str | None:
    """'calendar_app/domain/event.py' -> 'calendar_app.domain.event' (None for non-Python)."""
    if not path.endswith(".py"):
        return None
    parts = path[:-3].split("/")
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def internal_import_problems(files: dict[str, str], package: str) -> list[str]:
    """Imports of `package.*` that point to a missing module or a name the module does not
    define. `files` maps paths (relative to src/) to source."""
    modules: dict[str, PyModule] = {}
    for path, source in files.items():
        name = module_name(path)
        if name is None:
            continue
        try:
            modules[name] = parse_module(source)
        except SyntaxError:
            continue    # reported separately
    problems: list[str] = []
    for path, source in files.items():
        name = module_name(path)
        if name not in modules:
            continue
        pkg_parts = name.split(".") if path.endswith("__init__.py") else name.split(".")[:-1]
        for module, names, level in modules[name].imports:
            if level:   # relative import -> absolute
                base = pkg_parts[: len(pkg_parts) - (level - 1)] if level > 1 else pkg_parts
                module = ".".join(base + ([module] if module else []))
            if not (module == package or module.startswith(package + ".")):
                continue
            if module not in modules:
                # `from pkg import submodule` is fine if the submodule exists
                if not all(f"{module}.{n}" in modules for n in names) or not names:
                    problems.append(f"{path}: imports missing module {module}")
                continue
            target = modules[module]
            defined = set(target.classes) | set(target.functions) | _module_level_names(files, module)
            for n in names:
                if n != "*" and n not in defined and f"{module}.{n}" not in modules:
                    problems.append(f"{path}: {module} does not define {n}")
    return problems


def _module_level_names(files: dict[str, str], module: str) -> set[str]:
    path = next((p for p in files if module_name(p) == module), None)
    if path is None:
        return set()
    names: set[str] = set()
    for node in ast.parse(files[path]).body:
        if isinstance(node, ast.Assign):
            names |= {t.id for t in node.targets if isinstance(t, ast.Name)}
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            names |= {(a.asname or a.name).split(".")[0] for a in node.names}
    return names
