"""05.59 page choice: the plan of the brain's own `propose_pages` call, as the card the client ticks on.

The card shows exactly what the brain was told: the latest successful `propose_pages` result of the conversation, grouped by the
overview's rule, with the brain's `suggest_pages` choice (only URLs that are in that plan) as the pre-ticked pages. These tests
are the pure rules over the saved conversation; `test_page_choice_native.py` drives the real kernel, spill and routes.
"""
import json

import pytest
from pydantic_ai.messages import ModelRequest, ModelResponse, RetryPromptPart, TextPart, ToolCallPart, ToolReturnPart, UserPromptPart

from agentogami.hosts import brain_page_choice as pc
from agentogami.kernel.dispatch.spill import persisted_block

SITE = "https://cafe.example"
OK = json.dumps({"ok": True, "suggested": 1})
REFUSED = json.dumps({"ok": False, "error": "not in the plan"})
PER_PAGE = {"tokens": 1000, "amount": 3, "currency": "USD", "estimated": True}


def page(path, noise=(), suggested=False):
    return {"url": SITE + path, "noise": list(noise), "suggested": suggested, "estimate": PER_PAGE}


def plan(*pages, source="sitemap", note="", truncated=False):
    return {"overview": ["Site: " + SITE], "pages": list(pages), "tree": {"children": {}}, "source": source, "note": note,
            "truncated": truncated, "untrusted": True, "estimate": {**PER_PAGE, "tokens": 0, "amount": 0}}


def call(name, args, call_id):
    return ModelResponse(parts=[ToolCallPart(tool_name=name, args=args, tool_call_id=call_id)])


def back(name, content, call_id):
    return ModelRequest(parts=[ToolReturnPart(tool_name=name, content=content, tool_call_id=call_id)])


def retry(name, call_id):
    return ModelRequest(parts=[RetryPromptPart(content="bad", tool_name=name, tool_call_id=call_id)])


def said(text):
    return ModelResponse(parts=[TextPart(content=text)])


def conversation(*messages, run="run_a"):
    return [(run, index, message) for index, message in enumerate(messages)]


def test_the_card_is_the_latest_successful_propose_pages_call_of_the_conversation():
    old, new = plan(page("/old")), plan(page("/new"), page("/blog/a"))
    rows = [("run_a", 0, call("propose_pages", {"url": SITE}, "c1")), ("run_a", 1, back("propose_pages", json.dumps(old), "c1")),
            ("run_b", 0, call("propose_pages", {"url": SITE}, "c2")), ("run_b", 1, back("propose_pages", json.dumps(new), "c2")),
            # a later call the SDK sent back for a retry, one that never got a return, and a look-alike tool name
            ("run_b", 2, call("propose_pages", {"url": SITE}, "c3")), ("run_b", 3, retry("propose_pages", "c3")),
            ("run_b", 4, call("propose_pages", {"url": SITE}, "c4")),
            ("run_b", 5, call("propose_pages_elsewhere", {"url": SITE}, "c5")), ("run_b", 6, back("propose_pages_elsewhere", json.dumps(old), "c5")),
            # a LATER read that failed (dispatch's failed_read answer) must not hide the plan the client is already choosing from
            ("run_c", 0, call("propose_pages", {"url": "not a url"}, "c6")),
            ("run_c", 1, back("propose_pages", json.dumps({"error": "ValueError: bad url"}), "c6"))]
    found = pc.latest_plan_call(rows)
    assert (found.run_id, found.call_id) == ("run_b", "c2") and json.loads(found.content) == new
    assert [(c.run_id, c.call_id) for c in pc.plan_calls(rows)] == [("run_b", "c2"), ("run_a", "c1")], "newest first, failed reads left out"
    assert pc.latest_plan_call(conversation(said("hello"))) is None
    assert pc.latest_plan_call(conversation(call("propose_pages", {"url": SITE}, "x"), retry("propose_pages", "x"))) is None


def test_a_spilled_result_is_found_by_the_reference_of_its_own_persisted_block_and_json_text_is_never_taken_for_one():
    body = json.dumps(plan(*[page(f"/blog/post-{n}") for n in range(400)]))
    ref, sha = "a" * 32, "b" * 64
    block = persisted_block(body, ref, sha)
    assert pc.persisted_reference(block) == (ref, sha)
    # A result that is JSON text is the plan itself, even when a page address carries the block's words.
    forged = json.dumps(plan(page("/x?<persisted-output>Full output saved to: artifact " + "c" * 32)))
    assert pc.persisted_reference(forged) is None
    assert pc.persisted_reference("Truncated result … [Truncated: tool response was 90,000 chars.]") is None


def test_the_card_groups_like_the_overview_and_carries_the_estimate_and_where_the_list_came_from():
    entries = plan(page("/"), page("/contact"), page("/blog/a", ["tags"]), page("/blog/b"), page("/tools/x"),
                   source="links", note="The site has no sitemap.", truncated=True)
    view = pc.page_choice_view(entries, "run_a", "c1", brain_urls=None)
    assert [(s["route"], s["total"]) for s in view["sections"]] == [("/", 2), ("/blog", 2), ("/tools", 1)]
    assert view["total"] == 5 and view["host"] == "cafe.example" and view["site"] == SITE
    assert (view["source"], view["note"], view["truncated"]) == ("links", "The site has no sitemap.", True)
    assert view["per_page"] == PER_PAGE and (view["run_id"], view["call_id"]) == ("run_a", "c1")
    blog = view["sections"][1]["pages"][0]
    assert blog["noise"] == ["tags"] and blog["path"] == "/blog/a"


def test_the_brains_pick_is_only_what_it_suggested_from_this_plan_and_falls_back_to_the_plans_own_flags():
    entries = plan(page("/a", suggested=True), page("/b"), page("/c"))
    flagged = pc.page_choice_view(entries, "r", "c", brain_urls=None)
    assert [p["suggested"] for s in flagged["sections"] for p in s["pages"]] == [True, False, False] and flagged["brain_pick"] == 1
    # a suggest_pages call replaces the flags; an address that is not in the plan is dropped, never added
    picked = pc.page_choice_view(entries, "r", "c", brain_urls=[SITE + "/b", SITE + "/c", "https://evil.example/x", SITE + "/zzz"])
    assert [p["url"] for s in picked["sections"] for p in s["pages"] if p["suggested"]] == [SITE + "/b", SITE + "/c"]
    assert picked["brain_pick"] == 2 and picked["total"] == 3
    # a suggestion that names nothing in the plan is an empty pick (the client starts with nothing ticked), not the plan's flags
    nothing = pc.page_choice_view(entries, "r", "c", brain_urls=["https://evil.example/x"])
    assert nothing["brain_pick"] == 0 and not any(p["suggested"] for s in nothing["sections"] for p in s["pages"])


def test_the_suggestion_is_the_last_successful_suggest_pages_call_after_the_plan_in_the_same_run():
    rows = [("r", 0, call("propose_pages", {"url": SITE}, "p")), ("r", 1, back("propose_pages", json.dumps(plan(page("/a"), page("/b"))), "p")),
            ("r", 2, call("suggest_pages", {"urls": [SITE + "/a"]}, "s1")), ("r", 3, back("suggest_pages", OK, "s1")),
            ("r", 4, call("suggest_pages", json.dumps({"urls": [SITE + "/b"]}), "s2")), ("r", 5, back("suggest_pages", OK, "s2")),
            ("r", 6, call("suggest_pages", {"urls": [SITE + "/a", SITE + "/b"]}, "s3")), ("r", 7, retry("suggest_pages", "s3")),
            # the tool refused this one (an address outside the plan): nothing was recorded, so nothing is pre-ticked from it
            ("r", 8, call("suggest_pages", {"urls": [SITE + "/a", "https://evil.example/x"]}, "s5")), ("r", 9, back("suggest_pages", REFUSED, "s5")),
            ("r", 10, call("suggest_pages", {"urls": [SITE + "/a"]}, "s4"))]            # never returned
    found = pc.latest_plan_call(rows)
    assert pc.brain_suggestion(rows, found) == [SITE + "/b"]
    earlier = [("r0", 0, call("suggest_pages", {"urls": [SITE + "/a"]}, "old")), ("r0", 1, back("suggest_pages", OK, "old"))] + rows[:2]
    assert pc.brain_suggestion(earlier, pc.latest_plan_call(earlier)) is None, "a suggestion made before the plan belongs to no plan"
    assert pc.brain_suggestion(rows[:2], pc.latest_plan_call(rows[:2])) is None


def test_a_pick_from_a_later_turn_reticks_the_same_card_and_names_the_turn_that_made_it():
    """owner bug 2026-11-29: the client answered the card in words ("everything except the blog") and the brain could not
    change the ticks, because only a suggestion in the plan's own run counted. A later turn's suggest_pages now re-ticks the same
    card (the same plan), and the pick says which turn made it, so the card follows that reply."""
    the_plan = plan(page("/a"), page("/b"), page("/blog/one"))
    rows = [("r1", 0, call("propose_pages", {"url": SITE}, "p")), ("r1", 1, back("propose_pages", json.dumps(the_plan), "p")),
            ("r1", 2, call("suggest_pages", {"urls": [SITE + "/a"]}, "s1")), ("r1", 3, back("suggest_pages", OK, "s1")),
            ("r2", 0, ModelRequest(parts=[UserPromptPart(content="everything except the blog")])),
            ("r2", 1, call("suggest_pages", {"urls": [SITE + "/a", SITE + "/b"]}, "s1")),     # a call id may repeat in another run
            ("r2", 2, back("suggest_pages", OK, "s1")), ("r2", 3, said("Done: 2 pages ticked, the blog left out."))]
    found = pc.latest_plan_call(rows)
    assert (found.run_id, found.call_id) == ("r1", "p"), "the card is still the one plan"
    assert pc.brain_pick(rows, found) == pc.Pick(urls=[SITE + "/a", SITE + "/b"], run_id="r2", call_id="s1")
    assert pc.brain_suggestion(rows, found) == [SITE + "/a", SITE + "/b"]
    # a later turn whose suggestion the tool refused, or that never returned, leaves the earlier pick standing
    refused = rows[:4] + [("r3", 0, call("suggest_pages", {"urls": [SITE + "/b"]}, "x")), ("r3", 1, back("suggest_pages", REFUSED, "x")),
                          ("r4", 0, call("suggest_pages", {"urls": [SITE + "/b"]}, "y"))]
    assert pc.brain_pick(refused, found) == pc.Pick(urls=[SITE + "/a"], run_id="r1", call_id="s1")
    # a new site map starts again: a pick made before it belongs to no plan
    newer = rows + [("r3", 0, call("propose_pages", {"url": SITE}, "p2")), ("r3", 1, back("propose_pages", json.dumps(the_plan), "p2"))]
    assert pc.brain_pick(newer, pc.latest_plan_call(newer)) is None


@pytest.mark.parametrize("bad", ["javascript:alert(1)", "data:text/html,<script>alert(1)</script>", "ftp://cafe.example/a",
                                 "file:///etc/passwd", "//evil.example/x", "vbscript:x"])
def test_an_address_that_is_not_http_or_https_never_reaches_the_card(bad):
    entries = plan(page("/ok"), {"url": bad, "noise": [], "suggested": True, "estimate": PER_PAGE})
    view = pc.page_choice_view(entries, "r", "c", brain_urls=[bad])
    urls = [p["url"] for s in view["sections"] for p in s["pages"]]
    assert urls == [SITE + "/ok"] and view["total"] == 1 and view["brain_pick"] == 0


def test_a_page_title_is_text_whatever_the_address_says():
    entries = plan(page("/blog/<img src=x onerror=alert(1)>"), page("/blog/%3Cscript%3Ealert(1)%3C%2Fscript%3E"))
    view = pc.page_choice_view(entries, "r", "c", brain_urls=None)
    titles = [p["title"] for s in view["sections"] for p in s["pages"]]
    assert titles == ["<img src=x onerror=alert(1)>", "<script>alert(1)</script>"]   # data for the card to show as text, never markup
    assert json.dumps(view)                                                              # and plain JSON all the way


def test_a_result_that_is_not_a_plan_gives_no_card():
    for content in ("not json", json.dumps([1, 2]), json.dumps({"pages": "no"}), json.dumps({"pages": [{"url": 3}]}), json.dumps({"pages": []})):
        assert pc.page_choice_view_from_text(content, "r", "c", brain_urls=None) is None, content


def test_a_page_whose_address_carries_the_redaction_marker_is_left_off_the_card_and_the_pick():
    redacted = SITE + "/reset?token=[REDACTED]"
    entries = plan(page("/ok", suggested=True), {"url": redacted, "noise": [], "suggested": True, "estimate": PER_PAGE})
    view = pc.page_choice_view(entries, "r", "c", brain_urls=None)
    assert [p["url"] for s in view["sections"] for p in s["pages"]] == [SITE + "/ok"] and view["total"] == 1 and view["brain_pick"] == 1
    picked = pc.page_choice_view(entries, "r", "c", brain_urls=[redacted, SITE + "/ok"])
    assert picked["brain_pick"] == 1 and redacted not in json.dumps(picked)


def test_the_run_memory_for_suggest_pages_skips_addresses_the_card_would_refuse_and_stays_bounded():
    from agentogami.capabilities.knowledge.ingest import MAX_REMEMBERED_PLANS, PageDiscovery
    discovery = PageDiscovery(None, tokens_per_page=1, price_per_million=1, currency="USD")
    discovery.remember("run-1", [SITE + "/ok", SITE + "/" + "x" * 3000])
    assert discovery.recall("run-1") == frozenset({SITE + "/ok"})
    for n in range(MAX_REMEMBERED_PLANS):
        discovery.remember(f"later-{n}", [SITE + "/a"])
    assert discovery.recall("run-1") is None and discovery.recall("later-0") is not None
