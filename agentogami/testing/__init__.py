"""The shared test harness (spec 00 §4; design §4.4 `testing/*`, §12.1).

It ships in the package, so a client's CI can run it: `fakes/` (00.6), the Postgres fixture
`db.py` (00.7), crash points `faults/` (00.8), the red board's `NotBuilt`, stub and manifest
`red_board.py` (00.9), the census `census/` (02.50, 02.70), the conformance suite `agentogami test` runs
against a client's own composition, `conformance/` (02.48), and later `golden/`.
Nothing here is imported at package import time, so the legacy core needs no kernel extra.
"""
