---
name: email-outreach-agent
description: Use when the agent drafts or sends outreach, follow-up or reply emails under the client's rules: segments, exclusions, batches, a fixed footer.
---
# An agent for outreach and reply emails

## What tends to work

A campaign's rules (exclusions, segments, batch sizes, a fixed footer, a length cap, claims to avoid) are counting and
checking. An engineer who built the same follow-up agent by hand put them in tools, a planner for the list and a
checker that appends the footer, and won where the model counted.

A rule the documents leave open, such as what an auto-reply means for the sequence, is a choice worth naming to the
client.

## What it is built from

- A designed tool for the campaign's counting and checking: it takes the list file by reference (a tool argument that
  takes a file gets the file's text from the platform by its name) and works out in code who is excluded, which
  segment each person is in, how many go in each batch and whether an email carries the footer. The model writes the
  words of each email.
- The email part: plain text from the client's own account, one address at a time, only to listed addresses or
  domains, each email approved by staff.
- Approvals: each send waits for the client's staff, bound to its exact content; staff may set an Inbox rule for small
  repeat cases.
- Schedules, for a sequence that runs on its own in an internal agent.

## Where it went wrong

The model counted where a tool would have: it said twelve leads were outside the UK and Ireland, not eleven.

In one build, instructions that made every email wait for a batch approval left no path for one named lead's draft,
and its test score fell from 14 to 10 of 20.

Memory is not a shared list: in an email follow-up agent, a list of people not to contact lasted only for the
conversation.
