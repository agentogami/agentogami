// Compile-time T05.12 checks, run by the production tsc -b command.
import type { AdminWorkspaceDetail, DecisionBody, Delta, LiveFrameMap, RunResult, StartBody } from '../src/api/generated'

export const start: StartBody = { input: 'Hello', request_key: 'request-1' }
export const decision: DecisionBody = { decision: 'request_changes', revision: 3 }
export const text: Delta = { kind: 'text', index: 0, text: 'Hello' }
export const args: Delta = { kind: 'tool_args', index: 1, text: '{}', tool_call_id: 'call-1', tool_name: 'lookup' }
export const completed: LiveFrameMap['tool.completed'] = {
  tool_call_id: 'call-1', tool: 'lookup', duration: 1.235, error: false, preview: 'Found',
}
export const nullableResult: RunResult = {
  run_id: 'run-1', status: 'completed', output: { answer: 'Hello' }, partial: null,
  limit_reason: null, verification_status: 'not_requested', pending_approvals: [],
  unresolved_operations: [], usage: { settled: { amount: 0, currency: 'USD' }, held: { amount: 0, currency: 'USD' } },
}

// @ts-expect-error Request identity is required.
export const missingRequest: StartBody = { input: 'Hello' }
// @ts-expect-error A native decision cannot submit legacy edit arguments.
export const legacyDecision: DecisionBody = { decision: 'edit', revision: 0, args: {} }
// @ts-expect-error Required nullable fields must still be present.
export const missingNullable: RunResult = { run_id: 'run-1', status: 'completed' }
// @ts-expect-error Tool arguments require call identity.
export const missingToolIdentity: Delta = { kind: 'tool_args', index: 0, text: '{}' }
// @ts-expect-error Text deltas do not carry tool identity.
export const textWithTool: Delta = { kind: 'text', index: 0, text: 'Hello', tool_call_id: 'call-1' }
// @ts-expect-error Serialized admin schema uses its public alias.
export type PrivateAlias = AdminWorkspaceDetail['schema_version']
// @ts-expect-error Generated records are read-only.
start.input = 'changed'
// @ts-expect-error Generated arrays are read-only.
nullableResult.pending_approvals.push('approval-1')
// @ts-expect-error JSON values of an unknown shape require narrowing.
export const unsafeOutput: string = nullableResult.output
