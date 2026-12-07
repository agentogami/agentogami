---
name: sizing-the-effort
description: Deciding how much design, tooling and testing a particular agent deserves.
---
# Sizing the effort

An agent that answers from a few documents is mostly its instructions and its pins. A couple of tries on the likeliest
failures usually settle it; a tool, a database or a large test set adds cost and little else, and a short final test (each
case once) suffices.

Effort pays where the agent counts, filters, writes, or speaks to the client's customers: exact rules in a tested tool, tries
at real size, a case for each rule the client stated, and the full final test (rule cases three times). An engineer building
such agents by hand spent minutes writing, half an hour testing. Material arriving in pieces: one build after the last
piece costs one final test; one reporting agent paid a build and a full test per document. Parts nobody asked for and rules
nobody stated usually signal a design grown too heavy.
