# Sandbox and trusted SQL helper delivery

Operator runbook for brain-growth04.57, and . This repository
does not identify a deployed helper or allocate a public IP. **The required fixed
public helper egress IP is deployment-specific and has not been supplied.** Until
the operator completes the record below with actual destination-side evidence,
the fixed-egress delivery requirement remains unverified. Local tests and CI
cannot supply that value or prove production routing.

Use the [portable source-materials handoff](MATERIALS.md) for the exact existing
packet, retained notices and bundle inventory; distribution readiness stays false.

## 1. Record the intended delivery

Keep this nonsecret record in the deployment's controlled operations record;
these labels are record fields, not new Agentogami configuration keys or CLI flags.
Do not put credentials, private keys, bearer tokens or raw connection strings in
the record, shell commands, environment variables or logs.

| Required field | Operator-supplied value/evidence |
| --- | --- |
| Deployment identity | Environment, owner, date, host/service identity and deployed Agentogami commit/artifact |
| Sandbox image | Actual immutable repository@sha256 manifest, approved scope image digest and native-check receipt |
| Trusted helper identity | Host/process or container identity, code revision, loaded driver versions and deployment configuration revision |
| **Fixed public helper egress IP** | **REQUIRED: actual stable public IP; not yet supplied.** Record the reserved address/NAT identity and destination-observed address, including IP family |
| Controlled verification destination | Operator-owned DB or public bastion host:port, time, connection correlation and sanitized source-address observation |
| Database destination | Exact host, port, database, schema, driver and certificate identity/trust source |
| SSH route, if used | Public bastion host:port, independently verified pinned ed25519 host key, numeric DB target IP:port, approved native client absolute path and SHA256 |
| Credential authority | Client/tenant/subject, opaque DB ref and revision; distinct SSH ref/revision if used; latest read-only verification metadata |
| Task authority | Internal audience, authenticated client-staff approver, task/approval identity, goal, expiry, image, exact endpoints, credential refs and optional exact package pins/index |
| Network policy | Helper egress and destination ingress rule identities; for a tunnel, the separate bastion-to-DB rule and observed source |
| Acceptance and distribution | Synthetic checks, sanitized evidence references, notices and matching source/build/distribution materials location, operator sign-off or explicit outstanding blockers |

If the deployment can use several addresses or IPv4/IPv6 paths, verify and record
every permitted source. Do not describe an uncontrolled or changing pool as one
fixed IP. Routing, NAT and failover are deployment responsibilities; this runbook
does not provision them.

## 2. Prepare the exact image and distribution materials

Use [NATIVE_CHECKS.md](NATIVE_CHECKS.md) for the existing offline build, explicit
native-check command, prerequisites and receipt format. Its
[native lock](native-lock.json) checks the complete inherited base/runtime config
and the canonical 4659-path added inventory, including bytes, modes, owners,
entry types and links. Reuse reviewed evidence only for compatible unchanged
inputs. Record the actual manifest produced; inventory equivalence is a test
path, not permission to substitute a product default or use a mutable tag.

Before distributing image binaries, retain the project licence and third-party
notices, component licences and all required matching source, build and
distribution materials for the exact shipped components. The current
[payload notices](native-inputs/THIRD_PARTY_NOTICES.md) explicitly say matching
source/distribution materials remain pending. A passing inventory test does not
clear that distribution blocker. Record where the complete materials are
available before delivery. 's exact unmodified OS and named NumPy GCC runtime
exceptions do not allow other GPL/AGPL application packages or copied code.
The native MySQL test server is test-only under and is not a shipped image
component. Retain applicable LGPL and other component obligations as well.

## 3. Assemble the trusted services

Deployment code must explicitly assemble existing interfaces; there is no
fixed-egress-IP switch or turnkey helper deployment command:

- [TaskSandboxHost](../../agentogami/hosts/task_sandbox.py) takes the pinned image,
  limits, staging/scratch bounds, Python path and optional governed egress and
  installer, and the admission caps on live executions (`max_active_runs`,
  `max_tenant_active_runs`, `max_queued_runs`; defaults 8, 2 and 16; a tenant may
  also queue at most twice its own active cap; held in memory per process, so
  each server process has its own caps; a refused or timed-out wait reaches the
  model as a failure with no effect). Keep its
  isolated backend and existing hardening; never replace it with host execution
  or give it database/SSH connectivity.
- [CredentialService](../../agentogami/hosts/credentials.py) owns sealed credential
  custody. Its authenticated [credential routes](../../agentogami/hosts/credential_routes.py)
  expose `PUT /api/credentials/{ref}`, `GET /api/credentials`, and bodyless
  `POST /api/credentials/{ref}/test?expected_revision=<revision>`.
  Provision through the protected credential interface as a person with current
  `credentials.write` authority over the correct client/tenant/subject. PUT uses
  `value`, `kind`, `expected_revision` and typed `destination`; never enter values
  in chat or model-written code. GET returns metadata, not values.
- [SqlDestination, SqlBinding and SqlSshRoute](../../agentogami/adapters/sql/__init__.py)
  fix the destination and credential revisions. DB metadata has `host`, `port`,
  `database`, `schema`, `driver` and optional `ssh`. SSH metadata has
  `credential`, `credential_version`, `bastion_host`, `bastion_port`, `host_key`
  and `target_ip`. Store SSH credentials under a distinct owned ref. Raw DB
  secrets have the trusted driver's `user`/`password` JSON shape; SSH secrets
  have `user`/`private_key`. Only credential custody and the trusted adapters
  handle those values, including private SSH files with owned cleanup.
- [SqlTools](../../agentogami/hosts/sql_tools.py) supplies reviewed named queries
  or explicitly enabled task exploration through existing dispatch/CodeSession
  authority; [SqlHelper](../../agentogami/adapters/sql/__init__.py) does not grant
  approvals itself. Database and SSH secrets, connections and tunnels stay on
  this trusted side, never sandbox env/argv/files, RPC payloads, model context,
  journal, events or logs. Redaction is only additional protection.
- For SSH, explicitly wire
  [TrustedSshTunnel](../../agentogami/adapters/sql/ssh.py) with the approved absolute
  `executable` and `sha256`, and inject it through the selected driver's
  `ssh_tunnel` argument. Keep `dev=False`; pin the host key from an independent
  trusted source, never first-use trust. The stock API's CredentialService
  assembly does not inject an SSH driver/tunnel. Confirm both credential probing
  and actual SQL tool calls use the intended trusted driver assembly; metadata
  alone does not activate it. Missing wiring must refuse, not fall back.

Provision a dedicated least-privilege read-only DB account limited to the intended
data. PostgreSQL verification checks actual/reachable roles and privileges,
ownership and definer routines; MySQL 8 verification requires supported direct
SELECT grants without active/default/mandatory roles or ambiguous routine/view
authority. Inspect [PostgresDriver](../../agentogami/adapters/sql/postgres.py) and
[MySQLDriver](../../agentogami/adapters/sql/mysql.py) for the exact supported checks.
Do not weaken these checks to admit an existing broad account.

Production PostgreSQL uses `verify-full` against the original DB hostname;
configure its trusted host certificate store appropriately. MySQL verifies TLS
and hostname with the trusted store or operator-fixed `ca_file`. Provide a valid
certificate for the DB identity even over SSH; tunnel encryption does not replace
database TLS. A successful `/test` records verification metadata, not enduring
query permission: each fresh connection rechecks identity/read-only authority,
uses a read-only transaction, timeout and bounded results.

## 4. Establish and verify the fixed egress path

1. Identify the already provisioned helper service and stable public outbound
   address in deployment configuration. Confirm the route used by its actual SQL
   or SSH sockets; an operator laptop, sandbox container or arbitrary external
   IP-echo request is not evidence of that route.
2. Use an operator-controlled destination with synthetic data and approved
   credentials. Coordinate a narrowly scoped verification connection from that
   helper through its real driver/tunnel. Correlate destination connection/audit
   metadata with helper identity and time; collect source IP/port and success or
   refusal only, without credential, query-body or customer-row logging.
3. Compare the destination-observed source with the reserved/NAT address. Check
   every replica and the deployment's restart/failover paths before calling it
   stable. Record both configuration and observations. Stop delivery if they
   disagree or the route is unknown; do not widen the allowlist to compensate.
4. For a direct public DB, allow only that verified helper source on the exact
   DB port at the destination, and only the approved destination from the helper.
   Require the DB's authenticated TLS and read-only account in addition to the
   network rule. Check all DNS answers and retain checked numeric dialing; mixed
   private/public or changed unsafe resolution must refuse.
5. For a private DB, preserve the sole governed exception: the helper connects to
   an explicitly approved **public bastion**, with exact host:port and pinned
   host key, and forwards only to the approved numeric DB target:port. The
   bastion ingress allowlist uses the helper's verified public source. The DB
   ingress allowlist uses the bastion's actual DB-side source, which may differ;
   record it separately. Restrict the bastion account's forwarding to that target
   and permit no remote shell or agent forwarding. Do not make private bastions,
   arbitrary private destinations or sandbox tunnels generally reachable.
6. Bind both DB and optional bastion endpoints and both credential refs to the
   current staff-approved task scope. Exact lowercase `host:port` entries (with
   bracketed IPv6 where applicable) are required by
   [TaskExecutionScope](../../agentogami/capabilities/tasks/execution_scope.py).
   SqlTools excludes these trusted endpoints from sandbox network authority.
   Default-denied sandbox egress and its separately approved web/package
   destinations remain separate from helper egress and destination ingress.

## 5. Accept with synthetic data, then retain the evidence

Use the authenticated credential test for the exact current revision; require
`ok` and current read-only verification metadata. Then exercise one approved
named query or explicitly approved task exploration through the real governed
bridge, with a small synthetic table and declared row/time bounds. A credential
probe alone does not prove the task/bridge path. Confirm destination TLS, DB
identity, observed helper/bastion source and bounded untrusted results.

Retain controlled refusal evidence for a wrong credential revision, an
unapproved host/port, an expired/revoked task approval, a write-capable account,
an invalid TLS identity, a changed SSH host key when applicable, and sandbox
direct DB/SSH access. Use approved synthetic endpoints and scoped test identities;
never alter production privileges or widen routing to stage a refusal. Reuse
existing reviewed native evidence for unchanged software controls, while keeping
deployment-specific routing and identity observations separate.

Optional installation uses the existing governed installer with separately
reviewed dispatch authority: current approved exact package/version pairs,
reviewed wheel hashes/licence decisions and approved HTTPS index destinations;
offline installation occurs only inside the sandbox. No arbitrary URL/VCS,
source build, extra index or package-code execution on the host is authorized.
Do not claim general Python acquisition/import is exhaustively journaled.

Record acceptance time, artifact/config identities, approval/ref revisions,
sanitized outcomes and remaining blockers. Reverify the affected path after a
change to helper routing/replicas, image/code/drivers, credentials, TLS/SSH trust,
destination/DNS or network policy. On mismatch or revocation, suspend the
affected delivery and correct its approved configuration; never bypass the
helper, retry on the host or expose secrets to repair connectivity.
