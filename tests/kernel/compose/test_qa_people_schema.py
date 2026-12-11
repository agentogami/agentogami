"""`identity.google.qa_people`: the operator's QA sign-in addresses, refused at load unless they cannot be anyone real.

A QA address is at a reserved top-level domain that no Google account can have, names no account, user, role or scope, appears
once, and on a production deployment is never an admin (an allow entry with `admin: true`). The secret is a vault reference.
"""
from __future__ import annotations

import copy
from typing import Any

import pytest
import yaml
from compose_harness import DEV_YAML
from pydantic import ValidationError

from agentogami.kernel.compose import DeploySpec

GOOGLE = {"client_id": {"secret": "google_client_id"}, "client_secret": {"secret": "google_client_secret"},
          "public_origin": "https://studio.example.com"}
OWNER = {"email": "qa-owner@studio.test", "account": "acct", "user": "qa-owner", "scopes": [], "roles": []}


def deploy(env: str = "dev", **google: Any) -> dict[str, Any]:
    raw = yaml.safe_load(DEV_YAML.read_text(encoding="utf-8"))
    raw["environment"] = env
    raw.setdefault("identity", {})["google"] = {**copy.deepcopy(GOOGLE), **google}
    return raw


def qa(email: str, secret: str = "qa_one") -> dict[str, Any]:
    return {"email": email, "token": {"secret": secret}}


def refused(raw: dict[str, Any], words: str) -> None:
    with pytest.raises(ValidationError) as caught:
        DeploySpec.model_validate(raw)
    assert words in str(caught.value), str(caught.value)


@pytest.mark.parametrize("email", ["qa-owner@studio.test", "QA-Builder@Team.Example", "member@x.invalid", "a@localhost"])
def test_a_qa_address_at_a_reserved_top_level_domain_loads_in_lowercase(email) -> None:
    spec = DeploySpec.model_validate(deploy(qa_people=[qa(email)]))
    assert spec.identity.google.qa_people[0].email == email.lower()
    assert spec.identity.google.qa_people[0].token.secret == "qa_one"


@pytest.mark.parametrize("email", ["someone@example.com", "owner@evil.com", "x@b.co", "x@example.org"])
def test_a_qa_address_anyone_could_hold_with_google_is_refused(email) -> None:
    refused(deploy(qa_people=[qa(email)]), "reserved top-level domain")


def test_a_qa_entry_names_no_account_user_role_or_scope_and_no_value() -> None:
    for extra in ({"account": "acct"}, {"user": "u"}, {"role": "builder"}, {"roles": ["builder"]}, {"scopes": ["x"]},
                  {"admin": True}):
        with pytest.raises(ValidationError):
            DeploySpec.model_validate(deploy(qa_people=[{**qa("a@b.test"), **extra}]))
    with pytest.raises(ValidationError) as caught:   # a pasted value instead of a reference
        DeploySpec.model_validate(deploy(qa_people=[{"email": "a@b.test", "token": "a-pasted-secret-value-0123456789abcdef"}]))
    assert "a-pasted-secret-value" not in str(caught.value)


def test_the_same_qa_address_twice_is_refused() -> None:
    refused(deploy(qa_people=[qa("a@b.test", "one"), qa("A@B.test", "two")]), "names the same email")


def test_on_production_a_qa_address_is_never_an_admin_but_elsewhere_it_may_be() -> None:
    admin = {**OWNER, "admin": True}
    refused(deploy("prod", allow=[admin], qa_people=[qa(OWNER["email"])]), "never an admin on a production deployment")
    for env in ("dev", "test"):
        assert DeploySpec.model_validate(deploy(env, allow=[admin], qa_people=[qa(OWNER["email"])]))
    # on production a QA owner who is not an admin is fine: the final pass signs in as the test account's owner
    assert DeploySpec.model_validate(deploy("prod", allow=[OWNER], qa_people=[qa(OWNER["email"])]))


@pytest.mark.parametrize("power", [
    pytest.param({"scopes": ["operator"]}, id="operator-scope"),
    pytest.param({"roles": ["operator"]}, id="operator-role"),
    pytest.param({"scopes": ["operator"], "roles": ["operator"]}, id="operator-scope-and-role"),
    pytest.param({"client_staff": True}, id="client-staff"),
])
def test_on_production_a_qa_address_never_holds_operator_power_by_any_other_field(power) -> None:
    """Review of the QA sign-in, fix 3: several routes decide by the operator scope or by client staff, not by the admin flag."""
    # The account is not in the deploy file's view (the host's client id is a setting): refused whatever the account, so a QA entry
    # on the deployment's own account, where the operator scope counts, is refused too.
    entry = {**OWNER, "account": "acme", **power}
    refused(deploy("prod", allow=[entry], qa_people=[qa(OWNER["email"])]), "a qa_people address never holds")
    for env in ("dev", "test"):
        assert DeploySpec.model_validate(deploy(env, allow=[entry], qa_people=[qa(OWNER["email"])]))
    # the same entry for an address that is not a QA one loads on production: the rule is the QA address's only
    other = {**entry, "email": "ops@example.com"}
    assert DeploySpec.model_validate(deploy("prod", allow=[other], qa_people=[qa(OWNER["email"])]))
