# Explicit native release prerequisites

This provisions test resources for04.57 and04.07. The separate trusted
SQL/SSH phase below adds its own acceptance evidence. Neither phase enables a
product image or publishes a release. Renderer, Studio and the combined release
have separate gates; Studio remains closed until its provisioning is complete.

For deployment-specific fixed helper egress IP verification, destination
allowlists, trusted SQL/SSH custody and binary distribution obligations, use the
[delivery runbook](DELIVERY.md). Native receipts do not prove a deployed egress IP
or clear pending matching source/distribution materials.

From the checked-out repository, with its absolute environment interpreter:

```text
<venv-python> -I scripts/native_release_checks.py --output-dir <fresh-absolute-directory> --download-inputs --accept-locked-inventory
```

Set `AGENTOGAMI_TEST_DATABASE_URL` to the explicitly approved test Postgres database
and `AGENTOGAMI_REQUIRE_POSTGRES=1`, `PYTHONUTF8=1`. Local current migrations use the
existing pgvector test resource on55433. CI supplies its isolated service URL.
The environment needs the product/test dependencies, exact `PyMySQL==1.2.3`,
cryptography, Docker's Linux/amd64 containerd image store and an existing Buildx
builder supporting OCI contexts/export. `--builder NAME` selects that builder;
the helper does not create/reconfigure a builder or daemon. Classic Docker
stores which lose the OCI manifest identity are refused explicitly.

`--download-inputs` explicitly downloads the13 exact approved wheels from the
official HTTPS index and the hash-verified Python base manifest/config/layers.
Nothing is installed or imported from those wheels on the host. The reviewed
Dockerfile installs offline with no index, dependencies, source builds or
network. The committed inputs retain the approved notices/distribution records.
The exact MySQL8.4.11 digest is a test-only tool for isolated local testing, never shipped.

`native-lock.json` retains the prior approved artifact identity and a canonical
fingerprint/count of its4659 added paths: bytes/hash, mode, uid/gid, entry type
and symlink target. The certifi security update (2026.10.18) moved the inputs and
this fingerprint; the approved artifact was built before it and still holds the
earlier certifi until a new archive is approved. Only mtimes and serialization order are omitted. Inherited
base blobs and the complete runtime config must match exactly. Staging applies
the explicit per-path COPY modes from that inventory; the verifier never relaxes
modes for Windows. A fresh content-equivalent build records and uses its own
actual immutable OCI manifest. A changed path/content/base/config/mode/owner/type
or link target refuses. adds only the project MIT licence and notice to the historical4657-path image; its exact two-entry/one-notice delta and new immutable identity are retained in the lock. Independent review of this code and lock authorizes this
test-only equivalence path; a new digest is never a silently substituted product
default. `--expected-sandbox-digest sha256:...` instead selects one exact reviewed
artifact; it is mutually exclusive with `--accept-locked-inventory`.

The release workflow does not rebuild: it downloads the locked archive from the
repository variable `SANDBOX_ARCHIVE_URL`, checks its sha256 against `native-lock.json`, runs
`--download-inputs --sandbox-archive <tar> --expected-sandbox-digest <approved manifest>` (the
inputs are still acquired and verified; the archive replaces the build), and retains the archive and
`sandbox-image.digest` as the `release-sandbox-image` artifact. The owner stores the archive once.

The recipe rebuild (content, not bytes) is no longer in the release gate. The non-release workflow
`.github/workflows/sandbox-recipe.yml` runs it (`--download-inputs --accept-locked-inventory`, no archive):
by hand, weekly, and on any pull request that touches `deploy/sandbox`.

For offline replay, supply `--sandbox-inputs <exact-context>` and
`--sandbox-base <exact-OCI-layout>`. Omit `--sandbox-archive` to build, or supply the
exact reviewed archive to reuse it. No developer Temp path is built into the
helper or the portable download command.

Each invocation exclusively creates a fresh output directory, UUID owner label,
internal network,1GiB/1CPU tmpfs MySQL server, private synthetic credentials and
certificates, and loopback relay carrying unchanged TLS bytes. Administration and
cleanup use inspected immutable IDs. No ambient listing, pattern cleanup, shared
database lifecycle or existing MySQL/relay/SSH resource is used.

The helper explicitly runs sandbox2, MySQL TLS16, then plaintext1. It observes
CLIENT.SSL true/false/true and restores the original certificate/TLS in `finally`.
JUnit reports must contain the exact case counts with no skips, errors, failures
or duplicate cases. Logs, report hashes, source identities, actual resource/image
identities, phase evidence and cleanup results are retained under the output
directory. Missing prerequisites, setup/test/cleanup failures or changed inputs
return nonzero. A passed receipt covers only these two prerequisite groups.

## Trusted SQL and SSH acceptance

The release workflow runs this phase after native prerequisites and renderer
acceptance, while its own inspected Postgres container is still available:

```text
<venv-python> -I scripts/trusted_sql_release_checks.py run --output-dir <fresh-absolute-directory> --postgres-cidfile <workflow-cidfile> --postgres-intent <workflow-intent.json> --ssh-client <absolute-inspected-client> --ssh-client-sha256 <exact-client-sha256> --download-inputs --builder <existing-builder>
```

Use the same explicit test Postgres environment as above, plus `GITHUB_RUN_ID`
and `GITHUB_RUN_ATTEMPT` matching the workflow resource intent. The helper checks
the exact Postgres ID, owner/invocation/name, pinned image, running state, bridge
network and loopback published port against that URL. It derives PostgreSQL5432
and MySQL3306 targets only from inspected backend IPs and network IDs. A supplied
manifest cannot redirect either target. The legacy Windows acceptance fixture
still uses its previously inspected client and manifest when explicit portable
configuration is absent. Test configuration adds no product SSH authority.

`deploy/sandbox/ssh-native/inputs.lock.json` records the24 exact Debian archives,
official HTTPS source URLs, versions, architectures, byte counts and SHA256s
from the reviewed OpenSSH fixture inventory. The pinned Python base and three
canonical recipe files are verified too. Acquisition happens before the image
build. Installation uses only those archives with the build network disabled;
`libsystemd-shared` is configured before its dependent packages, and
`policy-rc.d` prevents service startup. For a retry with already acquired inputs,
replace `--download-inputs` with `--inputs-dir <verified-archive-directory>`.
Every archive is verified again; an unavailable or changed input fails closed.

These are unmodified test OS utilities for isolated local testing. Package copyright
files, common licences and source metadata remain in the private test image;
the lock records the inventory and provenance. Nothing here clears product
distribution obligations. The runner's explicit SSH executable is hash-checked
before and after acceptance; Linux also records its installed OS package and
copyright hash. No client package is installed by this helper.

The phase creates one new owned MySQL instance using the existing bounded
fixture and one SSH server capped at128MiB,0.5CPU and48PIDs, with a read-only root
and private tmpfs. Only the new SSH container joins the two inspected backend
networks. Its active host/client keys are generated per invocation, and
`PermitOpen` contains exactly those two numeric backend targets. Existing
Postgres, MySQL, SSH and network resources are never stopped or reconfigured.
Creation intent, immutable-ID/configuration inspection before network effects,
lost-ack reconciliation and exact-ID teardown reuse the reviewed native helper.
Uncertain ownership retains private inputs and fails cleanup.

The exact command selects11 cases in `tests/adapters/ssh_server_acceptance.py`
and4 disjoint cases in `tests/kernel/runtime/sql_bridge_mysql_acceptance.py`.
The previously proved16-case MySQL driver matrix belongs to the prerequisite
phase and is not repeated here. Required cases cannot skip, xfail, fail, be
missing or duplicate another identity. Timeout, nonzero exit, changed source,
client/input bytes or incomplete resource/tag cleanup prevents success. Raw
logs, XML, credentials, manifests, image configuration and build inputs remain
local. The workflow removes its Postgres resource before validating receipts.

```text
<venv-python> -I scripts/trusted_sql_release_checks.py public --output-dir <same-absolute-directory>
```

This validates both exact successful commands, all15 identities, evidence
hashes, cleanup and the current source seal. It reconstructs only fixed approved
fields into `public-receipt.json` and `public-cases.json`; these two files alone
are allowlisted for successful public upload. A failed or unknown result cannot
produce a public success receipt. Local evidence does not claim a hosted
workflow run or completion of the remaining Studio gate.
