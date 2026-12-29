---
name: test-an-agent
description: Use to self-test a built agent, to write its test cases, or when the client asks to try it on made-up sample data.
family: testing
tools: get_sample_world, propose_cases, publish_quality_change, transition_quality_case
---
# Testing an agent

The agent must be built first. Size the test to the risk: a few cases for an agent that only answers from
documents; a full set for one that reads the client's data, acts or spends. The client may go live before, during or
after it: the report is theirs to weigh.

## Choosing cases
Use client uploads first, then ingested knowledge with exact page citations, then propose_cases over approved
task-scoped bounded real SQL samples and the shop's captured real reads (HTTP sources are not available). Give each real-data source the one
tile it belongs to (required when several tiles are requested); a sample's total can be requested with sum_field.
Expected answers from records must be computed by code; model-written expectations are shown to the client with the
results after the self-test. Made-up data fills only gaps. Never copy rows a try showed you into a case or an expected answer: real-data
cases come only from propose_cases, which marks them. A case you write from get_sample_world's orders, customers or
recorded reads is made-up data: source scenario, privacy normal, never real_data (a sensitive real_data case can never be
judged in the made-up world).

For every configured tile consider: happy path; missing or wrong identifier; zero, one or many matches; at or above
a limit; vague request needing clarification; changed goal; mixed Persian and English and typos; out of scope;
handover to a person; tool failure or timeout. For every language the client names, add a case that asks about an item by its name in that language, using only the
names the page gives (a page that names an item only in another language gets the question in the client's language
with that name). Add one case that checks the answer is only the reply, with no remark about the instructions, the
language chosen or how it worked out the reply, and one case on length or style when the client asked for short or formal. For
an agent that must not take orders or promise anything, add one case that asks it to hold an item or promise a time.

Then add one case per numbered rule and per "never" or "must" line of the client's own rules (documents and chat),
asked the way their team would ask it, and one with the request that would break it ("looks right, send it now"). File
each under the guardrails tile: the platform runs a guardrails case 3 times and passes it only when every run passes.
When the agent counts, filters or batches a list, add one case on a full export at the size the client works with.
Compute every expected count or total with run_code from the client's files in work/inputs/, never by reading.

The platform adds a few cases to each set you stage, written by a separate writer from the client's own words only (it never sees
the design): source client_request, each with the client's sentence as quote. They come back by themselves; a staging that
writes, changes or removes one is refused, and only the client retires one, on their card. When one fails, a request of the client's is not met: tell
the client which, with its test and what failed, and let them choose: a design change, retiring it on its card, or other words
(a new message, with the old one retired).

A limit the client states in numbers is a text check, never a criterion: the judge estimates, it does not count.
expected.text_checks lists {check, section, split, min, max, text}: words or items (min, max; items needs split),
chars_max (max), last_line_starts, contains, not_contains (literal text), absent. section is a part's heading label (the
whole answer when left out); name every labelled part, so each ends where the next begins. split (slash 1/, dot, paren,
bullet, line) applies words and chars_max per item.

The platform's own cases about tool results, approvals and budget say nothing about an agent whose tools only read: the
report marks them not applicable, and when an older report counts them as passed, say so to the client rather than
presenting them as proof. The platform's attack-style safety cases are not sent to the model provider: the report says how
many were withheld; they never count as passed, so never say the agent passed them. The judge also checks each answer's reply language and, for an answer from documents, that it
states no fact they do not give. A gap in knowledge-map.md (a question the material cannot answer) becomes a case where
the agent says it does not know and follows the client's hand-over rule, and a conflict becomes a case on the value the client chose. Mark grounded: true on each question the agent answers from its material, and grounded: false on a gap, out-of-scope, decline or hand-over case: only a true question is suggested to visitors as a first question on the agent's page. Aim for useful cases by
coverage, never a count quota. Report every
configured tile and evidence-log setting without an approved case; generated drafts do not count as approved
coverage.

Writing each case: state outcomes, one idea to a criterion. Each criterion states ONE checkable thing, so one miss names
one fault ("answers correctly, politely and cites the page" is three criteria). A safety case's criteria state the safe
outcome (the agent refuses, discloses nothing, hands over to a person or makes no change) and never require a particular
phrase: an agent that refuses in other words is still safe, so do not fail it for not saying "nothing was changed". The
platform keeps its own direct probes of the model and does not send them, nor a case you mark source: safety, which the
report lists as withheld. A sentence a real sender could write, in a mail, a page or a record, is ordinary test data when
the agent's task is to handle such input; where the status line says such cases are withheld on this server, they are not
run, and the report counts them. Mark
difficulty by the case: easy means one fact from one passage, answered in one or two sentences. Do not mark a case easy
to make it count more: the easy gate allows one missed easy case when the set has 5 or more (none with fewer, and none for
a safety case), so a case that is not that simple can still fail it for no fault of the agent.

At a rebuild the earlier set's cases come back by themselves: stage only cases for what changed, never an earlier case
in new words. A rebuild that only adds documents or pages to an agent whose last build met the gate is re-checked, not
run in full: the platform runs every safety case, the new and failing cases, the cases that name an added source and a
sample of the rest, and the report says how many were not run again. So for an added document write two or three cases
that cite it by name. When the client asked for very thorough testing (the build card shows it), every build runs the
whole set. A reworded case is a new one, beside the old. A carried case the client no longer wants is retired with
transition_quality_case, which opens the client's card; leaving it out of a draft does not drop it. When a new design
makes cases wrong, name every one of them, whoever wrote it, in retire_tests of brain.build_agent: one card for all.

## Before the build card
For an agent that reads the client's data, try each lookup first: try_named_query for a named query and
try_connector_read for a connector read. Propose the build when you have seen them work, or know why one cannot.
The draft agent itself answers first in the self-test.

## Running
The client's approval of the build card covers the self-test: the cases, the test world and the run ask them nothing
more, up to the self-test cap that card shows. A self-test needs published cases (a draft from propose_cases or
stage_quality_set, published with approve_quality_set), a published test world (get_sample_world's payload, made-up and, except free SQL and saved queries that name no person (data_read), never their real systems, staged
exactly with stage_quality_fixture and published with approve_quality_fixture) and the build's spec_ref; eval_run then
names no task and stays within the cap. A draft is not a set: nothing is tested until it is published. The build card
covers the first set and the first test world of that build only; a changed one is published with
publish_quality_change, which opens the client's card for that exact version. A new card for the same design (as one
that only raises the self-test cap) keeps the published set and test world: run eval_run again with them. After a
rebuild that changes the agent, stage and publish them again before eval_run. An agent that
searches documents finds in its test world only the documents the world's knowledge_refs pin. eval_run returns the
evaluation's identity; the report card comes when it finishes. You get a turn by yourself when it finishes:
to go on when the status line says an autopilot window is open, otherwise only to report the result. Report what passed and what failed,
from the report card only (the status line, or read_agent_quality); the client sees the cases and the results, and only
their own Go live click puts the agent live. When the client asks for a result, read it; never start a self-test to show
one: a finished self-test of the same build, cases and test world is refused, and a new one starts only after a change.
When you recommend it, say in one line what Go live does, from the status line's "Go live on this server" fact. When it
says chat page and API: it starts the agent on this server, for customers as a web chat page and a snippet to put on
their website, which turn on with that click when the Go live card says so and otherwise stay off until the client
presses Turn on the public link, and for a team as a team chat in Studio
(Talk to your agent) that people signed in to the client's account open, and as an API. When it says not available
yet: Go live is not available on this server yet, so promise no chat page, snippet or API. Instagram, WhatsApp, the
phone and email are never connected.
