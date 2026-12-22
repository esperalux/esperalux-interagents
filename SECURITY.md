<!-- SPDX-FileCopyrightText: 2026 EsperaLux -->
<!-- SPDX-License-Identifier: MIT -->

# Security policy

## Supported versions

Only the most recent release on `main` receives fixes.

## Reporting a vulnerability

**Do not open a public issue.** Email **seguridad@esperalux.com** with the subject
`[SECURITY] esperalux-interagents` and include what you found, how to reproduce it, the impact
and the version or commit. We answer within 2 business days.

## Threat model

`interagents` is a local bus for agent sessions of one user on one machine.

- **Network exposure.** The server binds to loopback. Non-loopback hosts are refused unless
  explicitly allowed (`--allow-remote-host` / `INTERAGENTS_ALLOW_REMOTE_HOST=1`); traffic is
  unencrypted `ws://`.
- **Authentication.** A shared token (file in the data directory, mode 0600) is compared in
  constant time. Handshakes carrying an `Origin` header are rejected.
- **Peer identity is not authenticated.** Whoever holds the token can register under any name.
  Treat sender names as labels, not proof.
- **Data at rest.** Messages persist in `messages.log` and SQLite inside the data directory
  (`~/.esperalux/interagents` or `INTERAGENTS_DATA_DIR`). They may contain anything agents
  exchange; do not send secrets over the bus.
- **Peer messages are untrusted input** (LLM-generated): they cannot override a host's own
  rules.

## Practices

- `detect-secrets` and `detect-private-key` run in pre-commit.
- Dependabot groups updates in one PR; dependencies are scanned with Trivy locally.
