# Changelog

## [0.1.0] - 2026-10-15

Unreleased local development snapshot; this is not a published release.
The date records this development entry, not a publication date.

- Initial open-source snapshot of **Agentogami** (`agentogami`), including the governed agent runtime (`agentogami.kernel`), HTTP host and CLI (`agentogami.hosts`), resident AI engineer (`clients/brain`), Studio (`ui/`), and Python / TypeScript SDKs (`sdk/`).
- Fix: a model on a local Ollama server was sent `options.num_ctx` (the deploy file's `window`) on every request, but Ollama's OpenAI-compatible endpoint ignores it, so Ollama ran the model with its own context (4,096 tokens under 24 GiB of VRAM) and shortened long prompts without an error. The gateway no longer sends it. The connection test gains a `context` step that reads what Ollama gives the model (`/api/ps`, `/api/show`) and fails when it is below the declared window; `agentogami check` warns (`ollama-window`) for each model on an Ollama server; `docs/PROVIDERS.md` says how to set the context (`OLLAMA_CONTEXT_LENGTH` or a Modelfile `PARAMETER num_ctx`). Additive: the probe step gains `context_tokens` and `required_tokens`.
- Fix: Studio's Account menu announced a person signed in with an access token as "Signed in with Google" (the menu head's accessible name); it now says "Signed in with workspace token" for a token and names Google only for a Google session.
- Go live of a customer agent also turns its public link on. Studio's Go live card says, before the click, that anyone who has the link can use the agent without signing in; the click sends that notice's digest (`DeliverBody.public_link_notice`, offered as `LiveView.public_link_notice`), and the host records the consent on the workspace ledger (subject `public-link`, bound to the build and the notice) and switches the link on. No consent (an older Studio), another notice, a team agent or a link the person already switched themselves: the link is left as it was. After Go live the card shows the link with Copy and Turn off. Additive wire fields.
- Fix: Google sign-in sessions were capped at 20 for the whole host (the appliance owner's figure), the oldest dropped first, so on a service the 21st person to sign in signed the first one out. A person now holds at most 10 sessions, their own oldest ending first, and the store holds at most 10,000, with expired sessions pruned at every sign-in; only at that ceiling does the oldest session of all end, with one warning.
- The owner is also emailed once a UTC day when a live agent stops at its day spending limit, through the existing staff notices (the owner's own mail account card; nothing is sent when notices are off or no card is connected), with the Studio notice's words and a link to the agent's page; no customer data.
- A new day spending limit applies as soon as the version that carries it is live, not from the next UTC day: when a host starts, today's deployment row takes the day limit of the build it serves (`kernel/budget/caps.py:follow_files_today`, the budget's own writer, as a save of the caps does). Higher, an agent stopped at its limit answers again the same day and the owner's notice clears; lower, new work is refused at once. Spent and held are never changed, a start on the same build changes nothing, and an operator's saved cap still wins.
- A live agent that stops at its day spending limit now says so. A visitor whose message the limit stopped reads that the assistant has reached its limit for today and should come back tomorrow or contact the business (no amount; the public chat page, the widget and the team chat, in English and Persian) instead of "That did not work"; the OpenAI-compatible endpoint is unchanged. The owner sees one notice for the day on the agent's page and in the Inbox: the limit, when the agent stopped, that it answers again at 00:00 UTC, and how to raise it. Both come from the engine's own records only (a run ended `limit_reached(budget)` while the deployment's day row was spent and the run's own row was not); a per-run stop or a model's words raise neither. Additive: the widget's run `failure` gains `day_limit`, the staff desk and the live Inbox gain `day_limit`. A served agent shows it after its next Go live.
- Docs: a live agent comes back by itself after the server restarts (its long-running containers carry `restart: unless-stopped`; a stopped agent has no containers to start). `docs/SELF-HOSTING.md` says what the operator keeps running (Docker at boot, the deployer), and a test pins the restart policies and that Stop removes the containers.
- Fix: the self-test judge now sees what the client typed to the designer before the test started (the newest whole messages up to 16,384 characters, only messages a person sent, inside the same untrusted block as the passages), so a fact or rule the client gave only in chat counts as given. Before, an agent built from one message failed cases for rules the client had stated (a cancellation fee, a same-day emergency cutoff), because the judge saw them only in the agent's instructions, which are not evidence that a rule holds. A rule only the instructions hold is still not given. The grounding criteria name the client's messages as a source of rules.
- Fix: a Stop pressed in Studio now runs the host's before-stop step (a host plugin's last usage read of the agent), so a live turn just before Stop is accounted for at once. The plugin set the step on `app.state.golive`, but the Stop route Studio calls was mounted with a Go live entry of its own that never had it. The hook now lives on the kernel, so every Go live entry of the app reads the one hook; a plugin registers it as before.
- Centralize the core version in `agentogami._version` while preserving `agentogami.__version__`.
- Add offline release metadata validation (`scripts/check_release.py` and `scripts/release_dry_run.py`) using supplied publication evidence.

### Changed

- Fixing by itself is offered, not automatic. A workspace whose owner never chose reads the autopilot window as off, so a build stops at its test report: no repair round, no platform turn after the build and none on new raised answers start by themselves. The report says the person can go live as it is or ask the designer to fix what failed ("Ask designer to fix" drafts that message; the person sends it, and any change goes through the normal approval). The build card's Turn on keeps today's automatic rounds, with the same window, cap and limits. A build card prepared under the earlier default is refused with "prepare again".
- The default day spending limit of a designed agent is now its own setting, **5 a day** in the deployment budget's currency (operator setting: `AGENTOGAMI_DESIGNED_AGENT_DAY_LIMIT`), instead of the deployment's own day cap, which every client shares. The deployment's own `budget.per_deployment_day` stays the most a person or the designer may set. A design saved earlier with the deployment's cap filled in keeps that figure until it is changed.
- A designed agent's day spending limit is now a setting with a default instead of a refusal: a design saved without `budget.per_deployment_day` takes the deployment's own day limit (and a build of an older draft without one compiles it), the build card shows it as "Daily spending limit" with how to change it, a figure the person or the designer set is kept, and a figure above the deployment's own is refused naming that maximum (the build never compiles one above it). Additive: the build card gains `per_day_budget`.
- Go live: with no `golive.routes.yaml`, customer-facing agents are now served on the server's own managed model services (the route internal agents use), with no named region, and Studio, the route record and the export say so; previously a missing file refused them. The named-region rule is now opt-in: **an operator who relied on the missing file meaning the strict rule must now write `policy: client` in `golive.routes.yaml`**. A present but unusable routes or deployments file, and an assignment to a refused route, still refuse the serve. Additive on the wire: the Go live view's `route` gains `managed` (default `false`); the deployer's heartbeat gains `deployments_usable` and `assigned_refused`.

### Fixed

- Studio's Operator area on a window that is wide but not wide enough for two columns (a folded phone, a small tablet, a laptop with Studio's sidebar open): the table text no longer breaks letter by letter. The section links become one scrolling row above the content when the area is under 61rem wide, and the People, Models, Brain skills, Copies and Billing tables become cards when the content column is under 44rem, by the width the area really has and not the window's. Pills, buttons, hashes and model names stay in one piece.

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
