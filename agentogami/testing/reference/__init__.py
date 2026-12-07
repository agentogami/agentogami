"""The reference kernel (work item 02.01; spec 02 README row 02.01; design section 13.2 L1361-1371): the reference
composition in `client/` (one READ tool, `lookup_order`), run by a host's own entry, the census transport its only
fake, with the synchronous harness the red board's cases drive (`harness.ReferenceKernel`, which
`agentogami.testing.red_board.reference_kernel` returns), the worker host the harness kills (`worker_host`), and the
desk that counts the reads' effects across processes (`desk`)."""
