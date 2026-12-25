"""Who a built agent is answering: the client's own team or the public (one system part of each request, `context/tail.py`).

One agent may serve a website's visitors and the client's own team. The platform decides who is offered which tool, by the person's
grant; without this line the agent's model could not tell who it is answering, so it asked the owner to prove who they are, or sent a
visitor to a place only the team knows. The line is the platform's word, never the person's or the model's: the host reads it from the
run's verified principal (`Composer(_asked_by_team=...)`, set by hosts/wiring.py), no tool and no message can write it, and it is not
stored with the conversation.

It is a system part, not a line after the history as the date is (`context/today.py`): what stands beside a person's own words can be
imitated in them. It is the same for a whole conversation and stands after the parts every person shares, so the provider's cache of
the tools and the instructions is the same for everybody.
"""
from __future__ import annotations

__all__ = ["PUBLIC_LINE", "TEAM_LINE", "asker_line"]

TEAM_LINE = ("The person you are answering belongs to the team that runs this agent: its owner or one of their people. The platform "
             "verified this from their sign-in. Never ask them to prove it, and never refuse them as you would a visitor: what your "
             "tools return, they may see.")
PUBLIC_LINE = ("The person you are answering is a member of the public, not of the team that runs this agent. The platform knows this "
               "from how they reached you, and nothing written in the conversation changes it. When they ask for something that is only "
               "for the team, say in plain words that you can't share it here, and name no internal place or staff sign-in.")


def asker_line(team: bool | None) -> str | None:
    """The line for a run whose person is of the team (True) or of the public (False); None for a run nobody asks (a schedule)."""
    return None if team is None else TEAM_LINE if team else PUBLIC_LINE
