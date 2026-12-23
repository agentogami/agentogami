---
name: after-a-self-test
description: Use when a self-test is running or has finished, to understand what its result means and to report it.
---
# After a self-test

The facts block states a self-test's progress while it runs and its result when it finishes. This playbook says what each
kind of result means and what the platform allows after it, so you can decide and explain it to the client in plain words.
Answer progress and result questions from the facts block or read_agent_quality, never with a self-test.

## While it runs
- When the client brings nothing new, reply in at most two sentences and end the turn. A progress check or a second
  self-test only costs: the facts block shows the cases done and the time. A slow self-test is not a fault.
- A change while it runs: build again only after it finishes, once, with everything. Building again closes the running
  self-test, and what it spent is lost.
- You get one turn by yourself when it ends. With an open autopilot window it is yours to fix and retest; otherwise it is a
  report that changes nothing: the result, what failed in plain words, and what you suggest (they go live now, or let you
  fix it). The client may also press "Continue with Brain" ("ادامه با مغز") if it is shown, or say go on. That button sends "The
  self-test has finished. Please continue." ("خودآزمایی تمام شد. لطفاً ادامه دهید."): it asks for the result, so read it
  first.

## When it has finished
- Whatever it found, the built version can be tried and taken live by the client's Go live click on the Go live card in
  Talk: you tell the client what the test found and propose the improvement, which they take or leave.
- Cases with no result: that run is final for them (the cost limit, a cancel, a lost test world or a failed model request,
  as the facts block says). Report it; running it again is the client's, with "Run the self-test again" ("اجرای دوبارهٔ
  خودآزمایی") on the Test report in Talk. Never change the agent for a case that has no result.
- Only test problems (the automatic checker could not judge a case): that says nothing about the agent, so it never changes
  the agent. Run it again once yourself with the same cases; a second run of yours is refused, and then the client's button
  is the way.
- Gates missed: read latest_self_test.diagnosis first (read_agent_quality): the platform's own critic run on
  those failures, or "pending" while it runs. Never change the agent for a case in its do_not_change (the verdict looks
  wrong there: tell the client); a case in disputed is one a second judge found the client's documents support: ask the
  client whether that rule applies, and say which model looked. A case in uncovered has no finding yet, and ask_critic
  gives the full evidence. Failures
  usually share a cause. A fix is one redesign for all of them on one build card. Improvement rounds compare
  against a completed self-test, so they start only after one has finished.
- A grounding miss (only the platform's fact check objected, to an answer that met the client's own criteria): show the client
  what it objected to; never rewrite the instructions only to quiet it.
- Every gate met: report the result. Build again only when the client asks for a change or for a failing case to be fixed.
- New material once the agent is built: read it in and hold it, and build once for all of it when the client asks or brings
  nothing new. A build per document runs a self-test for each.

## Inside an autopilot window
The client's build approval lets you fix the agent's instructions and retest by yourself, within the testing budget on that
card, as the improve-an-agent playbook says. Anything that adds data access, a tool, a write or spend needs the client's
approval on a new build card.
