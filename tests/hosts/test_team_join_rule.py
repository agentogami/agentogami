"""The team routes ask the host's team-join rule (`hosts/team_join.py`) on the real host and Postgres.

- No rule registered (a self-hosted install, billing off): the owner may invite and their view says so.
- A registered rule that refuses: the invitation is refused with the rule's own status, code and sentence, nothing is written, the
  owner's view says they cannot invite, and the refusal is logged with the code and the account (never an address).
"""
from __future__ import annotations

import logging

import pytest
from test_admin_people import ORIGIN, people_client, run
from test_api import api_db, no_network  # noqa: F401 (fixtures)
from test_team_routes import PAT, fresh, rows, team_on  # noqa: F401 (fixtures)

from agentogami.hosts.identity_registry import invite_account
from agentogami.hosts.team_join import JoinRefused, set_team_join_rule

pytestmark = [pytest.mark.postgres, pytest.mark.usefixtures("studio_on_a_non_brain_client")]

SAFE = {"Origin": ORIGIN}
SENTENCE = "This account cannot add people right now."


def test_with_no_rule_the_owner_invites_and_with_a_refusing_rule_nothing_is_written(api_db, tmp_path_factory, team_on, caplog):
    tmp = tmp_path_factory.mktemp("team-rule")
    root = people_client(tmp)
    team = invite_account(PAT)
    asked: list[str] = []

    async def refuse(account: str) -> JoinRefused | None:
        asked.append(account)
        return JoinRefused("seats_full", SENTENCE)

    async def scenario():
        async with await fresh(api_db, tmp, root) as api:
            pat = await api.browser(PAT)
            view = (await pat.get("/api/account/team")).json()
            assert (view["can_invite"], view["invite_refused"]) == (True, None), "no rule: yes"
            made = await pat.post("/api/account/team/invites", headers=SAFE, json={"email": "a@example.com", "request_id": "r1"})
            assert made.status_code == 201, made.text

            set_team_join_rule(api.kernel, refuse)
            view = (await pat.get("/api/account/team")).json()
            assert (view["can_invite"], view["invite_refused"]) == (False, {"code": "seats_full", "message": SENTENCE}), \
                "the owner's view carries the rule's own code and sentence, so Studio shows it"
            with caplog.at_level(logging.INFO, logger="agentogami.hosts.team_routes"):
                refused = await pat.post("/api/account/team/invites", headers=SAFE,
                                         json={"email": "b@example.com", "request_id": "r2"})
            assert refused.status_code == 402
            assert refused.json() == {"detail": SENTENCE, "code": "seats_full"}, "the rule's own code and sentence"
            assert asked == [team, team]
            assert [row[1] for row in await rows(api)] == ["a@example.com"], "the refused invitation wrote nothing"
            logged = [record.getMessage() for record in caplog.records if "refused by the account rule" in record.getMessage()]
            assert logged == [f"team: an invitation was refused by the account rule (seats_full), account={team}"]
            assert "b@example.com" not in caplog.text, "never an address in the log"

    run(root, scenario())
