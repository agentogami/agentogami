"""agentogami's shared conformance suite, run against a client's own composition (work item 02.48; design section 12.3
L1266, section 13.2 L1361-1371, section 13.4 L1325; spec 02 README row 02.05).

`agentogami test` runs it with the client's evals: `pytest -p agentogami.testing.conformance.plugin
--agentogami-client=ROOT --agentogami-env=ENV --pyargs agentogami.testing.conformance`, on the test database
(`AGENTOGAMI_TEST_DATABASE_URL`, 00.7).

- `composition.py`: the client's `agent.yaml` and `deploy/<env>.yaml` read with compose's loaders, and its agent
  registered and assembled by `Composer` on a migrated schema, with placeholder secrets and a model transport that
  answers nothing, so no provider, network or secret value is reached;
- `plugin.py`: the pytest plugin, its two options and the session fixtures `agentogami_client`,
  `conformance_schema` and `client_composition`;
- `test_composition.py`: the cases that hold at the composition level, the seed of the suite: the spec passes
  `validate` and the deploy file's `environment:` is the one `--env` names (as in `check`), the engine passes the
  kernel's check with the kernel capability first (A3's composition part), every declared tool reaches the model
  only through dispatch's guard (A2's composition part), the client code passes the scan, and a fresh schema
  migrates to head;
- `runs.py`: the run-level checks moved here so far, functions over a kernel under test (`KernelUnderTest`, the
  reference kernel's steps): A6's three (02.01) and A2's tool census (02.01, the native case).
- `test_runs.py`: all assistant acceptance scenarios A1-A7/I13, selected by the shipped CLI. The plugin creates
  a fresh kernel per scenario on the actual client's files/catalog, with reviewed offline READ inputs and scopes.

The run-level cases (A1-A7, I13) join one ID at a time: the item that closes an ID moves its reusable check here
(`agentogami/testing/red_board.py` docstring, step 4), and until then the case is the red board's, in the repository's
`tests/conformance/`. The closing items are in spec 02's README (L13): A1 02.56, A2 02.76 and 02.01 (the native
case), A3 02.93, A4 02.14, 02.23, 02.34 and 02.66, A5 02.30-02.31, A6 02.01, A7 02.42 and 02.82, I13 02.98.

A2's seed case (`composition.dispatch_route_problems`, 02.76) lists the tools behind the guard of every toolset kind
(native, the legacy adapter's, a capability's) through the wrappers that keep names and combined toolsets, and fails
closed on the rest: it names a toolset whose tools cannot be listed before a run (an MCP server's, until its
connector item lists them), a wrapper that may rename or add tools, and a capability that adds a toolset to each run.

`plugin.py` requires every concrete scenario and a passed call report for every case. Deselection, partial/empty
parameters, skips, collection-only and setup-only runs cannot prove this suite (see its docstring).
"""

from agentogami.testing.conformance.capabilities import check_capability_conformance
from agentogami.testing.conformance.cards import render_cards
