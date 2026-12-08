---
name: platform-modules
description: Choosing what an agent is built from, or checking whether the platform already does something before writing it yourself.
---
# The platform's modules

Most of what an agent needs exists already, with the approvals, limits and records a rebuilt one would lack.

- knowledge: the client's documents and pages, pinned whole or searched; up to 20 documents, a website counting as one.
- access.yaml: database reads. Fixed named queries with typed parameters and a tenant column (left out only on a database
  the client marked as theirs alone), or, for a team agent on such a PostgreSQL database, free SQL over approved tables and
  columns, at most 100 rows and 30 seconds a query.
- tools/<name>.py: your own pure tool, standard library only, run in the platform's sandbox on its arguments, with no
  network or keys; with no sandbox set up, each call is refused.
- memory: each signed-in person's notes.
- handoff: a conversation waits for staff in the Inbox.
- web: public search and page reading, ten paid calls a run.
- email: plain-text email from the client's own account to the addresses they list, each one approved.
- woocommerce: the client's shop, where this server has one.
- trg: approved schedules, internal agents only. tasks: long work; an agent with tasks cannot go live.
- code_sandbox, exec, deep_search, ver: a staff agent's offline sandbox, sandbox commands, long web research, checks of
  task work.
- Approvals: every write waits for the client's staff, bound to its exact arguments; staff may set an Inbox rule for
  small repeat cases.
- Go live: the client's click, any time once built; a customer agent gets a web chat page and a website snippet, a team
  agent an API, where the facts block says so.

find_plugins lists all of these, a new web API or MCP server, and what this workspace staged or tested; a card says
what the client supplies and the lines that attach it. The agent's own skills and sub-agents are outside the
agent folder in this profile.
