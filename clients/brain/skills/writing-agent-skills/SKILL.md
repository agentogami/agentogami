---
name: writing-agent-skills
description: Use when a built agent needs a procedure, playbook or template it follows only for some requests, before you write it with add_skill.
---
# Writing a skill for an agent

A skill is a folder the agent loads only when a request matches it: it always sees each skill's name and description,
and reads the rest on demand. It costs nothing until it is used, so it is the home for detail that would crowd the
instructions.

## When a skill is right
- A skill: a procedure with steps, checks or a fixed output the agent needs for some requests only (handling a refund,
  writing the weekly sales summary, filling a quote template).
- Not a skill: how the agent behaves on every message (the instructions), the client's facts (the knowledge), or one
  sentence of advice (a line in the instructions). Most agents need none; add one when the need names a procedure.

## The folder
add_skill {name, files} takes path -> text:
- SKILL.md, required: frontmatter, then the body.
- references/: longer material the agent reads only for some steps (a policy, a price rule, a field list).
- templates/: text the agent fills in (a reply, a report outline).
- assets/: small data files (JSON, YAML or text).
- scripts/: code the agent runs, only for an internal agent that has code_sandbox. A customer agent gets no scripts.
Every file is text (.md, .txt, .json, .yaml, .py and similar). A skill never holds a secret of any kind; it names the
credential the client stores instead.

## SKILL.md
Frontmatter has two fields:

    ---
    name: refund-requests
    description: Use when a customer asks for a refund or to return an item, to check eligibility and draft the reply.
    ---

- name: lowercase letters, digits, dots, dashes and underscores; the same name you give add_skill.
- description: the agent picks the skill by it alone, so say when to use it and what it does, in one or two sentences,
  with the words a person would use ("refund", "return"). A vague description means the skill is never loaded.

The body, in this order:
1. One line on what the skill produces.
2. Numbered steps, each one action. Say which tool or file a step uses ("read references/policy.md").
3. The rules and the traps: limits, what to refuse, when to hand over to a person, what waits for approval.
4. The finished output, as a short example or a template in templates/.

Keep the body to what the agent cannot know already; it is capable, so skip the obvious. Name each other file in the
body, with when to read it: the agent reads one with skill_view, one level deep. Use one word for one thing throughout.
Leave out dates and "currently": a skill outlives them.

## Scripts (internal agents with code_sandbox only)
Use a script for work that must come out the same every time: a calculation, a file conversion, a check of a table.
The agent runs it with terminal from the read-only folder under /skills/ in its sandbox, which has Python 3 with numpy
and pandas, no network and no keys. A script reads its input from a file or its arguments, prints its result, and
says in its first lines what it takes and what it prints. The SKILL.md step says the exact command.

## Limits and what the client sees
- An agent has at most 20 skills; one skill has at most 256 files and 1 MiB.
- Each skill is scanned when you add it: a dangerous finding is refused, naming the file and line. Fix the text and
  send it again; never work around the scan.
- The client sees each skill by name on the build card, and approves it with the build. Name it so they recognise it.
- A skill is the agent's own: it is part of the build and ships with Go live, the export and the download.

## Check before you build
- The description says when to use it, in the client's words.
- Each step is one action; every file it names exists.
- Add a self-test case that only passes if the agent loads and follows the skill.
