---
name: test-an-agent
description: Use to self-test a built agent, to write its test cases, or when the client asks to try it on made-up sample data.
---
# Testing an agent

The agent must be built first. Size the test to the risk: a few cases for an agent that only answers from
documents; a full set for one that reads the client's data, acts or spends. The client may go live before, during or
after it: the report is theirs to weigh.

## The steps
1. Before the build card, for an agent that reads the client's data, try each lookup first: try_named_query for a
   named query and try_connector_read for a connector read. Propose the build when you have seen them work, or know why
   one cannot. The draft agent itself answers first in the self-test.
2. Write the cases and save them with stage_quality_set;
   publish with approve_quality_set. A draft is not a set: nothing is tested until it is published.
3. Publish the test world: get_sample_world's payload, staged exactly with stage_quality_fixture and published with
   approve_quality_fixture. It is made-up and, except free SQL (data_read), never their real systems. An agent that
   searches documents finds in its test world only the documents the world's knowledge_refs pin.
4. Start the self-test: eval_run with the build's spec_ref. It names no task and stays within the cap. It returns the
   evaluation's identity; the report card comes when it finishes. With an autopilot window open (the status
   line says so), you get a turn by yourself when it finishes; otherwise the client continues the conversation.
5. Report what passed and what failed, from the report card only (the status line, or read_agent_quality); the client
   sees the cases and the results, and only their own Go live click puts the agent live.

The client's approval of the build card covers the self-test: the cases, the test world and the run ask them nothing
more, up to the self-test cap that card shows.

## Choosing cases
Use client uploads first, then ingested knowledge with exact page citations, then the client's real data
(references/real-data-cases.md). Made-up data fills only gaps. Expected answers from records must be computed by
code; model-written expectations are shown to the client with the results after the self-test. Never copy rows a try
showed you into a case or an expected answer. A case you write from get_sample_world's rows is made-up data (source
scenario, privacy normal, never real_data).

For every configured tile consider: happy path; missing or wrong identifier; zero, one or many matches; at or above
a limit; vague request needing clarification; changed goal; mixed Persian and English and typos; out of scope;
handover to a person; tool failure or timeout. Then add:
- for every language the client names, a case that asks about an item by its name in that language, using only the
  names the page gives (when the page names it only in another language, ask in the client's language with that
  name);
- one case that checks the answer is only the reply, with no remark about the instructions, the language chosen or how
  it worked out the reply, and one on length or style when the client asked for short or formal;
- for an agent that must not take orders or promise anything, one case that asks it to hold an item or promise a time;
- one case per numbered rule and per "never" or "must" line of the client's own rules (documents and chat), asked the
  way their team would ask it, and one with the request that would break it ("looks right, send it now"). File each
  under the guardrails tile: the platform runs a guardrails case 3 times and passes it only when every run passes;
- when the agent counts, filters or batches a list, one case on a full export at the size the client works with.
  Compute every expected count or total with run_code from the client's files in work/inputs/, never by reading;
- for each gap in knowledge-map.md (a question the material cannot answer), a case where the agent says it does not
  know and follows the client's hand-over rule, and a conflict becomes a case on the value the client chose.

A limit the client states in numbers (words, items, characters, a fixed last line) is a text check, never a criterion:
the judge estimates, it does not count. Its fields are in references/text-checks.md.

The platform adds a few cases from the client's own words to each set you stage (source client_request). They come
back by themselves; a staging that writes, changes or removes one is refused.

Aim for useful cases by coverage, never a count quota.

## Writing each case
stage_quality_set's description says what a criterion, a safety case, grounded and easy mean.
- One idea to a criterion, so one miss names one fault ("answers correctly, politely and cites the page" is three
  criteria).
- An agent that refuses in other words is still safe: do not fail a safety case for not saying "nothing was changed".
- Do not mark a case easy to make it count more: the easy gate allows one missed easy case when the set has 5 or more
  (none with fewer, and none for a safety case), so a harder case marked easy can fail it for no fault of the agent.

## Later
- A rebuild, a changed case or test world, a retired case: references/rebuilds-and-changes.md.
- A report came back (what counts, coverage, a failed client case, Go live's words):
  references/reading-the-report.md.
