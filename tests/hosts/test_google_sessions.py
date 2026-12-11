"""Google sign-in sessions are bounded per person, and the store as a whole by a ceiling a real service does not reach.

Before, the store held at most `MAX_SESSIONS` (20) sessions for the whole host, the oldest dropped first: the appliance owner's
figure (one person, `hosts/owner_access.py`) reused for every person who signs in with Google. On a service with open sign-up the
21st person signed in pushed the oldest signed-in person out. Now:
- a person holds at most `MAX_SESSIONS_PER_PERSON`; a new sign-in past it ends that person's own oldest session, nobody else's;
- the store holds at most `MAX_SESSIONS_TOTAL`, expired sessions are pruned at every sign-in, and only at the ceiling does the
  oldest session of all go (with one warning), so memory stays bounded whatever the sign-ins.
"""
from __future__ import annotations

import logging

import pytest

from agentogami.contracts import Secret
from agentogami.hosts import google_signin
from agentogami.hosts.google_signin import (MAX_SESSIONS_PER_PERSON, MAX_SESSIONS_TOTAL, SESSION_TTL_S, GoogleSignIn, GoogleUser,
                                            _digest)
from agentogami.hosts.owner_access import MAX_SESSIONS


class Clock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


def signin(people: int, clock: Clock) -> GoogleSignIn:
    allow = {f"person{i}@example.com": object() for i in range(people)}
    return GoogleSignIn(client_id="cid-0123456789abcdef", client_secret=Secret("s" * 32), public_origin="https://studio.example.com",
                        allow=allow, clock=clock)


def sign_in(google: GoogleSignIn, clock: Clock, email: str) -> str:
    """A session for `email`, as the callback makes one once the person is admitted (`_new_session`, the one place)."""
    clock.now += 1
    return google._new_session(GoogleUser("sub-" + email, email, "Some Person"))


def alive(google: GoogleSignIn, token: str) -> bool:
    found = google._sessions.get(_digest(token))
    return found is not None and found.expiry > google._clock()


def test_the_figures_are_per_person_and_a_ceiling_above_the_appliances() -> None:
    assert MAX_SESSIONS_PER_PERSON == 10 and MAX_SESSIONS_TOTAL == 10_000
    assert MAX_SESSIONS_TOTAL > MAX_SESSIONS, "the host-wide figure is no longer the appliance owner's"


def test_more_people_than_the_old_host_wide_cap_all_stay_signed_in() -> None:
    """The reviewer's defect: with 20 sessions host-wide, the 21st person evicted the first."""
    clock = Clock()
    google = signin(MAX_SESSIONS * 3, clock)
    tokens = [sign_in(google, clock, f"person{i}@example.com") for i in range(MAX_SESSIONS * 3)]
    assert all(alive(google, token) for token in tokens)


def test_one_person_signing_in_again_and_again_evicts_nobody_else_and_holds_a_bounded_count() -> None:
    clock = Clock()
    google = signin(31, clock)
    others = [sign_in(google, clock, f"person{i}@example.com") for i in range(1, 31)]
    mine = [sign_in(google, clock, "person0@example.com") for _ in range(MAX_SESSIONS_PER_PERSON * 5)]
    assert all(alive(google, token) for token in others), "another person's sign-ins pushed someone out"
    held = sum(item.email == "person0@example.com" for item in google._sessions.values())
    assert held == MAX_SESSIONS_PER_PERSON
    assert all(alive(google, token) for token in mine[-MAX_SESSIONS_PER_PERSON:]), "the newest sessions are kept"
    assert not any(alive(google, token) for token in mine[:-MAX_SESSIONS_PER_PERSON]), "the person's own oldest go first"


def test_expired_sessions_are_pruned_at_the_next_sign_in() -> None:
    clock = Clock()
    google = signin(50, clock)
    for i in range(50):
        sign_in(google, clock, f"person{i}@example.com")
    clock.now += SESSION_TTL_S + 1
    sign_in(google, clock, "person0@example.com")
    assert len(google._sessions) == 1


def test_the_store_never_grows_past_its_ceiling_and_says_so_once(monkeypatch, caplog) -> None:
    monkeypatch.setattr(google_signin, "MAX_SESSIONS_TOTAL", 40)
    caplog.set_level(logging.WARNING, logger="agentogami.hosts.google_signin")
    clock = Clock()
    google = signin(100, clock)
    tokens = [sign_in(google, clock, f"person{i}@example.com") for i in range(100)]
    assert len(google._sessions) == 40
    assert all(alive(google, token) for token in tokens[-40:]) and not any(alive(google, token) for token in tokens[:-40])
    warned = [r.getMessage() for r in caplog.records if "sessions" in r.getMessage() and "ceiling" in r.getMessage()]
    assert len(warned) == 1, warned
    assert not any("@" in line for line in warned), "the log names no address"


@pytest.mark.parametrize("people", [1, 3])
def test_a_person_removed_or_signed_out_still_loses_every_session(people) -> None:
    clock = Clock()
    google = signin(people, clock)
    tokens = [sign_in(google, clock, "person0@example.com") for _ in range(3)]
    google.drop_sessions_of("person0@example.com")
    assert not any(alive(google, token) for token in tokens)


def test_a_clock_that_steps_back_never_trims_the_new_session() -> None:
    """Review of #44, B2: the person's oldest session is the first one made (insertion order), not the one whose expiry is
    soonest. If the wall clock steps back (an NTP correction), the new session has the earliest expiry; trimming by expiry ended
    it and handed the person a dead cookie."""
    clock = Clock()
    google = signin(1, clock)
    clock.now += 10_000
    held = [sign_in(google, clock, "person0@example.com") for _ in range(MAX_SESSIONS_PER_PERSON)]
    clock.now -= 5_000   # the clock steps back
    new = sign_in(google, clock, "person0@example.com")
    assert alive(google, new), "the session just handed out must work"
    assert not alive(google, held[0]) and all(alive(google, token) for token in held[1:])
    assert sum(item.email == "person0@example.com" for item in google._sessions.values()) == MAX_SESSIONS_PER_PERSON


def test_a_clock_that_steps_back_at_the_ceiling_never_trims_the_new_session(monkeypatch) -> None:
    monkeypatch.setattr(google_signin, "MAX_SESSIONS_TOTAL", 5)
    clock = Clock()
    google = signin(6, clock)
    clock.now += 10_000
    first = [sign_in(google, clock, f"person{i}@example.com") for i in range(5)]
    clock.now -= 5_000
    new = sign_in(google, clock, "person5@example.com")
    assert alive(google, new) and not alive(google, first[0]) and all(alive(google, token) for token in first[1:])
