# Self-Hosting & Single-Container Agent Appliances

Agentogami supports two self-hosting topologies:

1. **Full Studio + Brain Stack ([`docker-compose.yml`](../docker-compose.yml)):** Runs PostgreSQL (`pgvector`), OCR, database migrations, Studio UI, and the resident Brain so your team can design, test, approve, and manage agents in the browser.
2. **Single-Container Agent Appliance ([`deploy/appliance/`](../deploy/appliance/README.md)):** Packages **one** built and approved agent (`agent.yaml` + custom tools + embedded knowledge index + web chat UI + `/v1` API + `/mcp` endpoint) into a single self-contained container for air-gapped or per-department deployment.

---

## 1. Running the Full Platform in Production

### Architecture

```text
Internet / Tailscale / Corporate VPN
          │
   Reverse Proxy (TLS: Caddy / Nginx / Cloudflare Tunnel)
          │  (forwards X-Forwarded-For when AGENTOGAMI_TRUST_PROXY=1)
          ▼
   ┌─────────────────────────────────────────────────────┐
   │  app (Agentogami Host + Studio UI, port 8000,       │
   │       non-root uid 10001)                           │
   └──────────┬──────────────────────────┬───────────────┘
              │                          │
              ▼                          ▼
   ┌──────────────────────┐   ┌──────────────────────────┐
   │ postgres             │   │ ocr                      │
   │ (pgvector:pg16)      │   │ (Tesseract + PDFium,     │
   │ forward-only schema  │   │  no outbound network)    │
   └──────────────────────┘   └──────────────────────────┘
```

### Production Hardening Checklist

| Setting | Recommended Value | Why |
|---|---|---|
| **Bind Address** | `STUDIO_BIND=127.0.0.1` behind TLS reverse proxy | Never expose plaintext HTTP directly on `0.0.0.0` over a public interface. |
| **Reverse Proxy Trust** | `AGENTOGAMI_TRUST_PROXY=1` (only behind a proxy that strips spoofed `X-Forwarded-For`) | Ensures per-IP rate limits on login and public chat read the real client IP rather than the proxy IP. |
| **Access Token** | `STUDIO_ACCESS_TOKEN` >= 32 random hex/base64 chars | Startup validation refuses short or placeholder tokens (`MIN_TOKEN_CHARS = 16`). |
| **Google OAuth (Optional)** | Configure `identity.google` in `deploy/prod.yaml` with `public_origin: https://...` | Uses `__Host-` single-use HMAC-signed OIDC flow cookies with strict `azp`, `iat`, and `nonce` checks. |
| **Database Backups & Upgrades** | `pg_dump -Fc` before `agentogami migrate` | Migrations are strictly **forward-only** (no `alembic downgrade`): old application containers remain compatible with additive schemas for safe rollbacks. |
| **Sandbox Socket Isolation** | Only enable [`docker-compose.sandbox.yml`](../docker-compose.sandbox.yml) on dedicated builder hosts | Keeps `/var/run/docker.sock` unmounted on hosts that only run read/API agents without code execution. |
| **Designed Agents' Day Limit** | `AGENTOGAMI_DESIGNED_AGENT_DAY_LIMIT` unset (5 a day in the deploy file's budget currency), or a positive amount such as `20.00` | The day spending limit an agent gets when its design names none. It is held to `budget.per_deployment_day` in the deploy file, which stays the most anyone may set; an unusable value refuses the start. Once a live agent has spent its limit in a day (UTC), it stops answering until the next day. |


### Team sign-in: builders and members

By default one shared access token signs in to Studio. To let colleagues sign in as themselves, turn on Google sign-in for the owner and let the owner invite people. Two roles can be invited:

- **Builder:** works on the account's agents as the owner does: designs, builds, tests, connects tools, manages webhooks, changes an agent's model, takes it live or stops it. A builder sees everything in the account's agents (their files, spec, knowledge and conversations), but cannot delete an agent, export or download its package to run elsewhere, make developer keys, change provider keys or provider defaults, invite or remove people, or use billing. Every other route answers a builder 403 `owner_only`, also routes added later and host-plugin routes that do not opt in.
- **Member:** talks to the account's live team agents and nothing else.

Steps:

1. Make a Google OAuth client (type "Web application") with the redirect address `https://<your address>/api/auth/google/callback`. Put its id and secret in `.env` as `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET`.
2. In your deploy file (`prod.yaml` in `AGENTOGAMI_DEPLOY_DIR`), set `identity.google.public_origin` to your address, exactly as the browser shows it (`https://studio.example.com`). Give `identity.google.allow` one entry, the owner, with **the same `account`, `user`, `scopes`, `roles` and `client_staff` as the token in `identity.tokens`**. The owner then signs in to the account the token built, and keeps every agent made with the token so far.
3. Remove `identity.google.invite_grant`, unless the admin panel should also invite people to separate accounts of their own.
4. Leave open sign-up off (`AGENTOGAMI_GOOGLE_OPEN_SIGNUP` unset).
5. In `.env`, set `AGENTOGAMI_TEAM_INVITES=1`. Behind nginx, Caddy or another proxy that overwrites `X-Forwarded-For`, also set `AGENTOGAMI_TRUST_PROXY=1`.
6. Restart (`docker compose up -d`), sign in with the owner's Google address, and invite people under **Settings → Team**, as builder or member.

The token keeps working and acts as the owner.

Limits of this version:

- **One Home conversation per account.** The owner and the builders share the Home conversation with the designer; separate conversations per person are not in this version.
- **Records name the account.** Agents, runs and changes are the account's. Which person made a change is in the host's log (`team: request account=... person=... role=... <METHOD> <route>`), not in the records.
- **When a builder is removed**, everything they made stays the account's, and their open Studio tabs stop within 15 seconds. They may still hold what they were shown or made outside Studio: a webhook signing secret (rotate it), a link inviting someone to enter a credential (it expires after 24 hours), and connections they signed in to with their own account (remove them under Connections).
- An account whose owner signs in as more than one principal cannot have builders.

### Go live: where a live agent's model calls go

When Go live serves agents on your server (the Go live deployer, `python -m agentogami.hosts.golive_deployer --config <golive.yaml>`),
every agent, internal or customer-facing, runs on **your server's own model services** by default: the gateway and the provider keys
the deployer is configured with. A person who built an agent can take it live without any step by you. Studio, the agent's route
record and its export say so plainly: "this server's managed model services", with no named region.

To require instead that each customer-facing agent runs on a provider account in a named region (for example when a contract promises
where a client's data is processed), write `golive.routes.yaml` in the same folder as the deployer's config:

```yaml
policy: client        # managed (the default when there is no file) | client | test
```

Under `policy: client` a customer agent goes live only when its workspace is assigned to a direct route in `golive.deployments.yaml`
(same folder), or is listed under `exceptions:`; otherwise Go live is refused with the sentence "This agent serves customers, so it
needs a model route in a named region…". Internal agents keep your server's model services. `policy: test` serves everything and is
refused with `env: prod`. The deployer re-reads both files every minute and at every serve: no restart is needed.

The deployer fails closed whenever a file you wrote cannot be followed: a `golive.routes.yaml` that cannot be read, has an unknown key
or policy word, or names no policy is read as `policy: client`; a `golive.deployments.yaml` that is present but unusable refuses every
customer agent; and a workspace assigned to a route that fails its checks is refused, never served on your own model services instead.
Nothing an agent, its export or Studio sends can change the policy: only these files on the server can.

### Go live: after the server restarts

A live agent comes back by itself when the server restarts. Its long-running containers (the app, its database, the chat page and,
for an internal agent, the code sandbox) carry Docker's `restart: unless-stopped`, so Docker starts them again when it starts; the
one-shot steps (the database migration and the knowledge load) never restart. An agent someone stopped stays stopped: Stop removes
its containers (its data is kept), so there is nothing for Docker to start. Two things are yours: Docker must start at boot
(`systemctl enable docker`), and the deployer itself must be kept running, for example as a Compose service with
`restart: unless-stopped` or a systemd unit with `Restart=always`. While the deployer is down, the agents already live keep serving;
a Go live or Stop that someone asks for meanwhile waits in the queue and runs when the deployer is back.

---

## 2. Packaging a Built Agent as a Single-Container Appliance

Once an agent passes its golden self-test in Studio, export its bundle from Studio (**Settings → Export / Download package**) or assemble an agent folder (`agent.yaml`, `tools/`, `knowledge/`) and build it with [`deploy/appliance/Dockerfile`](../deploy/appliance/Dockerfile).

See the complete appliance operator runbook in [`deploy/appliance/README.md`](../deploy/appliance/README.md) for:
- Embedded vs. external PostgreSQL modes
- Automatic knowledge vector loading on first boot
- Issuing and rotating `ak_` bearer keys for `/v1/chat/completions` and `/mcp`
- Built-in owner console (`/console`) for switching model providers or rotating API keys without rebuilding the image
