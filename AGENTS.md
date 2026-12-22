<!-- SPDX-FileCopyrightText: 2026 EsperaLux -->
<!-- SPDX-License-Identifier: MIT -->

# AGENTS.md — esperalux-interagents

Local message bus between AI agent sessions on one machine (localhost WebSocket, agent-neutral
CLI, SQLite persistence). Architecture: [`docs/architecture.md`](docs/architecture.md).

- Run `make verify`, `pre-commit run --all-files` and `reuse lint` before a PR.
- Branch from `develop`; Conventional Commits.
- Never print the value of an environment variable or a secret.

## Commands

| Command | Does |
|---|---|
| `make setup` | Dependencies and pre-commit hooks |
| `make test` | Tests with coverage floors |
| `make architecture-check` | Runtime layers |
| `make verify` | All local evidence |

## Gotchas

- `~/.esperalux/interagents` is the data directory of a running bus: neither the
  tests nor agents touch it (tests isolate themselves with `tests/isolation.py`).
- This is a public repository: no local paths, internal names, tickets or `messages.log` data.
