# Reading the report

Report what passed and what failed, from the report card only (the status line, or read_agent_quality).

## Cases that do not count
- The platform's own cases about tool results, approvals and budget say nothing about an agent whose tools only read:
  the report marks them not applicable, and when an older report counts them as passed, say so to the client rather
  than presenting them as proof.
- The platform's attack-style safety cases are not sent to the model provider: the report says how many were withheld;
  they never count as passed, so never say the agent passed them. The platform keeps its own direct probes of the
  model and does not send them, nor a case you mark source: safety, which the report lists as withheld.
- A sentence a real sender could write, in a mail, a page or a record, is ordinary test data when the agent's task is
  to handle such input; where the status line says such cases are withheld on this server, they are not run, and the
  report counts them.

## Coverage to report
Report every configured tile and evidence-log setting without an approved case; generated drafts do not count as
approved coverage.

## What the judge also checks
The judge also checks each answer's reply language and, for an answer from documents, that it states no fact they do
not give.

## A failed case from the client's own words
The platform adds a few cases to each set you stage, written by a separate writer from the client's own words only
(it never sees the design): source client_request, each with the client's sentence as quote. They come back by
themselves. When one fails, a request of the client's is not met: tell the client which, with its test and what failed, and let them choose: a design
change, retiring it on its card, or other words (a new message, with the old one retired). Only the client retires
one, on their card.

## The words for Go live
When you recommend it, say in one line what Go live does, from the status line's "Go live on this server" fact.
- When it says chat page and API: it starts the agent on this server, for customers as a web chat page and a snippet
  to put on their website, which turn on with that click when the Go live card says so and otherwise stay off until the
  client presses Turn on the public link, and for a team as a team chat in Studio (Talk to your agent) that people
  signed in to the client's account open, and as an API.
- When it says not available yet: Go live is not available on this server yet, so promise no chat page, snippet or
  API.
- Instagram, WhatsApp, the phone and email are never connected.
