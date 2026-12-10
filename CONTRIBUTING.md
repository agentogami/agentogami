# Contributing to Agentogami

Thank you for contributing to Agentogami! Small, focused pull requests backed by offline tests are the fastest to review and merge.

## Ways to Contribute

- **Report a bug:** Open an Issue describing your setup, exact reproduction steps, expected vs. actual behavior, and logs (with all keys/secrets redacted).
- **Propose an enhancement:** Open an Issue explaining the use case first so we can align on design before you invest time coding.
- **Submit a fix or feature:** Comment on the Issue you are tackling and open a pull request against `dev`, our integration branch (`main` holds releases).
- **Report a security issue:** Never post security vulnerabilities in public Issues—follow [SECURITY.md](SECURITY.md).

## Local Setup

Follow the **Development & Offline Test Suite** instructions in [README.md](README.md). Tests require a PostgreSQL 16 database with `pgvector` whose database name ends in `_test`.

## Pull Request Checklist

1. Branch from `dev` in your fork.
2. Read [AGENTS.md](AGENTS.md) and [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) before modifying kernel, gateway, dispatch, or host code.
3. Add or update tests:
   - Bug fixes require a regression test that fails without the fix.
   - Guards, permissions, and approvals must be tested by their attack (proving the forbidden action is refused and recorded), not only the happy path.
   - All tests must remain 100% offline using scripted fakes (`agentogami/testing/`).
   - Never delete, skip, or weaken an existing test to get green.
4. Verify locally before pushing:
   - `.venv/bin/lint-imports`
   - `.venv/bin/alembic heads` (single head; migrations are forward-only with no downgrade functions)
   - `.venv/bin/python scripts/gen_wire_types.py --check`
   - `npm --prefix ui run build && npm --prefix ui run check:design-system` (when touching `ui/` or `packages/brand/`)
5. Dependencies: Pin exact versions in `pyproject.toml`; use permissive licenses only (MIT, BSD, Apache-2.0, MPL—no GPL/LGPL/AGPL packages).

## License of Contributions

By submitting a contribution, you agree that your contribution is licensed under the [Apache License 2.0](LICENSE) (per Section 5 of the license) and that you have the right to submit it. Any code adapted from another open-source project must carry a `# Ported from <repo>@<commit> <path>:<symbol>` comment, retain its license header, and include its notice in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

## Code of Conduct

Please read and follow our [Code of Conduct](CODE_OF_CONDUCT.md).
