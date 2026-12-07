"""What a visitor may type as their hand-off contact (`handoff_contacts.ContactBody`). No database.

The name is shown to staff on the hand-off card, so it must read as what it is: a character that changes how text is drawn
without being seen (a bidi override such as U+202E, a zero-width space, a control character) is refused (review C1-7). The
Persian half-space (ZWNJ, U+200C) is part of how Persian names are written and stays allowed."""
import pytest

from agentogami.hosts.handoff_contacts import ContactBody


@pytest.mark.parametrize("name", ["Sara‮evil.exe", "Sa​ra", "⁦Sara⁩", "Sara‏", "Sa﻿ra", "Sa\u0007ra",
                                  "Sara Bcc", "Sa­ra"])
def test_a_name_that_draws_differently_from_what_it_holds_is_refused(name):
    with pytest.raises(ValueError):
        ContactBody(email="sara@example.com", name=name)


def test_a_persian_name_with_its_half_space_and_a_plain_name_are_kept():
    assert ContactBody(email="sara@example.com", name="محمد‌رضا").name == "محمد‌رضا"
    assert ContactBody(phone="+491701234567", name="  Sara   K. ").name == "Sara K."
