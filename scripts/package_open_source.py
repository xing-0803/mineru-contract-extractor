#!/usr/bin/env python3
"""Build a source archive from the explicitly allowed repository files."""

from __future__ import annotations

import argparse
import zipfile
from pathlib import Path


ALLOWED_ROOT_FILES = {".gitignore", "README.md", "requirements.txt", "SECURITY.md", "SKILL.md"}
ALLOWED_DIRECTORIES = {".github", "agents", "references", "scripts", "tests"}
EXCLUDED_PARTS = {".git", ".mypy_cache", ".pytest_cache", ".ruff_cache", "__pycache__"}


def collect_release_files(root: Path) -> list[Path]:
    """Return relative paths selected by the release allow-list."""
    release_files: list[Path] = []
    for name in sorted(ALLOWED_ROOT_FILES):
        if (root / name).is_file():
            release_files.append(Path(name))
    for directory in sorted(ALLOWED_DIRECTORIES):
        base = root / directory
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*")):
            if path.is_file() and not any(part in EXCLUDED_PARTS for part in path.relative_to(root).parts):
                release_files.append(path.relative_to(root))
    return release_files


def build_archive(root: Path, output: Path) -> list[Path]:
    files = collect_release_files(root)
    output.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for relative_path in files:
            archive.write(root / relative_path, relative_path.as_posix())
    return files


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Create a source archive from allow-listed files")
    parser.add_argument("--output", type=Path, required=True, help="Destination ZIP file")
    args = parser.parse_args(argv)
    root = Path(__file__).parents[1]
    files = build_archive(root, args.output)
    print(f"Created {args.output} with {len(files)} allow-listed files")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
