---
name: shaping-the-draft
description: Use before you change an agent's draft with propose_agent_ops: the evidence, the audience, abilities, the spend limit, the name.
family: draft checks
tools: try_draft, check_spec, propose_spec, propose_skill
---
# Shaping the agent's draft

The schema of propose_agent_ops says what each operation takes; this says when to use it.

## Evidence
Evidence is the client's exact words, a page you read, or a test ('case:<sha256>' names an approved case). Once the agent is built, set_purpose, edit_purpose, set_guardrail and
set_model each need why (one line: the failure it fixes, in plain words) and, as evidence, the failed case
("case:<sha256>") or the client's own words. Read the improvement history (improvement_step) first: a change that
removes or rewrites a line an earlier fix added is refused (the refusal names the line and its case) unless approved_by
carries the client's own words about that line, approving its removal.

## The instructions
Write them with the designing-agent-instructions playbook. Once the agent is built, change them with edit_purpose
{old, new}: old is text copied exactly from the current instructions (improvement_step and every refusal show them)
that occurs there once; only it changes. A whole set_purpose must carry base, the hash of the current instructions (the
last purpose_hash, or the one a refusal names); a missing or stale base is refused, and the first such refusal costs no
fix cycle (a second one right after it does: copy from the text the first showed).
- In set_purpose, word a language rule as what to do ("reply in the customer's language; when it is unclear, in ..."),
  with formal or friendly for Persian, never as a choice the agent must reason about.
- For an agent that answers customers, write the instructions so it answers only what was asked, the shortest useful
  answer first (a one-line question gets a one-line answer; hours, address or phone only when asked, or when the
  client's hand-over rule says to give it), never comments on its own corrections or role, and gives today's date, or
  how far away something is, only from the date the platform gives or a tool result.
- A helper that drafts a reply for staff writes one draft, in the customer's language unless the client named one.
Before asking for a build, or when the client asks, try the draft (try_draft) on two or three likely failures and fix them; a try that cannot run never blocks the build.

## Who the agent serves
Who the agent serves is not a question: set_audience from their words (internal when they say their own staff or team
use it, as in "my team keeps asking me the same questions"; else customer) and state it in the reply that opens the
build card. Internal needs their whole sentence (or six words or more) quoted from what they wrote in this
conversation. In that reply, say they can change it under the card's label in their language ("Who it serves" in
English); with approval rules, also name its "Act with approvals" label.

## Abilities
Add an ability only when a need calls for it, each with its evidence:
- memory (add_capability memory) for people who come back and expect to be remembered, each signed-in person keeping
  their own notes (website visitors are anonymous unless the client's site signs them in, and anonymous visitors get no
  memory). {config: {}} keeps each signed-in person's own notes; {config: {"agent_notes": true}} adds shared notes that
  staff approve (act only).
- handoff (act only): a person takes the conversation.
- code_sandbox runs code in its own locked sandbox, and the build card says so; never beside exec.
- a skill (add_skill) for a procedure, playbook or template it follows for some requests only: open
  writing-agent-skills first. A dangerous finding is refused naming the file and line; the build card shows the skill's
  name.
- the client's own MCP server (add_mcp_server) only when they already run one for the system the agent must use,
  otherwise their API: the connections playbook has the steps for both.
- add_knowledge takes the agent's sources by their exact name or id in this workspace; a customer agent with no sources
  reads nothing.
- Give the agent sub-agents (set_subagent) only when one answer needs several separate lookups, such as several
  products, policies or documents. Most agents need none.

## The spend limit
The spend limit is per answer (one customer message and its reply): when the client names a maximum per question or per
conversation, set it with set_guardrail budget_per_run (in USD, quoting their words); an average is not a maximum.
Otherwise an agent that only answers from documents is built with a small limit. The build card shows it. Economy is set
by the cost cap (budget_per_run), not by cutting one answer short: leave model_requests, tool_calls and active_time_s
unset unless the client names a figure; values too low are refused, naming the least.

## An agent that hands over files
A reply is cut at 8,192 tokens by default; an agent that hands over whole files (code, configuration) needs more: for
that agent only, set_model its main role to the same model with
max_output_tokens 32000, quoting the client's words about the files, and its instructions put each file's path on the
line above its code block, never inside it (a path comment inside breaks JSON and the frontmatter that must start on
line 1); every other agent keeps the default.

## The agent's name
Name the agent once with record_setting name: the business name or what the client calls it (Home, the chat page and
the export show it).
