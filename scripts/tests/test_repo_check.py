# SPDX-FileCopyrightText: 2026 EsperaLux
# SPDX-License-Identifier: MIT
from pathlib import Path

import pytest

from scripts.repo_check import REQUIRED_DIRS, REQUIRED_FILES, main, problems

EXIT_OK = 0
EXIT_REJECTED = 1


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    for name in REQUIRED_FILES:
        write(tmp_path / name, "# documento\n")
    for folder in REQUIRED_DIRS:
        (tmp_path / folder).mkdir()
    write(tmp_path / "CHANGELOG.md", "# Changelog\n\n## [Unreleased]\n")
    write(
        tmp_path / "ENVIRONMENT.md",
        "| Variable | Uso |\n|---|---|\n| `API_URL` | base |\n",
    )
    write(tmp_path / ".env.example", "# ficticio\nAPI_URL=https://api.ejemplo.test\n")
    return tmp_path


def test_complete_repository_passes(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["--root", str(repo)]) == EXIT_OK
    assert capsys.readouterr().out == "repo-check: ok\n"


@pytest.mark.parametrize(
    "name",
    ["SECURITY.md", ".github/dependabot.yml", "LICENSE.txt"],
)
def test_missing_required_file_is_reported(repo: Path, name: str) -> None:
    (repo / name).unlink()
    assert problems(repo) == [f"falta {name}"]


@pytest.mark.parametrize("folder", ["docs"])
def test_missing_required_folder_is_reported(repo: Path, folder: str) -> None:
    (repo / folder).rmdir()
    assert problems(repo) == [f"falta la carpeta {folder}/"]


def test_changelog_without_unreleased_section_is_reported(repo: Path) -> None:
    write(repo / "CHANGELOG.md", "# Changelog\n\n## [0.1.0] - 2026-12-03\n")
    assert problems(repo) == ["CHANGELOG.md no tiene la sección [Unreleased]"]


def test_variable_missing_from_env_example_is_reported(repo: Path) -> None:
    write(repo / ".env.example", "# ficticio\n")
    assert problems(repo) == [
        "ENVIRONMENT.md y .env.example no listan las mismas variables: "
        "solo en ENVIRONMENT.md: API_URL"
    ]


def test_variable_missing_from_environment_doc_is_reported(repo: Path) -> None:
    write(repo / ".env.example", "API_URL=x\nAPI_TOKEN=ficticio\n")
    assert problems(repo) == [
        "ENVIRONMENT.md y .env.example no listan las mismas variables: "
        "solo en .env.example: API_TOKEN"
    ]


@pytest.mark.parametrize(
    ("doc", "text", "reason"),
    [
        ("SECURITY.md", "Se publica con cd.yml\n", "cd.yml"),
        ("README.md", "imagen en ghcr.io/esperalux/x\n", "GHCR"),
        ("docs/migration.md", "Usar la imagen app:latest\n", "latest"),
        (
            "docs/architecture.md",
            "Ver /Users/ana/repos/x\n",
            "ruta absoluta de una máquina",
        ),
        ("AGENTS.md", "Clonar en /home/ana/x\n", "ruta absoluta de una máquina"),
    ],
)
def test_document_citing_a_forbidden_reference_is_reported(
    repo: Path, doc: str, text: str, reason: str
) -> None:
    write(repo / doc, text)
    assert problems(repo) == [f"{doc}:1 cita {reason}"]


def test_code_outside_the_documents_is_not_scanned(repo: Path) -> None:
    write(repo / "plugins" / "x" / "SKILL.md", "Usar la imagen app:latest\n")
    write(repo / "tests" / "fixture.md", "Ver /Users/ana/x\n")
    assert problems(repo) == []


def test_rejected_repository_lists_every_problem_and_fails(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (repo / "SECURITY.md").unlink()
    write(repo / "CHANGELOG.md", "# Changelog\n")
    assert main(["--root", str(repo)]) == EXIT_REJECTED
    assert capsys.readouterr().err.splitlines() == [
        "repo-check: falta SECURITY.md",
        "repo-check: CHANGELOG.md no tiene la sección [Unreleased]",
    ]
