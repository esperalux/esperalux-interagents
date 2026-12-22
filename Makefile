# SPDX-FileCopyrightText: 2026 EsperaLux
# SPDX-License-Identifier: MIT
#
# Objetivos estándar. Los del stack fallan con PENDIENTE hasta que el repo
# elige stack: un `make verify` en verde sin pruebas reales sería evidencia falsa.

.PHONY: help setup install dev test lint format format-check typecheck architecture-check \
        verify repo-check template-check  migrate migration clean coverage-floor

VENV := .venv
PYTEST := $(VENV)/bin/pytest
COVERAGE := $(VENV)/bin/coverage
DEV_REQS := requirements-dev.txt
RUNTIME_REQS := skills/interagents/requirements.txt
DEPS_STAMP := $(VENV)/.deps-stamp
# Pisos de no regresión (docs/coverage.md): el total heredado del origen está por debajo de 98.5 %.
TOTAL_FLOOR := 98.5
FLOORED_FILES_MIN := 98.5
FLOORED_FILES := skills/interagents/bin/interagents.py skills/interagents/bin/mcp_stdio.py

PENDIENTE = @echo "PENDIENTE(stack): configurar '$@' en el Makefile (ver README.md)" >&2; exit 1
UV_PY = uv run --no-project -q

help: ## Lista los objetivos
	@grep -E '^[a-zA-Z_-]+:.*## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*## "}; {printf "  %-20s %s\n", $$1, $$2}'

setup: install ## Dependencias y hooks de pre-commit
	pre-commit install

install: ## Entorno virtual local con las dependencias
	$(MAKE) --no-print-directory $(DEPS_STAMP)

dev: ## Sin servicio con recarga: el bus se levanta con el primer listener
	@echo "interagents no es un servicio: el servidor del bus lo levanta el primer listener (ver README.md)." >&2

test: ## Pruebas con cobertura (pisos de no regresión)
	$(PYTEST) -q --cov --cov-report=
	@$(MAKE) --no-print-directory coverage-floor

lint: $(DEPS_STAMP) ## Lint del stack (ruff; línea base documentada en pyproject.toml)
	$(VENV)/bin/ruff check .

format: $(DEPS_STAMP) ## Formatea el código
	$(VENV)/bin/ruff format .

format-check: $(DEPS_STAMP) ## Verifica el formato sin escribir
	$(VENV)/bin/ruff format --check .

typecheck: ## Tipos del stack
	@echo "PENDIENTE(decisión): el origen no configura chequeo de tipos." >&2; exit 1

architecture-check: ## Capas, adapters y enlaces simbólicos de plugins
	python3 -I scripts/architecture_check.py

repo-check: ## Estructura obligatoria
	@command -v uv >/dev/null || { echo "repo-check: falta uv (https://docs.astral.sh/uv/)" >&2; exit 1; }
	$(UV_PY) python -m scripts.repo_check

verify: lint format-check test architecture-check repo-check ## Evidencia local del PR (tipos sin configurar)

template-check: repo-check ## Evidencia propia de la plantilla: estructura y pruebas del verificador
	$(UV_PY) --with 'pytest==9.2.0' --with 'pytest-cov==7.1.0' python -m pytest scripts/tests -q --no-header \
		-p no:cacheprovider --cov=scripts --cov-branch --cov-fail-under=98.5

migrate: ## Aplica migraciones (solo repos con base de datos)
	$(PENDIENTE)

migration: ## Crea una migración (solo repos con base de datos)
	$(PENDIENTE)

coverage-floor:
	@echo "Cobertura total línea+rama (piso $(TOTAL_FLOOR)):"
	@$(COVERAGE) report --precision=2 --format=total --fail-under=$(TOTAL_FLOOR)
	@for f in $(FLOORED_FILES); do \
		echo "$$f (piso $(FLOORED_FILES_MIN)):"; \
		$(COVERAGE) report --precision=2 --format=total --include="$$f" --fail-under=$(FLOORED_FILES_MIN) || exit 1; \
	done

$(DEPS_STAMP): $(DEV_REQS) $(RUNTIME_REQS)
	@command -v uv >/dev/null 2>&1 && { uv venv $(VENV) && uv pip install -p $(VENV) -r $(DEV_REQS); } \
		|| { python3 -m venv $(VENV) && $(VENV)/bin/pip install -r $(DEV_REQS); }
	@touch $(DEPS_STAMP)

test: $(DEPS_STAMP)

clean: ## Borra artefactos de build y caches
	rm -rf .pytest_cache .mypy_cache .ruff_cache .coverage coverage.xml htmlcov dist build
	find . -type d -name __pycache__ -prune -exec rm -rf {} +
