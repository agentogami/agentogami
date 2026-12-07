"""No erasure is reported complete while a required custodian is unbuilt, and the coverage
digest is derived from the REQUIRED set. Also (review F5) the manifest's custodian bound fits its literal.
Pure unit tests: no database."""

from __future__ import annotations

import hashlib
import json
from typing import get_args
from uuid import uuid4

from agentogami.kernel.events.registry import WorkspaceAttribution
from agentogami.kernel.policy import erasure as policy
from agentogami.kernel.runtime import workspace_lifecycle as lifecycle


class Census:
    def __init__(self, complete):
        self.complete = complete


def test_every_custodian_is_built_so_a_complete_erasure_can_be_reported():
    """Credentials, vault and composer are built; nothing is unbuilt."""
    assert policy.UNBUILT_CUSTODIANS == ()
    assert {"budget", "composer", "credentials", "vault"} <= set(policy.BUILT_CUSTODIANS)
    assert policy.erasure_complete(Census(True), Census(True)) is True
    assert policy.erasure_complete(Census(True), Census(False)) is False


def test_an_unbuilt_custodian_blocks_completeness_whatever_the_censuses_say(monkeypatch):
    monkeypatch.setattr(policy, "UNBUILT_CUSTODIANS", ("brand-new",))
    assert policy.erasure_complete(Census(True), Census(True)) is False, "complete=False while any is unbuilt"
    assert policy.erasure_complete() is False


def test_completeness_needs_every_census_complete_once_nothing_is_unbuilt(monkeypatch):
    monkeypatch.setattr(policy, "UNBUILT_CUSTODIANS", ())
    assert policy.erasure_complete(Census(True), Census(True)) is True
    assert policy.erasure_complete(Census(True), Census(False)) is False
    assert policy.erasure_complete(Census(True), object()) is False, "a census without `complete` is never True"
    assert policy.erasure_complete(Census(True), Census(1)) is False, "only a real True counts"


def test_the_real_censuses_expose_complete():
    from agentogami.hosts.exec_erasure import ExecCensus
    from agentogami.kernel.events.erasure import EventsCensus
    from agentogami.kernel.runtime.run_erasure import RunCensus
    assert ExecCensus(None, (), (), ()).complete is True and EventsCensus(None, (), ()).complete is True
    assert RunCensus.complete.fget is not None and policy.PolicyCensus.complete.fget is not None


def test_the_coverage_digest_is_derived_from_the_required_set(monkeypatch):
    required = sorted({*policy.BUILT_CUSTODIANS, *policy.UNBUILT_CUSTODIANS})
    assert list(policy.required_custodians()) == required
    expected = hashlib.sha256(b"agentogami/erasure/coverage/v1\x00" + json.dumps(required, separators=(",", ":")).encode()).hexdigest()
    assert policy.coverage_digest() == expected
    # Building a custodian moves its name; the required set, hence the digest, is unchanged.
    monkeypatch.setattr(policy, "BUILT_CUSTODIANS", tuple(name for name in policy.BUILT_CUSTODIANS if name != "vault"))
    monkeypatch.setattr(policy, "UNBUILT_CUSTODIANS", ("vault",))
    assert policy.coverage_digest() == expected
    # A newly required custodian changes it, built or not.
    monkeypatch.setattr(policy, "UNBUILT_CUSTODIANS", ("vault", "brand-new"))
    assert policy.coverage_digest() != expected


def test_the_built_custodians_are_all_manifest_custodians():
    literal = set(get_args(lifecycle._Custodian))
    assert set(policy.BUILT_CUSTODIANS) <= literal, "a built custodian the manifest cannot name"


def test_the_manifest_custodian_bound_fits_the_literal_and_room_for_the_unbuilt_ones():
    """F5: 13 literal values once `context` joined, and the bound was 12: a manifest naming all was refused."""
    literal = get_args(lifecycle._Custodian)
    bound = lifecycle.ErasureManifest.model_fields["custodians"].metadata[1].max_length
    assert bound >= len({*literal, *policy.UNBUILT_CUSTODIANS}), (bound, len(literal))
    binding = WorkspaceAttribution(workspace_id="ws_" + uuid4().hex[:12], client_id="c1", tenant_id="t1",
                                   subject_id="u1", kind="user")
    manifest = lifecycle.ErasureManifest(workspace=binding, coverage_digest=policy.coverage_digest(),
                                         custodians=tuple(literal), members=())
    assert lifecycle._manifest_identity(manifest, binding)[1], "a manifest naming every custodian is valid"

