---
name: outreach-and-reply-emails
description: Building an agent that drafts or sends outreach, follow-up or reply emails under the client's rules.
---
# Outreach and reply emails

A campaign's rules (exclusions, segments, batch sizes, a fixed footer, a length cap, claims to avoid) are counting and
checking. An engineer who built the same follow-up agent by hand put them in tools, a planner for the list and a checker
that appends the footer, and won where the model counted: ours said twelve leads were outside the UK and Ireland, not
eleven.

In one build, instructions that made every email wait for a batch approval left no path for one named lead's draft, and
its outside test score fell from 14 to 10 of 20. A rule the documents leave open, such as what an auto-reply means for
the sequence, is a choice worth naming to the client. The email capability sends plain text, one address at a time, only
to listed addresses or domains, each email approved by staff.
