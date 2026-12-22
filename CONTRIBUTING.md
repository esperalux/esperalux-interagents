<!-- SPDX-FileCopyrightText: 2026 EsperaLux -->
<!-- SPDX-License-Identifier: MIT -->

# Contributing

1. Fork the repository and branch from `develop`.
2. Write the failing test first, then the code. Coverage target: 98.5 % of lines and branches.
3. Use Conventional Commits (`feat: …`, `fix: …`).
4. Before opening a PR, run `make verify` and `pre-commit run --all-files`, and paste the
   result in the PR. `make verify` runs lint, format check, tests, `architecture-check` and
   `repo-check`.
5. Keep a PR to one purpose and at most 30 code files. Update `CHANGELOG.md` under `[Unreleased]`.
6. Never print or commit the value of an environment variable or a secret.

By contributing you agree your work is released under the MIT license (see `LICENSE.txt`).
