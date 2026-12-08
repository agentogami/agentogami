---
name: writing-a-tool
description: When an exact rule, calculation, format or check might belong in code rather than in the agent's instructions.
---
# Writing a tool

Code holds what has one right answer: counts, sums, exclusions, batches, date windows, formats, length limits, a fixed
footer. Words hold what needs judgement: tone, explanation, what to ask. In side-by-side builds, the hand-built agents'
tools for the arithmetic and the checks were their main advantage over rules kept in words.

A folder tool is one pure function with a one-line docstring (the build card shows it), standard library only, with
tests that include a refusal; it runs in the platform's sandbox on its arguments alone, with no network or key, and
takes a client's file as a File argument. It holds up better when it returns figures already formatted, names what it
refuses, and is tried on the client's real file rather than rows you made up. A general calculation beside the exact
ones (sum, difference, percentage) spares the agent from refusing a plain sum.
