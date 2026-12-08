"""Pure validation and client-scan records (design 4.5/10.3; 05.48).

Moved verbatim from kernel/compose/validation.py and scan.py. Their algorithms
keep ownership and re-export these same records; findings confer no authority.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from agentogami.contracts import Profile

__all__ = ["CapabilityReport", "ClientCheck", "Refusal", "ScanProblem", "ValidationReport"]


class _ReportRecord(BaseModel):
    """The report's records: frozen, an unknown key refused, and no input in an error."""

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)


class Refusal(_ReportRecord):
    """One reason the spec cannot be deployed. `rule` is the stable id, `where` the spec path and `hint`
    how to fix it."""

    # Pattern from hermes-agent@0a374d167 hermes_cli/config.py:ConfigIssue (L1034-1038: a message and
    # a hint), with changes: a stable rule id and a spec path. The same record is a warning when it sits in
    # `ValidationReport.warnings` (02.92).
    rule: str
    where: str
    message: str
    hint: str | None = None


class CapabilityReport(_ReportRecord):
    """Static enabled-capability metadata (04.02; spec 04 Contracts). No config or binding values."""

    id: str
    version: str
    provides: tuple[str, ...]
    requires: tuple[str, ...]
    config_schema: dict[str, Any] | None = None


class ValidationReport(_ReportRecord):
    """What `validate` found, for the environment and the profile it checked."""

    environment: str
    profile: Profile
    refusals: tuple[Refusal, ...]
    # What is reported and not refused (02.92: an unverified profile in dev). `ok` ignores it.
    warnings: tuple[Refusal, ...] = ()
    capabilities: tuple[CapabilityReport, ...] = Field(default=(), exclude_if=lambda value: not value)
    skill_pins: tuple[dict[str, str], ...] = Field(default=(), exclude_if=lambda value: not value)

    @property
    def ok(self) -> bool:
        return not self.refusals

    def as_report(self) -> dict[str, Any]:
        """The JSON-safe form `SpecRejected` carries (and `check --json` prints): refusals and warnings."""
        return self.model_dump(mode="json")


class ScanProblem(_ReportRecord):
    """One finding of the client scan: the client module (dotted, from its path), the line and why."""

    module: str
    line: int
    why: str


class ClientCheck(_ReportRecord):
    """The client scan of a folder: `ok` when it found nothing."""

    problems: tuple[ScanProblem, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.problems
