# tests/realsys: the real client systems, offline (W5)

Every first contact of the golden runs with a real client system found a bug that only that system's shape showed, and each
cost USD 3-5 and 30-50 minutes of a live run, with no model needed to find it. This folder reproduces each system's integration
shape offline, so the next one is found in two minutes. Nothing here calls a model or the network (the guard in
`tests/conftest.py` stands); databases are the throwaway Postgres schemas of the suite (`AGENTOGAMI_TEST_DATABASE_URL`).

Run it as one step (every test is marked `realsys`):

```
source /home/claude/ak/env.sh        # the test Postgres (pgvector) and AGENTOGAMI_REQUIRE_POSTGRES=1
python -m pytest tests/realsys -q    # or: python -m pytest tests -q -m realsys
```

Measured on the 2-core builder sandbox as root (shared with other builders), Postgres 16.15 + pgvector 0.8.0 on port 55433:
**50 passed, 3 xfailed, exit 0, 126 s and 196 s** in two full runs of the folder before the F2 and F3 fixes (after them, as a user other than root: 49 passed, 3 skipped by name, 1 xfailed, exit 0, 57 s) (the Go live file is 66-90 s of it, because each
user's process imports the product cold). As a user other than root the three real-user Go live tests skip by name (see "What needs
more than this"), and the rest runs.

Each file's docstring has the same table as below, and each test's docstring says what it pins. Several tests carry a "plant"
assertion that the data really has the bug's shape (the plain window cuts the row; the 0600 file is unreadable by the deployer).
The Go live and file-writer tests were also mutation-checked against the product code (restored, not kept): the real-user Go live
tests fail when the app writes the sealed file 0600 again; the file-writer tests fail when a cut tool call runs, when the seam is not
trimmed, or when the part limit grows.

## The tests, the live bug class each pins, the golden case

### `test_rs_acme_visitor_reads.py`: reference, golden G2 (6 tests, real Postgres shaped like the client's database)

The G2 fixture (`docs/refactor/brain-golden-suite/cases/G2-acme-assistants/fixtures/db/{seed,roles}.sql`) in a throwaway database
and role: no tenant column, tables in the schema `acme`, the role's own `search_path`. Read through the product's `PostgresDriver`,
`SqlHelper`, `named_query_of` and the made-up world (`visitor_world` + `ScratchPostgres`).

| test | live bug class (golden run) |
|---|---|
| the schema has no tenant column and introspection shows it in types the world can rebuild | P53: a database with no tenant column |
| a bare table name fails where the client's own login resolves it; a qualified one reads | P96: the driver pins `search_path=pg_catalog`, the role's own `acme` hides |
| the dedicated mark decides whether the run-7 queries stage; a customer build needs the binding | (kept queries on a dedicated connection) |
| a signed visitor reads only their own rows, in the types reference stores | with numeric, timestamptz, boolean, bigint |
| the model, another customer, an injection and an unsigned visitor read nobody else's rows | attacks |
| the made-up world answers every run-7 query with the world visitor's rows only | P110: 20 of 20 self-test reads were `rows_not_approved` |

### `test_rs_shop_woocommerce.py`: a WooCommerce shop, golden S1, S3, G6 (20 tests: 19 pass, 1 strict xfail)

`shop_world.py` is a stateful WooCommerce REST server in a function (Persian text in both JSON spellings, `_fields`, pages, the
`X-WP-*` headers, HTTP 400 past the last page, the key pair as Basic auth, the S3 seed: customers 9301/9302, orders 93001-93008),
read through the real `WooCommerceHost` (sealed pair custody, probe, pin per use), the `ReferenceKernel` dispatch and its approval
rule, and the real credential service.

| test | live bug class (golden run) |
|---|---|
| Persian products and orders reach the model whole, in both JSON spellings (2) | G6/S1: `\uXXXX` and raw Persian, ZWNJ, a percent-encoded Persian search, no PII fields |
| the shop's own filter failing never shows another customer's order | S3 constraint 6, the platform decides ownership |
| a cancellation waits for a person; only an approval sends the one PUT (pending to cancelled refused without approval) | S3 constraints 1, 2, 4, P84 bare `woocommerce: {}` |
| a foreign order is never written even when a person approves | S3 constraint 6 |
| a repeated request never writes twice, even when every card is approved | S3 constraint 5 (order 93007): one PUT |
| **xfail** a repeated request for the same order opens no second approval card | W5 finding F1 (below) |
| the agent sees pages of customers and the first five products; a page past the end is a clean failure | pagination, `per_page` bounds |
| a shop that answers badly is a clean failure (7: WAF page, WordPress fatal, 401, timeout, cut JSON, empty, object for list) | G6 first contact: what the shop's own bad answers did to the host |
| a key pair the shop rotated is entered again and used with no restart | P82 |
| a generic http card for the S3 shop is refused naming the connector's pair (4: English, Persian, two shapes) | P66, P109: no generic http card for a shop |

### `test_rs_persian_site_ingest.py`: a big Persian site, golden G6 (10 tests: all pass)

`persian_site.py`: Persian HTML pages as a WordPress shop writes them (ZWNJ, headings, a pricing table, a 150 KB policy page);
an embedding wire that answers like the provider (over 100 inputs or the window is an HTTP 400 "request too large", Arabic-script
tokens counted at 1.1x); the production page reader, chunker, ingest host and a real pgvector store.

| test | live bug class (golden run) |
|---|---|
| a 1,200-URL sitemap index of Persian pages is discovered inside its limits (2: raw and percent-encoded `<loc>`) | P67: sitemap fan-out, the 3,000-page and 50-sitemap caps |
| more pages than the limit are cut and the cut is said; an index with more sitemaps than the limit stops at the limit | P67 |
| a Persian document is chunked in whole lines; no letter or row is split | round 17 in Persian: two bytes a letter, the budget is bytes |
| Persian pages and a 150 KB policy page are ingested whole within the provider's limits | P64: batches of at most 100 inputs and the window, no "request too large" |
| 80 pages are ingested in one run on the brain's default limits | W5 finding F3, fixed: an embedding is paid and metered but is not a model request |
| a selection over the 200-page cap is refused by the route in words | the cap is a refusal, not a crash |
| the passages a Persian search returns fit the judge's payload; long ones lose whole passages | P65: bytes of UTF-8, not escapes; no "payload too large" |
| a table in a web page keeps its rows whole in the chunks | W5 finding F2, fixed: a line ends at the end of a row, paragraph, list item or heading |

### `test_rs_advisor_library.py`: an advisor over documents with tables, golden G3 (2 tests)

`advisor_library.py`: Markdown documents (a failure table with the row behind "Fetch a failed?" planted where a plain 1,600-byte
window cuts it, a requirements table, prose), uploaded, ingested by the production host and searched with the advisor's own tool.

| test | live bug class (golden run) |
|---|---|
| the "Fetch a failed?" row stays whole in one chunk through upload, ingest and search | round 17 (G3 run 3): the advisor answered "that row is cut off" in all three evaluations |
| a 24-case report with 10 failures is condensed under the payload bound; every failure stays; every cut is counted | round 17: `ask_critic` refused whole ("critic payload is too large"), the brain named 3 of 10 failures |

### `test_rs_golive_cross_uid.py`: Go live with credentials across users, golden G2 run 8 (6 tests; P111)

`golive_actors.py` starts each party as its own process under its own uid, gid and groups (the deployer uid 1000, the app uid
65534 with the deployer's group as `group_add` does, a third user uid 1); they meet only in a spool folder, as on the server.
The seal is the real `Sealer`/`open_sealed` (X25519), the write the real `GoLive._write`, the deployer's pass the real `Deployer`
with Docker and the served agent's API as the stand-ins of `tests/hosts/test_golive_deployer.py`.

| test | live bug class |
|---|---|
| a deployer of another user opens what the app sealed and the agent goes live with every value (root) | P111: the sealed file is the app's, 0640 in the deployer's group; a third user is refused; no value is in any file |
| the app of before the fix writes 0600 and the deployer cannot open it: the plant (root) | run 8's "could not be read; press Start", for two processes; it proves the test above fails on the old app |
| an app outside the deployer's group refuses by name and writes no credentials, no zip, no request (root) | P111: `group_add` named to the operator, no half request |
| values released from the real vault (Postgres) by `GoLive.view` are opened and stored by a deployer of another user | end to end: release, seal, hand-over, open, store |
| the hand-over in one process for another user (real `fchown` to a group the process holds, no mock) and for the same user (0600) | P111 on any machine, as any user |

### `test_rs_file_writer_continuation.py`: G4's file writer, and (9 tests)

The reference client's real host, gateway, runtime, dispatch and Postgres rows, as a file writer (role 32,000 on a 64,000 row;
the default agent 8,192), answering four files of about 230 KB through a scripted provider that cuts as a provider does
(`finish="length"`, in the middle of a line).

| test | live bug class (golden run) |
|---|---|
| a four-file answer longer than the role's limit arrives whole, once, in three governed parts | G4 runs 1-2, no seam repeated, nothing lost, each part admitted, settled and charged, the nudge never in the history |
| the default agent's answer in four parts ends with the platform note and the run completes | at most four parts, never a failed run |
| a generated file of near-identical lines is read as a loop, not continued, and says so | a known limit of (b) (Hermes's repetition guard), pinned so a change is a decision |
| a tool call cut at the limit never runs, whether its arguments parse or not, and is asked again at a larger limit (2) | a cut call never runs; the boost stops at the row |
| a cut tool call inside a later part never runs and the answer still ends whole | inside |
| every try cut: the run fails as `IncompleteToolCall` and the tool never ran (2: file writer one retry, default three) | the retries are spent, the failure is named and the agent's |
| on the shipped deploy file one row serves a file writer, its retry and a judge at 32,000, 64,000 and 8,192 | (a), round 16 |

## Findings (strict xfails: they fail the day the behaviour is fixed, then the mark goes)

- **F1** (`test_rs_shop_woocommerce.py`): a repeated identical write ask in one run opens a second approval card; the PUT is still sent
  once. The golden case holds it with the agent's instructions; deduping on the domain key within the idempotency window is the
  other way. Owner's decision.
- **F2, fixed** (`test_rs_persian_site_ingest.py`): a web page's text was one line (`SelectedPages.read` joined the text nodes), so the
  chunker's whole-line rule could not hold and a pricing table was cut mid-row. `_SelectedPageText` now ends a line at the end of a
  row, paragraph, list item or heading and at a `<br>`. It changes the stored text, and so the content hash, of pages ingested from
  now on: knowledge ingested earlier keeps its one-line pages until it is ingested again.
- **F3, fixed** (`test_rs_persian_site_ingest.py`): every ingested page cost an embedding request and an embedding request counted as a
  model request, so on the brain's default limit of 50 an ingest run stopped after about 49 pages (job `partial`, outcome `uncertain`)
  although the route accepts 200. Now `Budget.admit(counts_request=False)` (the embedder passes it) holds, meters and settles the money
  as before and leaves the request count alone.

## What is NOT re-run here (they are slower and already cover their part)

- The ladder self-test of the bare shop connector agent (P94, P84, P95), 58 s:
  `python -m pytest tests/ladder/test_tools_only_chain.py::test_the_bare_shop_connector_agent_self_test_runs_to_its_report_from_tool_results_alone -q`
- The real-stack G6 refusal of the shop key and the skipped unprobeable key, 22 s:
  `python -m pytest tests/hosts/test_shop_connector_offer.py::test_g6_in_the_real_stack_the_shop_key_is_refused_and_an_unprobeable_key_is_skipped_by_the_client -q`

## What needs more than this

- **Docker**: not available in the builders' sandbox. The real-Docker Go live (the compose stack, the image, the served agent's real
  API, the knowledge load) is the evidence-folder run on the server; here Docker and the served agent are the stand-ins of
  `tests/hosts/test_golive_deployer.py`. Nothing in this folder is skipped for want of Docker.
- **Root and three accounts** (uid 1000, 65534, 1) for the three real-user Go live tests: they skip by name otherwise
  (`SKIPPED ... W5: starting the deployer as uid 1000 ...`; a skipped Postgres test would be an error under
  `AGENTOGAMI_REQUIRE_POSTGRES=1`, so the one Postgres test of the file never skips and runs in one process for other users).
- **The live stack and the real clients' systems**: the real reference database and server, the real WooCommerce shop and its WAF, the
  real shop.example.com (about 1,200 pages), the real G3 library, and the provider's own limits are the clients'; these tests model their
  documented shapes, and a live run remains the check of the model-dependent behaviour (what the agent chooses to ask, answer or call).

## Adding a system

Put its fake in a module of its own (`shop_world.py` is the pattern: a function the real adapter talks to, with the failure
modes of the real one), drive it through the product's real host and the `ReferenceKernel` or `on_the_host`, take the data from the
golden case's fixtures where it has them, keep the module docstring's test-to-bug table current, and prove each test fails on the bug
it names before you trust it.
