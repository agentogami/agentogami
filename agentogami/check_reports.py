"""Pure offline check reports and JSON rendering (design 12.7; 05.48).

Moved verbatim from hosts/check.py, which re-exports the same objects. Validation
and trusted host preparation remain with their existing owners. Reports contain
findings and declarations, never evidence of activation or approval authority.
"""

from __future__ import annotations

import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, computed_field

from agentogami.contracts import BudgetSpec, EffectClass, Profile, SecretErrorKind
from agentogami.profile_limits import RunLimitNumbers
from agentogami.validation_reports import ClientCheck, Refusal, ValidationReport

__all__ = [
    "ApprovalSummary", "CatalogEntry", "CheckReport", "CompositionSummary",
    "SecretCheck", "SpecReport", "ToolSummary", "render_json",
]


class _Record(BaseModel):
    """The report's records: frozen, strict, an unknown key refused, and no input in an error (as compose's
    `ValidationReport`)."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True, hide_input_in_errors=True)


class SecretCheck(_Record):
    """One secret reference of the deploy file. `where` is its place in the file, `name` the reference's name.
    `kind` says why an `unresolvable` one failed. `variable` is the environment variable the environment adapter
    reads for it (``None`` for another resolver). There is no field a value could go in."""

    where: str
    name: str
    status: Literal["resolved", "unresolvable"]
    kind: SecretErrorKind | None = None
    variable: str | None = None


class ToolSummary(_Record):
    """One tool of the agent: its name and version, effect class and approval rule, and whether it declares a
    resource key. The key itself is computed for each call from the call's arguments (`ToolSpec.resolve_resource`),
    so a check can show only that the tool declares one."""

    name: str
    version: str
    effect: EffectClass
    approval: Literal["never", "always", "when"]
    declares_resource_key: bool
    resource_key: str | None = Field(default=None, exclude_if=lambda value: value is None)


class ApprovalSummary(_Record):
    """One `policy.approvals` entry of the spec: the action it asks about and who may decide."""

    action: str
    role: str
    not_requester: bool
    expires_after: str | None


class CompositionSummary(_Record):
    """The composition report (design section 12.3 L1265): what a spec that validated would run with. `limits`
    are a root run's numbers, the spec's own with the profile's default for each it omits; `spend` is the spec's
    budget; `unverified` is what is outside a tested profile. It is built from what `validate` read (the spec,
    the profile and the tools' `ToolSpec`s), so it needs no database, no network and no secret. It is not
    compose's `CompositionReport` (02.93), which describes an agent already built, and building one needs a
    database for the spec snapshot and the resolved provider keys."""

    profile: Profile
    capabilities: tuple[str, ...]
    tools: tuple[ToolSummary, ...]
    approvals: tuple[ApprovalSummary, ...]
    limits: RunLimitNumbers
    spend: BudgetSpec
    unverified: tuple[str, ...]
    skill_pins: tuple[dict[str, str], ...] = Field(default=(), exclude_if=lambda value: not value)


class CatalogEntry(_Record):
    """04.05 descriptor facts; R2 leaves disabled implementations unimported.

    Checked metadata describes declarations, never built tools or conformance.
    No installed metadata package exists for disabled entries, so it stays null.
    """

    id: str
    status: Literal["checked", "disabled", "unavailable"]
    version: str | None = None
    provides: tuple[str, ...] = ()
    requires: tuple[str, ...] = ()
    config_schema: dict[str, Any] | None = None


class CheckReport(_Record):
    """What `agentogami check` found. `environment` is the `--env` it was asked for. `file_refusals` are the
    findings about the files themselves: one that exists and does not load (rule `load`), or a deploy file whose
    `environment:` is not the `--env` that names it (rule `environment`). `validation` is compose's report, or
    ``None`` when a file did not load, since there is nothing to validate. `composition` is the composition
    report, present only when nothing above refused: never half-built. `client` is the client scan and `secrets`
    the secret references of the deploy file (none when it did not load). `ok` is true when there is no refusal
    of any kind, no scan problem and no unresolvable reference (warnings do not count)."""

    environment: str
    file_refusals: tuple[Refusal, ...]
    validation: ValidationReport | None
    composition: CompositionSummary | None
    client: ClientCheck
    secrets: tuple[SecretCheck, ...]
    catalog: tuple[CatalogEntry, ...] = ()
    mcp_pins: dict[str, Any] = Field(default_factory=dict, exclude_if=lambda value: not value)
    skill_pins: dict[str, Any] = Field(default_factory=dict, exclude_if=lambda value: not value)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def ok(self) -> bool:
        return (
            not self.file_refusals
            and self.validation is not None
            and self.validation.ok
            and self.client.ok
            and all(secret.status == "resolved" for secret in self.secrets)
            and all(review["status"] == "reviewed" for review in self.mcp_pins.values())
            and all(review["status"] == "reviewed" for review in self.skill_pins.values())
        )


class SpecReport(_Record):
    """What `check_agent` found about one spec on one deploy file: the part of `CheckReport` about the spec.
    `refusals` are the findings made before `validate` (the caller's, such as a draft that did not compile).
    `validation` is compose's report, or ``None`` when there was no spec to validate. `composition` is the
    composition report, present only when nothing refused. `ok` is true when there is no refusal of either kind."""

    refusals: tuple[Refusal, ...]
    validation: ValidationReport | None
    composition: CompositionSummary | None
    catalog: tuple[CatalogEntry, ...] = ()

    @computed_field  # type: ignore[prop-decorator]
    @property
    def ok(self) -> bool:
        return not self.refusals and self.validation is not None and self.validation.ok


def render_json(report: CheckReport | SpecReport) -> str:
    """The report as JSON with a stable key order (sorted), ASCII only so any console prints it."""
    # Pattern from hermes-agent@0a374d167 hermes_cli/kanban_output.py:_print_json (L40-41, `json.dumps(obj,
    # indent=2)`), with changes: sorted keys, so the order does not depend on field order, and ASCII only.
    return json.dumps(report.model_dump(mode="json"), indent=2, sort_keys=True)
