---
name: long-running-and-scheduled-work
description: When the client wants something to happen later, on a schedule, when another system sends an event, or as a long job.
---
# Long-running and scheduled work

Schedules (capability trg) are for internal agents: a person asks the live agent for one and approves it on a card, and
each scheduled request runs by itself after that, on Go live, the appliance and the export alike. Tasks (capability
tasks) are long work with their own workspace, and an agent with tasks cannot go live, so a design that leans on one is
often better as a schedule or as work staff start.

Work started by another system (a new invoice, a form row) is a webhook the client's staff add on a live internal
agent's Advanced › Webhooks; the build carries nothing for it. A scheduled report still needs a way to reach people:
one client wanted a weekly report "to happen by itself", and the agent could write it while delivery stayed the open
part.
