"""Profiles are data (work item 02.92; compose-context.md section 4 "profiles/assist.yaml, profiles/act.yaml"
and section 5 row 02.92; design section 10.3 L1026-1033, section 9.1 L915-921).

`agentogami/profiles/assist.yaml` and `act.yaml` are package data. Each profile adds to the one before it
: `assist` -> `act` -> `research` -> `operator`. Stage 2 ships the first two; `research` and
`operator` have no file until spec 04 builds them, and asking for one raises `ProfileNotBuilt`.

A file holds, and `load_profile` returns (as a `ResolvedProfile`, the file stacked on the profiles it
`includes`):

- `effects`: the effect classes the profile adds (the stack's union is what it admits);
- `approvals`: whether it admits approvals (any profile of the stack that does makes the stack do);
- `requires`: the infrastructure design section 10.3's table names, as short names (a union);
- `recovery`: the recovery level, `L1` to `L3` (the highest of the stack);
- `verified`: whether its requirements are met (a stack is verified when every profile in it is);
- `defaults`: the limits an AgentSpec may omit (`RunLimitNumbers`). A later profile's value overrides the
  one before it, and the first profile must give every one.

`validate` (02.91, `validation.py`) asks the resolved profile what it admits, refuses a profile that is
not built, and refuses an unverified one outside `dev`. `ResolvedProfile.run_limits(spec)` gives the
numbers of a run's limits, with every one the spec omits filled from the defaults. It is pure. Runtime does
not call it: runtime takes the root `RunScope` from policy's `RootScope` port (02.82, called in `start`),
and the host composition (`hosts/wiring.py:open_kernel`, 02.42a) builds that port from these numbers.
`hosts/check.py` already reports them. 02.41's worker and scanner only read the scope stored on the run.
Spend is not among the defaults: money needs the spec's currency, and in stage 2 an absent amount stays
absent (`kernel/budget/spend.py`).

The module reads no database, no network and no secret. Resolved profiles are cached per profile.
"""

from __future__ import annotations

import functools
from dataclasses import dataclass
from importlib import resources
from typing import TYPE_CHECKING, Annotated, Literal, TypeVar

import yaml
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from agentogami.profile_limits import RunLimitNumbers, _Count, _Seconds, _Record
from agentogami.contracts import AgentSpec, EffectClass, Profile
from agentogami.kernel.compose.load import refusals_of

if TYPE_CHECKING:
    from importlib.abc import Traversable

__all__ = [
    "ProfileError",
    "ProfileNotBuilt",
    "ResolvedProfile",
    "RunLimitNumbers",
    "load_profile",
    "resolve_profile",
]

_PACKAGED = resources.files("agentogami") / "profiles"
"""The folder `load_profile` reads (package data, `pyproject.toml`'s `profiles/*.yaml`)."""

# What a profile FILE may give: a default is a real limit, so a count is at least 1 (depth may be 0, which is
# "no delegation") and a number of seconds is above 0. A spec may say 0; its number is kept as it is.
_DefaultCount = Annotated[int, Field(gt=0, strict=True)]
_DefaultSeconds = Annotated[float, Field(gt=0, allow_inf_nan=False, strict=True)]
_Requirement = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9-]*$")]
_Flag = Annotated[bool, Field(strict=True)]

_SECONDS_IN = {"s": 1, "m": 60, "h": 3600, "d": 86400}
_Number = TypeVar("_Number", int, float)


class ProfileError(Exception):
    """A profile file that cannot be used: unreadable, invalid, or in a cycle. Its text names the profile and
    what is wrong, and never quotes the file."""


class ProfileNotBuilt(ProfileError):
    """The profile has no file. In stage 2 that is `research` and `operator`, which spec 04 builds."""


class _DefaultsFile(_Record):
    """The `defaults:` of a profile file: each is optional, and an omitted one is the profile before it."""

    model_requests: _DefaultCount | None = None
    tool_calls: _DefaultCount | None = None
    active_time_s: _DefaultSeconds | None = None
    deadline_s: _DefaultCount | None = None
    max_policy_denials: _DefaultCount | None = None
    max_depth: _Count | None = None


class _ProfileFile(_Record):
    """One `profiles/<name>.yaml`."""

    name: Profile
    includes: tuple[Profile, ...] = ()
    effects: frozenset[EffectClass]
    approvals: _Flag
    requires: tuple[_Requirement, ...] = ()
    recovery: Literal["L1", "L2", "L3"]
    verified: _Flag
    defaults: _DefaultsFile = Field(default_factory=_DefaultsFile)


@dataclass(frozen=True)
class ResolvedProfile:
    """A profile stacked on the ones it includes (see the module docstring)."""

    profile: Profile
    effects: frozenset[EffectClass]
    approvals: bool
    requires: tuple[str, ...]
    recovery: str
    verified: bool
    defaults: RunLimitNumbers

    def run_limits(self, spec: AgentSpec) -> RunLimitNumbers:
        """The numbers of `spec`'s run limits: `limits.per_run`, `limits.max_depth` and
        `policy.max_policy_denials`, with every one the spec omits (`None`) filled from this profile's
        defaults. A pure function. Runtime does not call it: policy's root `RunScope` (02.82) is built from it
        by the host composition (`hosts/wiring.py:open_kernel`, 02.42a), and money (`spec.budget`) is not part
        of it."""
        per_run = spec.limits.per_run
        deadline = None if per_run.deadline is None else _seconds(per_run.deadline)
        return RunLimitNumbers(
            model_requests=_given(per_run.model_requests, self.defaults.model_requests),
            tool_calls=_given(per_run.tool_calls, self.defaults.tool_calls),
            active_time_s=_given(per_run.active_time_s, self.defaults.active_time_s),
            deadline_s=_given(deadline, self.defaults.deadline_s),
            max_policy_denials=_given(spec.policy.max_policy_denials, self.defaults.max_policy_denials),
            max_depth=_given(spec.limits.max_depth, self.defaults.max_depth),
        )


def _given(value: _Number | None, default: _Number) -> _Number:
    # `is None`, not falsiness: a spec that says 0 (no delegation, say) has given a number.
    return default if value is None else value


def _seconds(duration: str) -> int:
    """`30s`, `5m`, `24h` or `3d` in seconds. The schema already holds a duration to digits and one unit."""
    # Pattern from hermes-agent@0a374d1674 hermes_cli/kanban.py:_parse_duration (L265-282: units
    # s/m/h/d to seconds), with changes: no bare number and no fraction, since `AgentSpec`'s duration is
    # whole digits and a unit.
    return int(duration[:-1]) * _SECONDS_IN[duration[-1]]


@functools.cache
def load_profile(profile: Profile) -> ResolvedProfile:
    """The packaged profile `profile`, stacked on the ones it includes. Cached per profile. Raises
    `ProfileNotBuilt` for a profile with no file (`research`, `operator`) and `ProfileError` for a file
    that cannot be used."""
    return resolve_profile(profile, _PACKAGED)


def resolve_profile(profile: Profile, directory: Traversable) -> ResolvedProfile:
    """`profile` read from `directory` (a folder of `<name>.yaml` files) and stacked on the profiles it
    includes, recursively. `load_profile` is this over the packaged folder; the tests give another."""
    return _resolve(profile, directory, ())


def _resolve(profile: Profile, directory: Traversable, path: tuple[Profile, ...]) -> ResolvedProfile:
    # Pattern from hermes-agent@0a374d1674 toolsets.py:resolve_toolset (L375-414: a toolset's `includes`
    # resolved recursively and unioned with its own tools, a `visited` set against a cycle), with changes:
    # a cycle raises (Hermes returns [] for it, L399-401: its tools are "collected via another path"),
    # `path` holds only the profiles being resolved so a diamond is fine, each file is a validated closed
    # record, and besides the union of effects the stack carries approvals, requirements, a recovery
    # level, whether it is verified, and defaults that a later profile overrides.
    # Pattern from codex@a956835d02 codex-rs/utils/approval-presets/src/lib.rs:builtin_approval_presets
    # (L28-58: read-only, then a default that can edit, then full access): presets that build up from the
    # most restricted one, here by `includes` and not by a list.
    if profile in path:
        raise ProfileError("profile includes form a cycle: " + " -> ".join(p.value for p in (*path, profile)))
    file = _read(profile, directory)
    below = [_resolve(included, directory, (*path, profile)) for included in file.includes]

    defaults: dict[str, float] = {}
    for one in below:
        defaults.update(one.defaults.model_dump())
    defaults.update(file.defaults.model_dump(exclude_none=True))
    try:
        numbers = RunLimitNumbers.model_validate(defaults)
    except ValidationError as error:
        raise ProfileError(f"profile {profile.value}: defaults: " + "; ".join(refusals_of(error))) from None

    requires: dict[str, None] = {}  # an ordered set: the profiles below first
    for one in below:
        requires.update(dict.fromkeys(one.requires))
    requires.update(dict.fromkeys(file.requires))
    return ResolvedProfile(
        profile=profile,
        effects=frozenset(file.effects).union(*(one.effects for one in below)),
        approvals=file.approvals or any(one.approvals for one in below),
        requires=tuple(requires),
        # "L1" < "L2" < "L3" as text, and a later profile never lowers the level of one below it.
        recovery=max([file.recovery, *(one.recovery for one in below)]),
        verified=file.verified and all(one.verified for one in below),
        defaults=numbers,
    )


def _read(profile: Profile, directory: Traversable) -> _ProfileFile:
    file = directory / f"{profile.value}.yaml"
    if not file.is_file():
        raise ProfileNotBuilt(
            f"the {profile.value} profile has no file in the profiles folder: research and operator are built by "
            "spec 04, and stage 2 builds assist and act"
        )
    try:
        raw = yaml.safe_load(file.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as error:
        raise ProfileError(f"profile {profile.value}: cannot be read ({type(error).__name__})") from None
    try:
        read = _ProfileFile.model_validate(raw)
    except ValidationError as error:
        raise ProfileError(f"profile {profile.value}: " + "; ".join(refusals_of(error))) from None
    if read.name is not profile:
        raise ProfileError(f"profile {profile.value}: name: the file is named {read.name.value}")
    return read
