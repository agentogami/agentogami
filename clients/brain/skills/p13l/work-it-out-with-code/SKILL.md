---
name: work-it-out-with-code
description: Use when a fact can be computed or checked with code: a client's file, expected test answers, a rule, a tool's logic.
family: workbench
tools: run_code, run_in_sandbox, test_scaffold, ws_write, ws_edit, ws_read, ws_list, ws_grep, ws_glob, propose_domain_tool
---
# Work it out with code

Your workbench is a private folder and a Python sandbox for this agent's design. The status line names its task id.
run_code, run_in_sandbox and the ws_ file tools on that task need no card: there is no network, no credential and no
package install there, so nothing in it can reach the client's systems or anyone else.

## When it helps
- A file the client uploaded: a csv, txt, md or json file is staged in work/inputs/ (ws_list names them);
  count, sum, group or check it with run_code, and report what you found with the numbers.
- Expected answers for self-test cases: compute them (a total, a date, a price rule) instead of guessing.
- A rule or a pattern: try a date rule, a regular expression or a discount formula on a few real examples before it goes
  into the agent's instructions or a query.
- A custom tool: try its logic on sample data with run_code before propose_domain_tool, so what you propose already works.

## When not
- What a typed tool already does: reading the knowledge, drafting the agent, trying a query (try_named_query) or a
  connector (try_connector_read).
- Anything that needs the network, the client's systems or a stored key. The workbench has none and refuses such a call.
  Real work on their systems is a task whose execution scope the client approves on its card (create_task).
- Work nobody needs. Size it to the need: an assistant that answers from the client's pages needs no workbench.

## How
1. Files go under work/, for example work/orders.csv; any other path is refused. One file holds at most 25 MiB, and the
   whole folder 256 MiB, counting the output each run leaves under .execution/.
2. run_code with the workbench task id runs Python with the sandbox image's own libraries. It reads work/ files by path,
   and through agentogami_tools.call it reaches only the workbench's file tools. A file your code saves to disk lasts
   only for that run: keep a result with ws_write.
3. A run stops after at most 120 seconds, and long output is cut; the result then carries a note saying so. Make the
   work smaller or split it, and run it again.
4. A destructive command (a recursive delete, DROP TABLE and the like) is refused: write a new file instead.
5. In a turn the platform started by itself, run_code, run_in_sandbox, ws_write and ws_edit on the workbench are refused;
   ws_read and ws_list still read the files already there.

## What it is
What you compute is evidence for your reply and your design. It is not a build, a self-test result or a fact the platform
records, and nothing on the workbench ships: code reaches the client's agent only through a proposal tool such as
propose_domain_tool and a card the client approves. Say what you checked and how.
