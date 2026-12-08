# Approval-Gated Order & Refund Desk (`examples/refund_approval_desk`)

Demonstrates Agentogami's `act` profile combining instant read tools with hash-bound human write approvals:

- `orders.lookup` (`EffectClass.READ`, `approval=NEVER`) inspects order state without pausing.
- `orders.issue_refund` (`EffectClass.WRITE_RECONCILABLE`, `approval=ALWAYS`) pauses the run until a `support_lead` (`not_requester: true`) approves the exact order ID, dollar amount, and reason, and reconciles uncertain network outcomes via `action.idempotency_key`.

Validate offline:

```bash
.venv/bin/agentogami check --client-root examples/refund_approval_desk --env dev
```
