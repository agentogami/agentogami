"""The registry's own rules for a QA address (`identity.google.qa_people`), read from stored rows, offline.

Review of the QA sign-in: the write paths refused a QA admin on production, but the rows read at start-up were trusted, and a team
invitation from any account could take a QA address in. So:
- on production a stored `google_invites` row with the admin flag gives a QA address no operator identity (fix 2), and a grant
  with client staff makes a QA address no client staff (fix 3); the warning names the account, never the address;
- a QA address joins only an account whose owner is a deploy-file person or another QA person (fix 1), at the check every join
  passes (`check_join`) and at the start-up read of a row from before.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

import pytest

from agentogami.contracts import PolicySpec
from agentogami.hosts.identity_registry import IdentityRegistry, RegistryRefused, invite_account
from agentogami.kernel.compose.deploy import GoogleSpec
from agentogami.kernel.policy.account_members import Membership
from agentogami.kernel.policy.google_invites import Invite

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
QA, QA_OWNER = "qa-builder@studio.test", "qa-owner@studio.test"
FILE_OWNER, OUTSIDER = "boss@example.com", "outsider@example.com"


def spec(*, client_staff: bool = False, file_owner: bool = True) -> GoogleSpec:
    allow = [{"email": FILE_OWNER, "account": "file-acct", "user": "boss"}] if file_owner else []
    return GoogleSpec.model_validate({
        "client_id": {"secret": "gid"}, "client_secret": {"secret": "gsec"}, "public_origin": "https://studio.example.com",
        "invite_grant": {"scopes": ["text.read"], "roles": [], "client_staff": client_staff}, "allow": allow,
        "qa_people": [{"email": QA, "token": {"secret": "q1"}}, {"email": QA_OWNER, "token": {"secret": "q2"}}]})


def registry(*, production: bool, team: bool = False, **kw) -> IdentityRegistry:
    return IdentityRegistry(spec(**kw), client_id="acme", policy=PolicySpec(), production=production, team=team)


def invite(email: str, *, admin: bool = False) -> Invite:
    return Invite(email, invite_account(email), admin, "panel-admin", NOW)


def membership(account: str, email: str, role: str = "builder") -> Membership:
    return Membership(client_id="acme", account=account, email=email, member=invite_account(email), invited_by=account,
                      invited_at=NOW, expires_at=NOW + timedelta(days=7), accepted_at=NOW, removed_at=None, removed_by=None,
                      revision=1, role=role)


@pytest.fixture
def warnings(caplog):
    caplog.set_level(logging.WARNING, logger="agentogami.hosts.identity_registry")
    return caplog


# --- fix 2 and 3: a stored row never makes a QA address the operator or client staff on production ------------------------------


def test_on_production_a_stored_admin_row_gives_a_qa_address_no_operator_identity(warnings) -> None:
    reg = registry(production=True)
    reg.load([invite(QA, admin=True), invite(OUTSIDER, admin=True)])
    assert reg[QA].operator is None, "the QA secret would act as the deployment's operator"
    assert reg.member(QA).admin is False
    assert reg[OUTSIDER].operator is not None, "a real admin row still works"
    lines = [record.getMessage() for record in warnings.records]
    assert any(invite_account(QA) in line and "admin" in line for line in lines), lines
    assert not any(QA in line for line in lines), "the log names the account, never the address"


def test_off_production_a_stored_admin_row_still_makes_a_qa_address_an_admin() -> None:
    reg = registry(production=False)
    reg.load([invite(QA, admin=True)])
    assert reg[QA].operator is not None


def test_on_production_a_grant_with_client_staff_makes_a_qa_address_no_client_staff() -> None:
    reg = registry(production=True, client_staff=True)
    reg.load([invite(QA), invite(OUTSIDER)])
    assert reg[QA].identity.client_staff is False
    assert reg[OUTSIDER].identity.client_staff is True
    assert "operator" not in reg[QA].principal.scopes


# --- fix 1: a QA address joins only a deploy-file person's or a QA person's account ---------------------------------------------


@pytest.mark.parametrize("production", [True, False])
def test_a_qa_address_never_joins_an_outsiders_account(production) -> None:
    reg = registry(production=production, team=True)
    reg.load([invite(OUTSIDER), invite(QA_OWNER)])
    for role in ("builder", "member"):
        with pytest.raises(RegistryRefused) as caught:
            reg.check_join(invite_account(OUTSIDER), QA, role)
        assert caught.value.code == "qa_outsider"
    # a deploy-file person's account and a QA owner's account take it
    assert reg.check_join("file-acct", QA, "builder").role == "builder"
    assert reg.check_join(invite_account(QA_OWNER), QA, "builder").role == "builder"
    # an ordinary address is not affected
    assert reg.check_join(invite_account(OUTSIDER), "colleague@example.com", "builder").role == "builder"


def test_a_stored_membership_of_a_qa_address_in_an_outsiders_account_counts_for_nothing(warnings) -> None:
    reg = registry(production=True, team=True)
    reg.load([invite(OUTSIDER)], [membership(invite_account(OUTSIDER), QA)])
    assert QA not in reg, "a row from before the rule does not let the QA secret act in a stranger's account"
    assert reg.team_members(invite_account(OUTSIDER)) == []
    lines = [record.getMessage() for record in warnings.records]
    assert any(invite_account(OUTSIDER) in line and "qa" in line.lower() for line in lines), lines
    assert not any(QA in line for line in lines)
