# The agent appliance: one container, one port

One image holds one agent, PostgreSQL 16 with pgvector and the agentogami host. The supervisor,
`python -m agentogami.hosts.appliance` ([hosts/appliance.py](../../agentogami/hosts/appliance.py)), runs the database on a Unix
socket only and serves everything on port 8080: the owner's console (`/console`, where `/` leads), the chat page (`/chat`), the widget
script (`/widget.js`), the agent's API (`/api/`, `/v1/`) and the chat channel (`/widget/`). The host serves the files
itself with the security headers the Compose package's nginx sets ([hosts/ui_files.py](../../agentogami/hosts/ui_files.py)). Design: the doc "agentogami: module review and the downloadable agent container",
section "Design: one container, one port, one UI".

## Build

```sh
npm --prefix ui ci && npm --prefix ui run build                                         # the UI files, once per release
docker build -f deploy/appliance/Dockerfile --build-context ui=ui/dist --target runtime -t <runtime tag> .
docker build -f deploy/appliance/Dockerfile --build-context ui=ui/dist --build-context agent=<agent project dir> -t <tag> .
```

The agent project is a 05.44 export (`agent.yaml`, `deploy/<env>.yaml`, optional `knowledge/`). The build stages it with the
filter `agentogami package` applies (`python -m agentogami.hosts.appliance stage`): regular files only, and never an env file, key,
certificate, token, credentials file, VCS or cache folder, so a folder you ran the agent from cannot put its keys into the
image. Keys are given at run time instead. The product's display name is the `PRODUCT_NAME` build argument (default
`agentogami`).

## Run

```sh
docker run -d --name bakery -p 127.0.0.1:8080:8080 -v bakery-data:/data -e APPLIANCE_DAY_BUDGET=20.00 \
  -e APPLIANCE_PUBLIC_URL=http://localhost:8080 -e AGENTOGAMI_SECRET_<NAME>=... \
  --read-only --tmpfs /run/agentogami:uid=10001,gid=10001,mode=0700 --tmpfs /tmp \
  --stop-timeout 70 --restart unless-stopped <tag>
```

| Setting | Meaning |
|---|---|
| `APPLIANCE_DAY_BUDGET` | the most the agent may spend in a day, in its budget's currency; needed in `prod` when the agent has none of its own, and never replaces one it has |
| `AGENTOGAMI_SECRET_<NAME>` | the provider keys the deploy file names (`api_key: {secret: <name>}`); a connection key (a shop, a connector, a database, a mail account) is entered on the agent instead ("Connection keys" below) |
| `APPLIANCE_PUBLIC_URL` | the address people open the container at (default `http://localhost:8080`); the chat page works only from it |
| `APPLIANCE_WIDGET_ORIGINS` | the owner's websites that may embed the widget, comma-separated, such as `https://bakery.example` |
| `AGENTOGAMI_ENV` | the deploy file to serve (default `prod`) |
| `APPLIANCE_SMOKE=1` | offline smoke mode: a stand-in model on 127.0.0.1 answers, and `AGENTOGAMI_SECRET_SMOKE_TOKEN` is an API token |

`--stop-timeout 70` gives the host its 60 s drain and PostgreSQL its shutdown. `--restart unless-stopped` starts the container
again if PostgreSQL stops under the agent (the supervisor then exits 1).

## The owner

At the first start the container log shows a one-time setup code (`docker logs <name> | grep "owner setup code"`). The owner
enters it on the console's first page (`http://<address>/console`) with a passphrase of at least 12 characters and is
signed in. Without a browser:

```sh
curl -c owner.cookies -H 'Origin: http://localhost:8080' -H 'Content-Type: application/json' \
  -d '{"code": "ABCD-EFGH-JKMN", "passphrase": "a long owner passphrase"}' http://localhost:8080/api/owner/setup
```

Every request that changes something needs an `Origin` header naming the address it is sent to (a browser sends it;
curl needs `-H`): a cross-site request is refused. The code works once; until a passphrase is set, each restart makes a new
one. The owner then signs in with the passphrase (`POST /api/owner/login`) and makes and revokes API keys for their own
systems (`/api/owner/keys`); a key is shown once, works with `Authorization: Bearer ak_...` on the run API and on a
customer agent's `/v1/` (an internal agent's `/v1/` answers only staff, and a key is never staff), and a revoked key
fails at once. A key can never decide an approval. Ten wrong tries a minute from one address are answered 429. The record lives in
`/data/secrets/owner-access.json` (readable by the container user only), holding hashes, never a passphrase or key. If the
record is damaged the container refuses to start and says so; to reset the owner, delete that file and restart: a new setup
code appears, and the old API keys stop working.

## The model and its key

The signed-in owner manages the agent's model on the console's Models screen, or on `/api/owner/models`:

- `PUT /api/owner/models/keys/<provider>` with `{"key": "...", "base_url"?}` sets a provider's key; it is sealed in
  `/data/secrets/provider-keys.json` (the sealing key beside it, both readable by the container user only) and never
  shown again, only its last four characters. Each key is bound to one address: the provider's own for `anthropic`,
  `openai`, `gemini` and `openrouter` (it cannot be changed), or the `base_url` you give for `compatible` and `local`. A
  stored key is sent nowhere else. A key the agent uses cannot be removed until its roles move to another provider. A
  new key for a provider the screen serves works at once; the agent's own providers keep the keys its deploy file names.
  A key is plain text (letters, digits and punctuation); one pasted with an invisible or look-alike character is refused.
- `POST /api/owner/models/test` with `{"provider", "base_url"?, "key"?, "model"?, "live"?}` checks it in up to three
  steps: the address answers, the key lists models, and, with `"live": true`, one request for one token (the provider
  may charge a fraction of a cent). Without a `key`, the stored one is used, at its own address only.
- `PUT /api/owner/models/roles/<role>` with `{"provider", "model", "base_url"?, "window"?, "max_output"?, "prices"?}`
  moves a role to another provider and model, served under its own name (`owner-anthropic`, ...), so the agent's own
  providers stay as shipped. Prices and the context window come from the pinned price data for a model it names
  exactly (`claude-haiku-4-5`, not a dated or misspelt name); give `window` when the data has none, and both `window`
  (at least 64,000) and `prices` (USD per million tokens) for `compatible`, `local` (Ollama; a model is named without
  its tag) or a model the data does not name. The output limit is `max_output`, else the role's own. The change is
  checked as the agent would start with it, then the agent restarts on it (a few seconds); another change waits for
  that restart. If the agent refuses to start with its model settings at any start, they are set aside (the screen
  shows them) and the ones before them, or the agent's own models, are served. A model the agent was not tested
  with is allowed and marked as such. The embedding role (the knowledge search) moves only to the model it uses
  now, by the same name, on the service its own route is when that is OpenRouter or OpenAI, or on your own
  OpenAI-compatible server (not counted as tested): the knowledge index records the model by its name, so nothing
  needs embedding again, and its window and prices are the ones the agent already has for that model. A knowledge
  load that failed for want of a key is tried again at that restart; it holds the restart until it ends, and it is
  paid on your key outside the day budget (to ).
- A provider the agent was shipped with that has no key on this server (no `AGENTOGAMI_SECRET_<NAME>`, and no key sealed
  under that name for its own address) is closed at each start: its address in that start's copy
  is `http://127.0.0.1:9`, where nothing listens, and `127.0.0.1` is in `NO_PROXY`, so a proxy setting cannot
  carry the call out. The agent starts, the console opens, a call on that provider stops inside the container and
  costs nothing, the log names the variable that would open it, and the Models screen names the roles that wait
  for a key. Under `--network host`, `127.0.0.1` is the server's own loopback, so such a call stays on that machine.

## Connection keys

An export names every key that reaches the client's own systems by reference only: a shop's REST key pair, a connector's
key, a custom tool's or a connected MCP server's key, a kept query's database login, and the mail account of an agent that
emails. The owner enters each one on the agent itself, with the owner's session: `PUT /api/credentials/<ref>` with
`{"kind", "value", "expected_revision": null, "destination"?}`, the route Studio's credential cards use. Each start gives the
host a credential store sealed by a key made once per volume (`/data/secrets/credential-key`, given to the host as a
variable), so the values are in the database only in sealed form and open again after a restart, an upgrade or a restore
on that volume. The runbook (`RUNBOOK.md`, "Connection keys") lists the keys an agent needs with the calls, and the
console's Tools screen lists them with whether each is entered (`hosts/connection_keys.py` reads them from the bundle).

- **Who owns them.** The owner, as Go live's staff identity owns them on a served agent: a shop file without its owner
  names the owner (account and user), and an agent that emails sends from the owner's `smtp` card (the start's copy of
  `deploy/<env>.email.yaml` names the owner; an export made for Go live says `relay: platform`, which no platform answers
  from a container). Until the card is entered, a send says the mail account is not entered yet, and sends nothing.
- **A connected agent's owner is the person who approved its connections.** A connector, a kept query, a custom tool that
  writes and a connected MCP server read the keys of the one identity that approved them (it is in their own source), so a
  fresh volume takes that identity from the export report (`credential_owner`): the host serves as that client, the owner
  signs in as that account and user (`AGENTOGAMI_OWNER_IDENTITY`), and the visitors, the knowledge and the shop are that
  account's. A volume keeps the identity it was made with. When two people approved the connections, the appliance keeps
  its own owner and logs that only the tools that owner approved would read keys entered there.

## The console's data

The console's screens read their data under `/api/owner/console/`, with the owner's session only; an owner API key or a
widget token gets 404:

- `overview?hours=24&tz=Asia/Tehran`: runs, conversations, model calls, tokens and cost of the last hours, by hour or day;
  today's budget; what needs you (approvals waiting, writes with an unknown outcome, failed runs); ratings; the newest
  events.
- `usage?days=30&tz=...` and `usage.csv`: per day, by model (with each model's time per call), role, purpose and channel;
  cache savings; this month's forecast against the budget; the costliest conversations.
- `tools`, `runs/<run_id>` (one run's timeline), `knowledge`, `quality`, `channels` and `system` (versions, the database
  and the volume, the backups).
- `events`: a live stream of the agent's events (server-sent events), from the cursor the overview gives.

Every number comes from the records the agent already writes; amounts are integer micro-units of the deployment's
currency. An event shows what happened (a model call's model, tokens and cost; a tool's name and outcome), never a
message or a tool's data: the conversations themselves are at `/api/conversations`.

## Building the file a client gets

One agent export becomes one image and one folder to send:

```sh
agentogami appliance build <agent project or export.zip> --source <agentogami tree> --ui-dist ui/dist --out <folder>
```

It builds the runtime image and the agent image on it, starts the image here in smoke mode (a stand-in model answers, so
no provider is called and nothing is paid), reads the health and one chat back, and only then writes the folder: the
gzipped `docker save` archive, `SHA256SUMS`, a `compose.yaml`, a `RUNBOOK.md` for the owner and `receipt.json`. An image
that fails its smoke is never saved. `--no-smoke` skips the proof and writes no receipt.

An agent that runs code (an internal agent with the `code_sandbox` capability) ships as a pair. The agent's own
container never runs the code it writes: a companion container, its private code sandbox, does, with no internet, no keys
and nothing of the client's systems, and the two share one private volume for a socket. The build then needs the sandbox
image (`--sandbox-image NAME@sha256:...`, or `sandbox_image` in the builder's config below; built from
`deploy/code-sandbox/`), refuses an agent with `exec` or `tasks`, a customer agent with the sandbox and the `operator`
profile without it (the rules Go live applies, B1-07), and writes:

- one `docker save` archive holding both images (the companion is the sandbox image with this agent's skills baked in,
  read-only at `/skills`), so the client still loads one file;
- a `compose.yaml` that runs both (`docker compose up -d`; a lone `docker run` of the agent image would have no sandbox);
- a runbook that says so, and how files go in and out (`POST` and `GET /api/sessions/<id>/sandbox/files`).

The smoke runs that compose file here, both containers healthy, one chat, and removes the project afterwards. An agent
without code is unchanged: one container, `docker run` or Compose.

In Studio the same build is a click: "Run it yourself" on the agent page asks the server, and the server's download
builder does the work:

```sh
python -m agentogami.hosts.appliance_builder --config builder.yaml
```

```yaml
spool: /srv/golive/spool        # the Go live spool: the app writes its request here
home: /srv/golive/builder       # the builder's own folder (its lock)
source: /srv/agentogami           # the agentogami tree this release builds from
ui_dist: /srv/agentogami/ui/dist  # the built UI the image serves
downloads: /srv/golive/downloads  # the folders a client gets; the app reads this one
product: agentogami               # the name in the image and the runbook
keep: 2                         # how many builds of each agent to keep
sandbox_image: agentogami-code-sandbox@sha256:...  # only for agents that run code: the sidecar image, pinned by digest
```

It runs beside the Go live deployer as the operator's user, in the Docker group, outside the platform app, which never
gets the Docker socket. The app needs `AGENTOGAMI_DOWNLOADS_DIR` pointing at the same `downloads` folder,
read-only, and the builder's primary group in its `group_add`, as it has the deployer's for conversation reads.

## The console

`/console` is the owner's console, one page of the same UI build (`ui/console.html`, `ui/src/console/`), in English or
Persian, light or dark. First run asks for the setup code; then the owner signs in with the passphrase (an HttpOnly
cookie for this browser). Its screens: the overview (the last 24 hours, 7 or 30 days in one sentence, activity, spend
against the day budget, call times, ratings, where the turns went, what needs the owner, the live events); the
conversations with each turn's steps; usage and cost with a CSV; models and provider keys with the key test; tools and
the approvals waiting (approve or deny the exact change); quality; flags (below); knowledge; channels (the chat link, the website code,
the API with the owner's API keys, the limits); system (health, storage, versions, backups); and settings (passphrase,
theme, language, sign out). It reads only this appliance's own API. The product name beside the logo is
`APPLIANCE_PRODUCT_NAME` (the image's `PRODUCT_NAME` build argument).

**Flags and the file for Agentogami.** On any finished answer of a conversation the owner can choose "Flag this
answer" and write the right answer. The Flags screen lists what the owner flagged and what visitors rated not helpful, with
names, emails and phone numbers removed, and "Export for Agentogami" downloads it as `raised-answers-<day>.jsonl` (one JSON
object per line, the shape in `agentogami/capabilities/quality/raised_file.py`). Nothing is sent from the container: the owner
uploads the file on the agent's Conversations tab in Studio, where each answer with a right answer becomes a test case for the
next version. The new version comes back as a new image, which upgrades the same volume.

## The chat channel

When the agent's deploy file declares `public_widget` and the bundle has no delivery file for the served environment, the
supervisor writes one: the chat page and the widget for `APPLIANCE_PUBLIC_URL` and `APPLIANCE_WIDGET_ORIGINS`, visitors in
the client's own account (the one its knowledge is loaded for), and the scopes, title and language of the bundle's other
delivery file. The widget's key and its two secrets are made once and kept in `/data/secrets/` (readable by the container
user only), so a restart keeps visitors' sessions. `authenticated_api` switches on the OpenAI-compatible `/v1/`. The
container trusts no `X-Forwarded-For`: the per-address limits count the real connection. Behind your own reverse proxy that
overwrites that header, set `AGENTOGAMI_TRUST_PROXY=1` (with the compose file `agentogami appliance build` writes, set
`AGENT_DOMAIN` in its `.env` instead: it sets this and the public address, "On the internet" below).

## The data volume

`/data` holds everything that lasts: `pg/` (the database), `artifacts/`, `backups/` (a `pg_dump` before each upgrade, the
newest 3 kept), `config/`, `secrets/` (the owner's access record, the chat channel's key and secrets), `logs/` and
`appliance.json` (which agent owns the volume). One volume serves one agent and one
container at a time: a second container, or another agent, is refused with exit 2.

One container user runs PostgreSQL and the host. The host connects as the database's owner role, as in every deployment,
but because it runs as the user that owns the database files, the database roles are not a security boundary inside the
appliance.

## On the internet

The container speaks plain HTTP and has no proxy in front of it: it sets no read timeouts and buffers no request, so a
client that sends its headers slowly holds a connection open. On localhost or a trusted network that is fine. Before
customers reach it over the internet, put a TLS reverse proxy in front (Caddy, nginx, a cloud load balancer): it gives
HTTPS, which browsers need anyway, and the timeouts; then set `APPLIANCE_PUBLIC_URL` to the HTTPS address and
`AGENTOGAMI_TRUST_PROXY=1` if that proxy overwrites `X-Forwarded-For` and sets `X-Forwarded-Proto` (the owner's cookie is
then `Secure`). The proxy must pass the browser's `Host` on (nginx: `proxy_set_header Host $host;`): owner sign-in compares
the browser's `Origin` with it and refuses a request whose `Host` names the proxy's upstream instead.

That is the design, not a gap: HTTPS inside every client's container would need a public name, ports 80
and 443 and certificate renewal there, and a proxy does all of it and absorbs slow clients too. In the `compose.yaml`
that `agentogami appliance build` writes, the agent's public name is one setting, `AGENT_DOMAIN` in a `.env` beside it:
the agent's address becomes `https://<name>` and it trusts the forwarded address, whether the proxy is the owner's own
or the Caddy the file carries under the `https` profile (pinned by digest, read-only, HSTS at the one place TLS ends, on
only with `COMPOSE_PROFILES=https` too). `check.sh`'s `https` case runs exactly that file in front of the real image,
through Caddy's own certificate: two visitors on the compose network are counted apart, and fourteen sessions with
fourteen made-up `X-Forwarded-For` addresses are still one visitor to the agent. What it cannot show from one machine: a
visitor over IPv6 when Docker's network has none, and a CDN in front of Caddy, whose edge addresses are what the agent
would then count (the runbook says to point the name straight at the server).

## When it will not serve

A problem the owner must fix puts the appliance in **safe mode**: the agent stays stopped, the port shows one page that says
why, and `/api/healthz` answers 503 `safe_mode`. Examples: no day budget in `prod`, a refused or failed database upgrade, a
volume from a newer image, the host refusing its settings, the host stopping 4 times in 5 minutes, an unexpected error. A
refused upgrade leaves the database as it was, so the previous image can start on the volume again. Fix the cause and start
the container again. Until owner login exists, the page is public on the agent's port: it shows only fixed sentences and the
one-line refusals agentogami's commands print, which never hold a value.

## Check an image

`sg docker -c 'bash deploy/appliance/check.sh <agent project dir> <evidence dir> [case ...]'` builds the images and runs the
measurements and fault cases offline (the cases are listed at the top of the script).
