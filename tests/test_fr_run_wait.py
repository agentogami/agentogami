"""HE fix plan F6 (2026-10-05; pack b14 `51999a6618cdbbb2`, topics `stopping` R1 and
`concurrency_perf` R3, dial ``tool_drain_timeout_ms``): a run that outlasts the request's
wait is stopped, and a client can stop a run. With F1 step 1 (record only): the local
platform composes the usage ledger.

Found: on a wait timeout with no usage hook (local mode) the run went on unseen: the lane
was released, the answer was a 500 with an empty error, no ``run_finished`` was published,
a resend got a 500 (and a spurious second ``run_started``), and no route could stop a run.
The design assistant waited 600 s under its own 900 s wall clock, and "brain busy" was a 500.
A run that raised with no result published no ``run_finished`` either.

Now: on a wait timeout the host cancels the run's task (not the future, which would lose the
result) and waits a grace period (10 s, ``RUN_STOP_GRACE_S``) for its INTERRUPTED result; the
run then ends the normal way (usage, one ``run_finished``, the lane freed) and the answer is
504 "the run was stopped after N s; partial answer kept". A run still stopping after the grace
keeps its lane until it ends (the settle path, now with or without a usage hook). POST
``/v1/agents/{id}/cancel`` and ``/v1/workspaces/{id}/brain/cancel`` stop a run (202, or 409
when none runs). The brain waits ``BRAIN_RUN_WAIT_S`` (its 900 s wall clock plus two 60 s
calls); "brain busy" is a 409. A run that raises publishes ``run_finished`` with ``error``.

Attack-asserting: an overdue run never keeps running unseen, never frees its lane while it
runs, and never ends without one ``run_finished``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from clients.brain.test_asgi_brain import brain_api_db, brain_client

from clients.brain.test_asgi_brain import (
    assert_active_attempt_settles_once, assert_busy_and_cancel, assert_canonical_reopen, assert_deadline_stops_brain,
)

_REPO = Path(__file__).resolve().parent.parent














# --------------------------------------------------------------------------- #
# A client run that outlasts its wait
# --------------------------------------------------------------------------- #





# `test_the_client_wait_comes_from_config` (CLIENT_RUN_WAIT_S 3600, RUN_STOP_GRACE_S 10) retired in 05.74 with `agentogami/config.py`: the
# 3,600 s wait is the profile default `deadline_s`, pinned by
# tests/test_config_conformance.py::TestProfileDefaults::test_assist_defaults; the 10 s stop grace was a legacy-server constant (`ext.server`
# retired in 05.73; cancel and deadline stops are asserted below through the hosts routes).


# --------------------------------------------------------------------------- #
# Stopping a client run
# --------------------------------------------------------------------------- #







# --------------------------------------------------------------------------- #
# The design assistant
# --------------------------------------------------------------------------- #





@pytest.mark.postgres
def test_an_overdue_brain_turn_is_stopped(brain_api_db, brain_client, tmp_path) -> None:
    assert_deadline_stops_brain(brain_api_db, brain_client, tmp_path)


@pytest.mark.postgres
def test_a_brain_turn_still_stopping_keeps_its_lane(brain_api_db, brain_client, tmp_path) -> None:
    assert_active_attempt_settles_once(brain_api_db, brain_client, tmp_path)


@pytest.mark.postgres
def test_brain_busy_is_409_and_cancel_stops_the_turn(brain_api_db, brain_client, tmp_path) -> None:
    assert_busy_and_cancel(brain_api_db, brain_client, tmp_path)


# --------------------------------------------------------------------------- #
# F1 step 1: the local platform records usage
# --------------------------------------------------------------------------- #


@pytest.mark.postgres
def test_a_local_brain_turn_is_recorded(brain_api_db, brain_client, tmp_path, monkeypatch) -> None:
    assert_canonical_reopen(brain_api_db, brain_client, tmp_path, monkeypatch)
