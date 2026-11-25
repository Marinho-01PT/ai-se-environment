"""Static checks and interface extraction for the generated browser frontend (HTML/JS).

Convention used by the code agent: every JavaScript file is a classic script (an IIFE that
publishes its classes on `window`), and each HTML page loads all scripts it needs with
`<script src>` in dependency order. `frontend_problems` checks that wiring statically:
- every `<script src>` / stylesheet `<link href>` points to an existing file;
- every planned JavaScript file is loaded by a page (directly or via an ES `import`).
"""

from __future__ import annotations

import posixpath
import re

_SCRIPT_SRC = re.compile(r"<script\b[^>]*\bsrc\s*=\s*[\"']([^\"']+)[\"']", re.IGNORECASE)
_LINK_HREF = re.compile(r"<link\b[^>]*\brel\s*=\s*[\"']stylesheet[\"'][^>]*\bhref\s*=\s*[\"']([^\"']+)[\"']"
                        r"|<link\b[^>]*\bhref\s*=\s*[\"']([^\"']+)[\"'][^>]*\brel\s*=\s*[\"']stylesheet[\"']",
                        re.IGNORECASE)
_IMPORT = re.compile(r"""^\s*import\s+(?:[^'"]+\s+from\s+)?['"]([^'"]+)['"]""", re.MULTILINE)
_JS_DECL = re.compile(r"^\s*(?:export\s+)?(?:async\s+)?(?:class|function)\s+\w+.*$", re.MULTILINE)
_JS_PUBLISH = re.compile(r"^\s*(?:window|root|globalThis)(?:\.\w+)*\.\w+\s*=\s*\w+\s*;?\s*$", re.MULTILINE)
_JS_METHOD = re.compile(r"^\s{2,6}(?:static\s+)?(?:async\s+)?(?!if\b|for\b|while\b|switch\b|catch\b|function\b)"
                        r"[A-Za-z_$][\w$]*\s*\([^)]*\)\s*\{\s*$", re.MULTILINE)


def _is_external(url: str) -> bool:
    return url.startswith(("http://", "https://", "//", "data:"))


def resolve_url(page: str, url: str, static_dir: str) -> str:
    """Path (relative to src/) a URL in `page` refers to. Root-relative URLs ('/x.js',
    '/static/x.js') map to the static folder, which the backend serves at both places."""
    url = url.split("?")[0].split("#")[0]
    if url.startswith("/static/"):
        return posixpath.normpath(posixpath.join(static_dir, url[len("/static/"):]))
    if url.startswith("/"):
        return posixpath.normpath(posixpath.join(static_dir, url[1:]))
    return posixpath.normpath(posixpath.join(posixpath.dirname(page), url))


def frontend_problems(files: dict[str, str], package: str) -> list[str]:
    """Wiring problems of the HTML/JS files in `files` (paths relative to src/)."""
    static_dir = f"{package}/static"
    pages = [p for p in files if p.endswith(".html")]
    scripts = [p for p in files if p.endswith(".js")]
    problems: list[str] = []
    loaded: set[str] = set()
    for page in pages:
        html = files[page]
        for src in _SCRIPT_SRC.findall(html):
            if _is_external(src):
                problems.append(f"{page}: loads an external script {src} (no CDN allowed)")
                continue
            target = resolve_url(page, src, static_dir)
            if target in files:
                loaded.add(target)
            else:
                problems.append(f"{page}: <script src=\"{src}\"> points to a missing file ({target})")
        for groups in _LINK_HREF.findall(html):
            href = groups[0] or groups[1]
            if not _is_external(href) and resolve_url(page, href, static_dir) not in files:
                problems.append(f"{page}: stylesheet {href} points to a missing file")
    # ES module imports make further scripts reachable
    queue = list(loaded)
    while queue:
        current = queue.pop()
        for spec in _IMPORT.findall(files.get(current, "")):
            if spec.startswith((".", "/")):
                target = resolve_url(current, spec, static_dir)
                if target in files and target not in loaded:
                    loaded.add(target)
                    queue.append(target)
    if pages:
        for script in sorted(set(scripts) - loaded):
            problems.append(f"{script} is not loaded by any HTML page (add a <script src> tag)")
    return problems


_ELEMENT_WITH_ID = re.compile(r"<([a-zA-Z][\w-]*)\b([^>]*?)\bid\s*=\s*[\"']([^\"']+)[\"']([^>]*)>")
_ATTR = re.compile(r"\b(class|type|name|data-[\w-]+)\s*=\s*[\"']([^\"']*)[\"']")


def html_interface(html: str) -> str:
    """The DOM contract of a page: every element with an id (tag, id, class/type/data-*),
    plus the scripts it loads. Scripts must use exactly these ids."""
    lines = ["Elements with ids (use exactly these in document.getElementById / querySelector):"]
    for tag, before, element_id, after in _ELEMENT_WITH_ID.findall(html):
        attrs = " ".join(f'{k}="{v}"' for k, v in _ATTR.findall(before + after))
        lines.append(f"  <{tag} id=\"{element_id}\"{' ' + attrs if attrs else ''}>")
    srcs = _SCRIPT_SRC.findall(html)
    if srcs:
        lines.append("Scripts loaded in this order: " + ", ".join(srcs))
    return "\n".join(lines)


def unloaded_scripts(page: str, html: str, planned_scripts: list[str], static_dir: str) -> list[str]:
    """Planned scripts that `html` does not load with a <script src> tag."""
    loaded = {resolve_url(page, s, static_dir) for s in _SCRIPT_SRC.findall(html) if not _is_external(s)}
    return [s for s in planned_scripts if s not in loaded]


def js_interface(source: str, max_lines: int = 60) -> str:
    """Classes, functions, methods and globals a script publishes (for the code agent)."""
    found: list[tuple[int, str]] = []
    for pattern in (_JS_DECL, _JS_METHOD, _JS_PUBLISH):
        for m in pattern.finditer(source):
            found.append((m.start(), m.group(0).rstrip().rstrip("{").rstrip()))
    lines = [text for _, text in sorted(found)]
    if len(lines) > max_lines:
        lines = lines[:max_lines] + [f"// ... {len(lines) - max_lines} more"]
    return "\n".join(lines)
