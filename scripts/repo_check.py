# SPDX-FileCopyrightText: 2026 EsperaLux
# SPDX-License-Identifier: MIT
"""Estructura obligatoria del repositorio.

Solo biblioteca estándar: corre con `uv run --no-project python -m scripts.repo_check`,
sin depender del stack del repo.
"""

import argparse
import re
import sys
from collections.abc import Iterator, Sequence
from pathlib import Path

ROOT_DOCS = (
    "README.md",
    "CHANGELOG.md",
    "AGENTS.md",
    "CONTRIBUTING.md",
    "CODE_OF_CONDUCT.md",
    "SECURITY.md",
    "ENVIRONMENT.md",
)
REQUIRED_FILES = (
    *ROOT_DOCS,
    "LICENSE.txt",
    "REUSE.toml",
    "Makefile",
    ".env.example",
    ".pre-commit-config.yaml",
    ".gitignore",
    ".gitattributes",
    ".github/PULL_REQUEST_TEMPLATE.md",
    ".github/ISSUE_TEMPLATE/bug_report.md",
    ".github/ISSUE_TEMPLATE/feature_request.md",
    ".github/dependabot.yml",
    ".github/commit_template.txt",
)
REQUIRED_DIRS = ("docs",)
DOC_FOLDERS = ("docs", ".agents")
FORBIDDEN = (
    (re.compile(r"\bcd\.yml\b"), "cd.yml"),
    (re.compile(r"ghcr\.io|\bGHCR\b"), "GHCR"),
    (re.compile(r"\blatest\b"), "latest"),
    (re.compile(r"(?:/Users|/home)/[\w.-]+/"), "ruta absoluta de una máquina"),
)
ENV_DOC_NAME = re.compile(r"^\|\s*`([A-Z][A-Z0-9_]*)`", re.MULTILINE)
ENV_EXAMPLE_NAME = re.compile(r"^([A-Z][A-Z0-9_]*)=", re.MULTILINE)


def problems(root: Path) -> list[str]:
    found = [f"falta {name}" for name in REQUIRED_FILES if not (root / name).is_file()]
    found += [
        f"falta la carpeta {name}/"
        for name in REQUIRED_DIRS
        if not (root / name).is_dir()
    ]
    found += changelog_problems(root / "CHANGELOG.md")
    found += env_problems(root / "ENVIRONMENT.md", root / ".env.example")
    found += [p for doc in documents(root) for p in forbidden_references(root, doc)]
    return found


def changelog_problems(path: Path) -> list[str]:
    if not path.is_file() or "## [Unreleased]" in read(path):
        return []
    return ["CHANGELOG.md no tiene la sección [Unreleased]"]


def env_problems(doc: Path, example: Path) -> list[str]:
    documented = set(ENV_DOC_NAME.findall(read(doc)))
    declared = set(ENV_EXAMPLE_NAME.findall(read(example)))
    sides = [
        f"solo en {name}: {', '.join(sorted(extra))}"
        for name, extra in (
            ("ENVIRONMENT.md", documented - declared),
            (".env.example", declared - documented),
        )
        if extra
    ]
    if not sides:
        return []
    return [
        f"ENVIRONMENT.md y .env.example no listan las mismas variables: {'; '.join(sides)}"
    ]


def documents(root: Path) -> Iterator[Path]:
    yield from (root / name for name in ROOT_DOCS if (root / name).is_file())
    for folder in DOC_FOLDERS:
        yield from sorted((root / folder).rglob("*.md"))


def forbidden_references(root: Path, doc: Path) -> list[str]:
    relative = doc.relative_to(root).as_posix()
    return [
        f"{relative}:{number} cita {reason}"
        for number, line in enumerate(read(doc).splitlines(), start=1)
        for pattern, reason in FORBIDDEN
        if pattern.search(line)
    ]


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8") if path.is_file() else ""


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="repo-check")
    parser.add_argument("--root", type=Path, default=Path())
    root = parser.parse_args(argv).root
    found = problems(root)
    for problem in found:
        print(f"repo-check: {problem}", file=sys.stderr)
    if not found:
        print("repo-check: ok")
    return 1 if found else 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main(sys.argv[1:]))
