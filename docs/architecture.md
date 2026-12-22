<!-- SPDX-FileCopyrightText: 2026 EsperaLux -->
<!-- SPDX-License-Identifier: MIT -->

# Architecture

`interagents` is a local message bus for AI agent sessions running on the same machine: a
WebSocket server on localhost, agent-neutral CLIs, and SQLite persistence.

## Layers

The runtime lives in `skills/interagents/bin/`. `scripts/architecture_check.py` enforces:

- Core modules import only modules from a strictly lower layer, which also rules out import
  cycles. Every core module must be assigned a layer.
- The core never imports an agent adapter (`adapters/`).
- The storage and snapshot adapters are imported only by the composition root (`bootstrap`);
  the server and the CLIs reach persistence through the port in `ports.py`.
- Persistence libraries are reachable only through their owning module.
- The Codex plugin bundle (`plugins/interagents-codex`) links to the core runtime instead of
  copying it, so the two cannot drift.

Run it with `make architecture-check`.

## Local data

State lives in `~/.esperalux/interagents`. Set `INTERAGENTS_DATA_DIR` to use another
location, including a previous `~/.olimpus/interagents` directory.

## Adapters

`adapters/codex/` holds the Codex monitor; Claude, Kiro and opencode use the same CLIs. See
`docs/adapters/mcp-configs.md`.

## Public repository

This repository does not ship CI workflows: review and checks (`make verify`,
`pre-commit run --all-files`) run locally before merging, so no self-hosted runner is exposed
to forks.
