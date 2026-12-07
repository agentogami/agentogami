---
name: reports-from-exported-files
description: Building an agent that makes reports, totals or checks from files the client exports (CSV, spreadsheets).
---
# Reports from exported files

Arithmetic is where these agents slip, so the figures belong in a small pure tool the agent copies from. One whose tool
had no general calculation (sum, difference, percentage) refused to add three numbers.

The export reaches the tool best as a File argument (`export: File`): the agent names the file, the platform hands over
its text. Agents whose tool took the CSV as text retyped it into every call: 20 seconds a reply against 8 for one that
read the file, at twice the cost. Its tests read the real upload with input_file.

A weekly report tool read a guessed `week` header; the export said `week_start`. A try on the client's own file at real
size tends to catch that; tolerant headers, naming the one found, hold up better. A limit in numbers (250 words) is
checked better by code (text_checks) than the judge.
