"""Workspace snapshots and manifests used by the checker and checkpoints."""

from __future__ import annotations

import hashlib
import shutil
import tempfile
from pathlib import Path

IGNORE = (
    ".git",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def workspace_manifest(root: str | Path) -> dict:
    base = Path(root)
    files: list[dict] = []
    if base.exists():
        for path in sorted(base.rglob("*")):
            if not path.is_file():
                continue
            rel_path = path.relative_to(base)
            if any(part in IGNORE for part in rel_path.parts):
                continue
            rel = rel_path.as_posix()
            try:
                files.append(
                    {
                        "path": rel,
                        "size": path.stat().st_size,
                        "sha256": _sha256(path),
                    }
                )
            except OSError:
                continue
    digest = hashlib.sha256(
        "\n".join(f"{item['path']}:{item['sha256']}" for item in files).encode()
    ).hexdigest()
    return {"files": files, "digest": digest}


def copy_workspace(root: str | Path, destination: str | Path) -> Path:
    source = Path(root)
    target = Path(destination)
    target.mkdir(parents=True, exist_ok=True)
    if source.exists():
        shutil.copytree(
            source,
            target,
            dirs_exist_ok=True,
            ignore=shutil.ignore_patterns(*IGNORE),
        )
    return target


def create_checker_snapshot(root: str | Path) -> tuple[Path, dict]:
    directory = Path(tempfile.mkdtemp(prefix="nox-check-"))
    copy_workspace(root, directory)
    return directory, workspace_manifest(directory)


def remove_snapshot(directory: str | Path) -> None:
    shutil.rmtree(directory, ignore_errors=True)
