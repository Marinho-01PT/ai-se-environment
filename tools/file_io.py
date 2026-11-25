"""Sandboxed file read/write restricted to workspace/<project>/.

Every path is given relative to the project directory. Absolute paths, `..` segments and
symlinks that resolve outside the project are rejected with `SandboxError`, so an agent
can never write outside its own workspace.
"""

from __future__ import annotations

from pathlib import Path


class SandboxError(ValueError):
    """A path points outside the project workspace."""


def resolve(project_dir: Path, relative: str | Path) -> Path:
    """Return the absolute path of `relative` inside `project_dir`, or raise SandboxError."""
    rel = Path(relative)
    if rel.is_absolute() or rel.drive or not str(relative).strip():
        raise SandboxError(f"Path must be relative to the project: {relative!s}")
    root = Path(project_dir).resolve()
    target = (root / rel).resolve()
    if target != root and root not in target.parents:
        raise SandboxError(f"Path escapes the project workspace: {relative!s}")
    return target


def read_text(project_dir: Path, relative: str | Path) -> str | None:
    """File contents, or None if the file does not exist."""
    path = resolve(project_dir, relative)
    return path.read_text(encoding="utf-8") if path.is_file() else None


def write_text(project_dir: Path, relative: str | Path, text: str) -> Path:
    """Write atomically (temp file + replace); parent folders are created."""
    path = resolve(project_dir, relative)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    tmp.replace(path)
    return path


def exists(project_dir: Path, relative: str | Path) -> bool:
    return resolve(project_dir, relative).exists()


def fingerprint(project_dir: Path, folders: tuple[str, ...] = ("src", "tests")) -> str:
    """SHA-256 over the paths and contents of all files in `folders` (caches ignored)."""
    import hashlib
    digest = hashlib.sha256()
    for folder in folders:
        for rel in list_files(project_dir, folder):
            if "__pycache__" in rel or rel.endswith(".pyc"):
                continue
            digest.update(rel.encode())
            digest.update((Path(project_dir) / rel).read_bytes())
    return digest.hexdigest()


def list_files(project_dir: Path, relative: str | Path = ".", pattern: str = "*") -> list[str]:
    """Files under `relative` matching `pattern`, as POSIX paths relative to the project."""
    base = resolve(project_dir, relative) if str(relative) != "." else Path(project_dir).resolve()
    if not base.is_dir():
        return []
    root = Path(project_dir).resolve()
    return sorted(p.relative_to(root).as_posix() for p in base.rglob(pattern) if p.is_file())
