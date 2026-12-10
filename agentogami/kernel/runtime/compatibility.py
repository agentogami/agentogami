"""Persisted contract origin, independent of package and SDK provenance.

Governed by spec 01 §4.2, spec 03 §8 and design §12.6 ("resumes only on a compatible release (same contract major,
readable message format)"); RF-03 (review finding K2) narrows "compatible" to the stored format.
Like LangGraph's explicit checkpoint version, compatibility uses the stored
format version, never the installed package label or a guessed legacy value.
The release grammar follows tests/contracts/surface_snapshot.py:parse_version.

A run row carries the contract release that created it (`runs.contracts_version`, 03.27; never rewritten). The public contract major also
moves for things nothing stores (host settings, deploy-file records: ), so the gate does not compare
majors: it looks up the stored format the row's major wrote and requires this release's. A major absent from the table
has no known stored format and is refused, as an unknown or malformed stamp is.

When you change what a run, its segments, messages, operations, approvals, events, policy revisions, grants, budget
rows or its spec snapshot store so that rows written before can no longer be read as they are, bump
`STORED_FORMAT_VERSION` (that is a contract MAJOR as well) and add the new major with it. When you bump the contract
major for anything else, add the new major with the current `STORED_FORMAT_VERSION`; importing this module fails when
the current major has no row for it. The tripwire, `tests/contracts/stored_format_snapshot.py` (golden
`stored_format.json`, test `test_stored_format.py`), covers only part of that list: the persisted contract records,
enums, aliases and constants, and the registered event payload schemas (`kernel/events/registry.py`) with the kernel
models (not enums or aliases) they reach. It judges a change in the stored direction: it fails when one of those
changes so older rows may not read back without the bump, and when the table loses or changes an entry. It accepts
only what it proves is a loosening: a Literal that only grows, a union that only grows with its old members in their
order, a numeric or length bound that only loosens, `strict` removed, required made optional, `extra` from forbid to
ignore or allow, an enum member added; everything else it does not follow stays a change that needs the bump. What it does not see includes messages (SDK `ModelMessage`,
covered by the SDK decode check and T01.18), validator bodies (a tightened validator passes), the contents of
`OpenPayload` events, `spec_snapshots.report`, `workspace_lifecycle.manifest` and `custodian_receipts`, the `cap_*`
capability tables, other kernel-internal JSON (`history_projections.source_ranges`,
`budget_scopes.recent_fingerprints`), opaque JSON columns (`operations.args`, `preconditions`, `receipt`, `evidence`,
`runs.result`, `approvals.reviewers`), and the columns (Alembic). A change there still needs the bump by hand.

The stamp names the release that created a run, not the last one that wrote to it. So an older build refuses a run a
newer major created, but accepts a run it created that a newer major of the same stored format then continued; that
is the limit a minor-version rollback already has (RF-03 review finding 3).

Benchmark: stored-format version -> langgraph@49cce0c libs/checkpoint/langgraph/checkpoint/base/__init__.py:LATEST_VERSION
and pregel/main.py:_migrate_checkpoint; pi@a13d35a packages/coding-agent/src/core/session-manager.ts:
CURRENT_SESSION_VERSION; hermes-agent@0a374d16 hermes_state_common.py:SCHEMA_VERSION (used by hermes_state_schema.py) -> each keeps one integer for its
stored layout, apart from the package and API version, and changes it only with the layout -> ours is that integer;
unlike all three we never convert old history in place (spec 01 §4.1 "records are truth"): a format we cannot read is
refused, as before. Stricter than all three on the other side too: pi loads a session of a newer version as it is
(session-manager.ts:migrateToCurrentVersion returns early), and neither langgraph nor hermes refuses a newer version;
we refuse a major we have no row for, and a missing stamp, which pi reads as version 1.
"""

import re
from types import MappingProxyType

from sqlalchemy import and_, func

import agentogami.contracts as contracts
from agentogami.contracts import IncompatibleContract

_RELEASE = r"([0-9]+)\.([0-9]+)\.([0-9]+)"

# The stored format this release writes and reads (NET-NEW, RF-03: 1 is the first stored-format version; it names the
# format contracts 6.0.0 to 10.x wrote, unchanged across those majors).
STORED_FORMAT_VERSION = 1

# The stored format each contract major wrote. History, so append-only: never edit or drop an entry. 6, 7 and 8 differ
# only in host settings and deploy-file records; their persisted records are the same, so they
# are format 1. 9 (RF-02, `CompileMeta.summarizer`, an init parameter of a host-side compile record nothing stores) is
# format 1 as well. Majors before 6 are absent: their rows stay refused, exactly as before RF-03.
STORED_FORMAT_OF_CONTRACT_MAJOR = MappingProxyType({6: 1, 7: 1, 8: 1, 9: 1, 10: 1})


def _require_own_major_mapped() -> None:
    """RF-03 review finding 6: this release's own contract major must write `STORED_FORMAT_VERSION`. A major bump that
    forgets its row would refuse every new run at claim, a stuck deployment; so the import fails instead, by name. A
    RuntimeError, not an assert (which `python -O` drops) and not an ImportError (which optional-import code catches)."""
    parsed = re.fullmatch(_RELEASE, contracts.CONTRACTS_VERSION) if isinstance(contracts.CONTRACTS_VERSION, str) else None
    if parsed is None or STORED_FORMAT_OF_CONTRACT_MAJOR.get(int(parsed[1])) != STORED_FORMAT_VERSION:
        raise RuntimeError(f"CONTRACTS_VERSION {contracts.CONTRACTS_VERSION!r} has no STORED_FORMAT_OF_CONTRACT_MAJOR "
                           f"row for stored format {STORED_FORMAT_VERSION}: add its major to the table "
                           "(agentogami/kernel/runtime/compatibility.py)")


_require_own_major_mapped()


def _readable_majors() -> tuple[str, ...]:
    """The contract majors, as stamped digits without leading zeros, whose rows are this release's stored format."""
    return tuple(str(major) for major, stored in STORED_FORMAT_OF_CONTRACT_MAJOR.items()
                 if stored == STORED_FORMAT_VERSION)


def require_contract_origin(stored: str | None) -> None:
    """Refuse unknown/malformed origins, and origins of another stored format, without quoting untrusted stored data."""
    parsed = re.fullmatch(_RELEASE, stored) if isinstance(stored, str) else None
    if parsed is None or parsed[1].lstrip("0") not in _readable_majors():
        found = "unknown contracts" if stored is None else "incompatible contracts"
        raise IncompatibleContract(found, f"contracts {contracts.CONTRACTS_VERSION}")


def contract_origin_issue(stored: str | None) -> str | None:
    """05.47's fixed, value-free explanation of the execution guard's refusal.

    Classification only follows a real refusal; this is not a second compatibility policy.
    """
    try:
        require_contract_origin(stored)
    except IncompatibleContract:
        if stored is None:
            return "contract origin is unknown"
        if not isinstance(stored, str) or re.fullmatch(_RELEASE, stored) is None:
            return "contract origin is malformed"
        return "contract origin is of a stored format this worker does not read"
    return None


def claimable_contract_origin(column):
    """Filter before LIMIT so unknown origins cannot starve compatible work.

    The locked candidate is checked again by require_contract_origin before
    claim writes. PostgreSQL's absolute anchors match Python fullmatch.
    """
    return and_(column.op("~")(r"\A" + _RELEASE + r"\Z"),
                func.ltrim(func.split_part(column, ".", 1), "0").in_(_readable_majors()))


class _UnreadableSDKHistory(IncompatibleContract):
    """Only genuine SDK decoding failure permits explicit fresh continuation."""
