# Contributing to Agentogami

Thank you for contributing to Agentogami! Small, focused pull requests backed by offline tests are the fastest to review and merge.

> ### Your first contribution in 15 minutes
>
> 1. **Run it.** Follow the [Quickstart](docs/QUICKSTART.md), or [your first agent](docs/FIRST-AGENT.md) from the command line.
> 2. **Pick a task.** Open the [good first issues](https://github.com/agentogami/agentogami/issues?q=is%3Aopen+label%3A%22good+first+issue%22) and comment on one, so two people do not do the same work.
> 3. **Run the tests of what you change.** After the setup in [step 2](#2-run-the-tests): `.venv/bin/python -m pytest tests/<the folder or file you changed> -q`.
> 4. **Open a pull request** against `dev`. The [checklist](#pull-request-checklist) says what to run first.
>
> Not sure where to start? Ask in [Discussions](https://github.com/agentogami/agentogami/discussions). [COMMUNITY.md](COMMUNITY.md) says where to ask what.

## Ways to contribute

- **Report a bug:** Open an Issue describing your setup, exact reproduction steps, expected vs. actual behavior, and logs (with all keys/secrets redacted).
- **Propose an enhancement:** Open an Issue explaining the use case first so we can align on design before you invest time coding.
- **Submit a fix or feature:** Comment on the Issue you are tackling and open a pull request against `dev`, our integration branch (`main` holds releases).
- **Translate the docs:** Pick a language and a page, and add a Markdown file. No code is needed. See [Translating the docs](#translating-the-docs).
- **Report a security issue:** Never post security vulnerabilities in public Issues—follow [SECURITY.md](SECURITY.md).

## Local setup

Step 2 below sets up the tests. The same steps, with the Studio build, are in [docs/QUICKSTART.md](docs/QUICKSTART.md). Tests require a PostgreSQL 16 database with `pgvector` whose database name ends in `_test`.

## From clone to pull request, in five steps

Follow these steps in order. Steps 1 and 2 get a working copy. Steps 3 and 4 find a task and say how to build it. Step 5 says how to measure an agent.

### 1. Start the system

There are two ways, for two jobs.

**One agent, in a terminal.** This is the quick way to see the engine run your own tool. It needs Docker for a throwaway database and one model key, and it serves on this machine only. The whole walk is in [docs/FIRST-AGENT.md](docs/FIRST-AGENT.md).

```bash
# in the virtual environment where the engine is installed (docs/FIRST-AGENT.md, step 1)
agentogami new my-agent --dir ../my-agent
cd ../my-agent
export AGENTOGAMI_SECRET_ANTHROPIC_API_KEY=<your key>
agentogami dev          # serves the agent on http://127.0.0.1:8000
agentogami run          # in a second terminal: chat with it
```

**The whole product, with Studio and the Brain.** Use this when your change shows in Studio or in the Brain.

```bash
cp .env.example .env
# In .env, set AGENTOGAMI_DEPLOY_DIR=./clients/brain/deploy/presets/openrouter
# and OPENROUTER_API_KEY=<your key>
docker compose up --build -d
```

Open http://127.0.0.1:8080 and sign in with `STUDIO_ACCESS_TOKEN` from `.env` (default `agm-local-dev-token`). Direct provider keys and the code sandbox are in [docs/QUICKSTART.md](docs/QUICKSTART.md).

Most changes do not need a running system. Their tests run offline.

### 2. Run the tests

Install, once:

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -e ".[kernel,service,mysql]" --group dev
.venv/bin/python -m pip install --no-deps -e clients/brain
npm --prefix ui ci        # only when you work on Studio or packages/brand
```

Start a test database. It is PostgreSQL 16 with `pgvector`, and its name must end in `_test`:

```bash
docker run -d --name agentogami-pg-test -p 127.0.0.1:5432:5432 \
  -e POSTGRES_USER=agentogami -e POSTGRES_PASSWORD=agentogami \
  -e POSTGRES_DB=agentogami_test pgvector/pgvector:pg16
export AGENTOGAMI_TEST_DATABASE_URL="postgresql+psycopg://agentogami:agentogami@127.0.0.1:5432/agentogami_test"
```

Run the tests of what you changed, not the whole suite:

```bash
.venv/bin/python -m pytest tests/<the folder or file you changed> -q
```

Tests are offline. `tests/conftest.py` blocks every network connection that is not loopback. Models are scripted fakes in `agentogami/testing/`, for example `ScriptedModel` in `agentogami/testing/fakes/model.py`. A test that needs the network is a script, not a test.

Before you push, run the checks in item 4 of the checklist below.

### 3. Pick an issue

Start with the [roadmap](https://github.com/agentogami/agentogami/issues/118). It lists what the core team is building, where a first contribution fits best, and which tasks are hard. Then read the issue you want. Comment on it before you start, so two people do not do the same work.

Each issue carries labels. This is what each one asks of you:

| Label | What it asks |
|---|---|
| `good first issue` | Good for newcomers. It needs no knowledge of the kernel. Comment, then open a small pull request. |
| `connector` | A ready connection to an external system: one small data file, plus a live check with your own test account, and no engine code. It follows the steps in part 4. Connectors wait for the [connector kit](https://github.com/agentogami/agentogami/issues/67), so check that the issue is not `blocked`. |
| `experienced developer` | The change touches how a run lives, how a tool call is admitted, approvals or tokens. Post a plan in the issue first. Unit tests alone do not merge it: the issue lists attack tests that must pass. |
| `needs design` | Post a short plan in a comment and wait for a maintainer to answer before you write code. |
| `blocked` | It waits for another issue to be merged. Do not start it. The issue names what it waits for. |
| `waiting for a need` | Not planned until someone names a real need. If that is you, say who needs it and why, in a comment. A maintainer answers before any work starts. |
| `maintainers` | The core team is doing this. Do not start it. A comment with a use case or a review is welcome. |
| `size: S` | About a day or less. |
| `size: M` | One to three days. |
| `size: L` | More than three days. Say in a comment how you would cut it into small pull requests. |

The size labels are an estimate for someone who knows the code. They are not a limit.

### 4. Follow the railroad

There is one way to do each kind of task.

- **A connector.** Follow [docs/ADDING-A-CONNECTION.md](docs/ADDING-A-CONNECTION.md).
- **A skill.** A skill teaches the resident AI engineer or a built agent how to do one kind of job. It is a folder of text in the open Agent Skills format, with no engine code. Follow [docs/ADDING-A-SKILL.md](docs/ADDING-A-SKILL.md): add the folder to the shelf, run `agentogami skill check`, and bring its test cases.
- **A capability.** A capability is a folder under `agentogami/capabilities/`. The smallest real example is `agentogami/capabilities/handoff/`. A capability has these parts:
  1. `<id>/__init__.py`, with a one-line docstring.
  2. `<id>/descriptor.py`. It holds a class with `id`, `version`, `provides`, `requires`, `config_model` (a Pydantic model for the capability's settings), `kernel_compat` and `build(ctx)`, which returns the capability's tools and its model instructions (`CapabilityDescriptor` in `agentogami/contracts.py`). The module ends with `descriptor = <the class>()`. Each tool is a `ToolSpec` with an effect class, so every call goes through dispatch like any other tool call.
  3. `<id>/adapter.py`, only if the capability wraps a PydanticAI Harness part. It is the one place the Harness may be imported (`.importlinter`). `agentogami/capabilities/web/` has one.
  4. One line in `agentogami/capabilities/catalog.py`. The catalog is a fixed map from the capability id to its descriptor. A release adds to it. No client and no plugin does. A third-party plugin system is [waiting for a need](https://github.com/agentogami/agentogami/issues/108).
  5. The text that tells the model how to use the capability, in `agentogami/capabilities/guidance.py`.
  6. Tests. The catalog and import rules are checked in `tests/capabilities/` (`test_catalog.py`, `test_capability_imports.py`, `test_capability_guidance.py`). The capability's own behaviour is tested like `tests/hosts/test_handoff.py` tests the hand-off. Run `.venv/bin/lint-imports` as well: the kernel never imports capabilities, and a descriptor never imports the Harness.
- **An `experienced developer` issue that also says `needs design`.** Post a plan in the issue before any code. Say what you will change, which files, which invariant from [AGENTS.md](AGENTS.md) it touches, and which attack tests you will write. A maintainer answers the plan. Write code only after that answer.

### 5. Measure an agent

`agentogami test` runs the tests of an agent. Run it from the agent's folder, with `AGENTOGAMI_TEST_DATABASE_URL` set as in step 2:

```bash
cd examples/assist_minimal
../../.venv/bin/agentogami test --env dev
```

It runs the agent's own `evals/` folder, if there is one, and the conformance suite that ships in the package, on the agent's own composition. The conformance suite calls no model and reads no secret (`agentogami/hosts/test.py`).

The graded test, which scores an agent's answers with a calibrated judge, runs only inside the Brain today. A command a developer can run for it is tracked in the roadmap, as [issue 105](https://github.com/agentogami/agentogami/issues/105).

## Translating the docs

The documentation site ([agentogami.github.io/agentogami](https://agentogami.github.io/agentogami/)) comes in English, Korean (`ko`), Japanese (`ja`), Simplified Chinese (`zh-cn`), French (`fr`), Spanish (`es`), Arabic (`ar`) and Persian (`fa`). English is the source. A page nobody has translated yet shows in English with a notice, so a translation can be one page at a time. You only add Markdown files; the site, its language picker and the notice on each page are built from them.

**What is translated.** Every page in `docs/` except two. `docs/REFERENCE-PARAMETERS.md` (about 65,000 words of parameter tables that change with every default) stays in English, and the translated pages link to it. `docs/README.md` only feeds the sidebar and is replaced by the site's home page, which has its translations in `docs-site/src/content/docs/<code>/index.mdx`. `CHANGELOG.md`, `SECURITY.md` and this file are not translated either. The list of rules is in `docs-site/locales.mjs` (`NOT_TRANSLATED`). The README translations (`docs/i18n/README.<code>.md`) are separate files and keep their path.

**Add a page**

1. Pick a page that is not translated yet. `npm --prefix docs-site run check-translations` lists, per language, the pages still missing.
2. Copy the English file to `docs/i18n/<code>/<SAME-FILE-NAME>.md`, for example `docs/i18n/fr/QUICKSTART.md`. Use the codes above, in lower case. A new folder is enough: nothing else needs to change.
3. Print the hash of the English page and start your file with this front matter:

   ```bash
   node docs-site/scripts/check-translations.mjs --hash docs/QUICKSTART.md
   ```

   ```yaml
   ---
   translation:
     source: 0123456789ab
     status: "draft, needs a native reader"
   ---
   # Your translated title
   ```

4. Translate the prose, the headings, the table text and the image alt text. Leave code blocks, commands, file names, environment variables, URLs and the names of products and API fields exactly as in English. The words for Agentogami's own terms (brain, Studio, dispatch, gateway, approval and so on) are in `ui/src/i18n/GLOSSARY.md`, the shared glossary of the product's languages. Docs translators follow it too, so Studio and the docs use the same word.
5. Links. Write them as a link in the English file would be written from your file's folder, so they work on GitHub too: `../../ARCHITECTURE.md` for another docs page, `../../../CONTRIBUTING.md` for a root file, `../../assets/...` for an image. On the site, a link to a page that has your language's version goes to that version, and any other link goes to the English page. A link with an `#anchor` is not changed: the path you write decides, because a translated heading has its own anchor (`ARCHITECTURE.md#...` in your folder points to your translation).
6. Optional: add `docs/i18n/<code>/_sidebar.json` to translate the sidebar's group and page names. Copy `docs/i18n/fr/_sidebar.json` and change the values; a name you leave out stays in English.
7. Run `npm --prefix docs-site ci && npm --prefix docs-site run build`. The build copies your pages into the site and fails if a link is broken. Then `npm --prefix docs-site run dev` shows the site at `http://127.0.0.1:4321/agentogami/`.
8. Open a pull request against `dev` with the files of one language.

**Update a page.** When an English page changes, `npm run build` (and `npm --prefix docs-site run check-translations`) lists the translations whose `source` no longer matches it. Change your file to match the new English text, then replace `source` with the new hash. Until you do, the page shows a note that the English page has changed. These checks only warn; they never stop a build.

**Status.** A new translation starts as `status: "draft, needs a native reader"`, and the page says in its own language that a native speaker has not checked it yet. When a native speaker has read the page, they change it to `status: "checked by <name>"` (their name or GitHub handle), and the notice then names them. A page with any other status is listed as a warning.

**Add a language.** Add an entry to `docs-site/locales.mjs` with its name, its language tag, the writing direction (`rtl` for right to left) and the notice sentences, then follow the steps above.

## Pull request checklist

1. Branch from `dev` in your fork.
2. Read [AGENTS.md](AGENTS.md) and [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) before modifying kernel, gateway, dispatch, or host code.
3. Add or update tests. Write the failing test first, and watch it fail for the right reason:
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
6. Code from other projects: never copy code under GPL, LGPL or AGPL. Code you port from a permissive project gets one `# Ported from <repo>@<commit> <path>:<symbol>` comment where it starts (add "with changes" if you changed it), keeps its license header, and its repository is listed once in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

## License of contributions

By submitting a contribution, you agree that your contribution is licensed under the [Apache License 2.0](LICENSE) (per Section 5 of the license) and that you have the right to submit it. Any code adapted from another open-source project must carry a `# Ported from <repo>@<commit> <path>:<symbol>` comment, retain its license header, and include its notice in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

## Code of conduct

Please read and follow our [Code of Conduct](CODE_OF_CONDUCT.md).
