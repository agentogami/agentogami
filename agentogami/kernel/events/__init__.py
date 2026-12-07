"""The events component (design section 4.3 L319; spec 02 state-events.md; work items 02.20-02.23): the
outbox (`outbox.emit` and its flush), the payload type registry (`registry`) and redaction (`redact`);
the cursor stream (`stream.EventStream`), its in-process wake-up after commit (`wake`) and SSE framing
(`sse`), work item 02.21; and the ephemeral deltas (`deltas`: `Delta`, `DeltaGap` and the in-process
`DeltaChannel`, redacted at publish; their SSE frame is `sse.delta_frame`, without `id:`), work item 02.22; and the
exporters (work item 02.23): the outbox relay (`relay.OutboxRelay` with `relay.outbox_lag`, which hands committed rows
to any `contracts.Exporter` outside every control transaction, at least once and in seq order per run, under one
advisory lock per client) and the structured-log exporter (`exporters.LogExporter`). Also the token estimate
(`estimate`, work item 02.53), pure like `redact`: kept here, below its two users, the gateway (the fit and the
bound) and dispatch (the spill), which are siblings and may not import each other; and, for the same reason, the
untrusted label (`untrusted`, 02.99, moved here by 04.37), which context's request tail and dispatch's
`read_artifact` share.

This file imports nothing on purpose: the vault and `agentogami.api` import `agentogami.kernel.events.redact`, which has no
runtime dependency, and importing a submodule runs this file first, so it must not load pydantic or SQLAlchemy. The client surface (`agentogami.api`) reaches `estimate`
through dispatch, and loads no driver for it.
"""
