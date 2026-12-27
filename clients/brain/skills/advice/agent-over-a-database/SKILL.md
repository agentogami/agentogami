---
name: agent-over-a-database
description: Building an agent that answers from the client's database (orders, bookings, balances, reports over tables).
---
# An agent over a database

The client's login decides what any query can reach, so its reach is worth knowing early; introspect_database shows
tables, keys and row counts, not rows. Fixed named queries suit the answers people rely on daily and a customer's own
records. One for visitors starts from the answer a normal visitor expects: something no longer offered comes back
saying so, and a column's name says what its value is. A fixed query helps only as far as its filters follow the
questions: in a parts-catalogue agent the queries could not filter by maker or mounting, the words customers used. For
a team agent whose questions nobody can list in advance, free SQL over approved tables and columns fits better;
load_agent names the columns such a list leaves out.

A number the agent gives is worth checking against the rows its query returned, in the transcript.
