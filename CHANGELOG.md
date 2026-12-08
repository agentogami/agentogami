# Changelog

## [0.1.0] - 2026-10-15

Unreleased local development snapshot; this is not a published release.
The date records this development entry, not a publication date.

- Initial open-source snapshot of **Agentogami** (`agentogami`), including the governed agent runtime (`agentogami.kernel`), HTTP host and CLI (`agentogami.hosts`), resident AI engineer (`clients/brain`), Studio (`ui/`), and Python / TypeScript SDKs (`sdk/`).
- Centralize the core version in `agentogami._version` while preserving `agentogami.__version__`.
- Add offline release metadata validation (`scripts/check_release.py` and `scripts/release_dry_run.py`) using supplied publication evidence.

### Upgrade notes: the 0030 maintenance stop

Migration 0030 (digest-only request keys, `erased_runs`, `artifact_write_intents`) is a contract
step. This release needs one maintenance stop for any database that already holds data:

1. Stop every older deployment (API, workers and scanner).
2. Run `agentogami migrate`. It applies the expand steps and stops at 0029.
3. Run `agentogami migrate --contract`. It applies 0030 and the expand steps queued behind it
   (0031 quality journal, 0032 erased message purge and 0033 quality build tasks) together.
4. Start this release. It refuses to open a database that is still below 0030.

There is no rollback below 0030. Work left pending (an unsettled approval, for example) cannot
cross 0030 through the supported path, and `--contract` refuses it; settle it first. A fresh
database reaches head with both commands.

### Upgrade note: 0040, no mixed-version fleet

Migration 0040 adds the credential card's "belongs only to this client" mark (an expand step). Run
every instance on this build before anyone uses the box: an older build does not clear the mark
when it stores a new value, so a mixed fleet can leave a re-stored credential marked.
