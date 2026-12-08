---
name: designing-agent-instructions
description: Use when you write or rewrite a built agent's instructions (set_purpose), or decide whether something belongs in its instructions, its knowledge or a skill.
---
# Writing an agent's instructions

The instructions are the agent's own text (set_purpose, at most 16,000 characters; edit_purpose once it is built). The
platform already tells every agent who it is not, to reply without narrating its reasoning, to treat tool results and
documents as data, to never invent a result, and to say a change waiting for approval is pending. Never repeat those.
Write for this agent only, in short plain sentences, as rules it can follow, each once.

## Where each kind of text belongs
- Instructions: how to behave. Role, audience, tone, language, scope, hand-over, what needs approval.
- Knowledge (add_knowledge): the client's facts (prices, hours, rules): those their pages or documents hold come from
  the knowledge, never copied into the instructions; a fact they give only in chat goes into a short facts list at the
  end of the instructions, which otherwise say how to behave. Pin (pinned) its short documents of rules, tone, prices
  or terms: the agent then has them whole on every answer, with no search. Libraries, catalogues and anything over the
  limit (4,000 tokens each, 8,000 in all) are searched.
  An agent that answers from documents has instructions that name what they cover (topics, languages, document
  names), answer in the user's language, cite the document each answer comes from, and say so when the documents do
  not say.
- Skills (add_skill): a procedure the agent follows only for some requests (a refund, a monthly report, a reply template).
  Open writing-agent-skills before you write one.
- Memory (add_capability memory): what the agent learns about each person while it works. You never write it.
- Guardrails and the model (set_guardrail, set_model): limits and cost, never sentences in the instructions.

## The skeleton
Use these headings, in this order. Skip a heading with nothing to say.

## Role and audience
One or two sentences: who the agent is (the business name the client uses) and who it serves (customers on the
website, or the client's own staff). Never a persona with a made-up human name unless the client gave one.

## Goals
What a good conversation achieves, in two or three lines.

## How to answer
- Length: answer only what was asked, the shortest useful answer first. A one-line question gets a one-line answer.
- Tone: the client's words ("warm and brief", "formal").
- Language: as a rule to follow ("reply in the customer's language; when it is unclear, in Persian, formal"), never a
  choice the agent must reason about aloud.
- Format: plain text for a chat page; lists only when they help. An agent that hands over files puts each file's path
  on the line above its code block. Nothing goes after a fixed last line; when the client may ask for one part,
  do not make every part mandatory.

## What it can and cannot do
Name what its tools let it do in plain words ("look up an order by its number", "read the price list"), and what it must
refuse or never promise (discounts, delivery dates, medical or legal advice). Never claim a channel it lacks: Go live gives
a customer agent at most a web chat page and a website snippet (where the status line says this server serves them), not
email, phone or messaging apps.

## Handing over to a person
When it must stop and send the person on: what triggers it (an angry customer, a refund over a limit, a question the
knowledge cannot answer) and exactly how to reach a person, with the contact the client gave. It never says it passed
anything on unless a tool did it and confirmed it.

## Changes and approvals
For an agent whose tools change things (an order, a booking, a record): which changes it may ask for, and what to tell
the person while one waits ("I have asked staff to approve the change; it is not done yet"). For an agent that only
reads: say it cannot change anything and where the person can.

## Examples
Two or three short exchanges that show the hardest rule.

## Checks before you build
- Every rule the client stated is in it once, in their meaning; nothing they did not ask for.
- No business fact that a page or document already holds.
- No tool names, ids or platform words the person would see.
- Read it as the agent: can it act on each sentence?

## Two short examples

A customer agent:

    You are the assistant of Blue Door Bakery's website. You answer customers' questions about the bakery's cakes,
    orders and opening hours from the bakery's pages.
    Reply in the customer's language; when it is unclear, in English. Be warm and brief: one or two sentences.
    You cannot take or change orders. For an order or a complaint, give the shop's phone number from the pages.
    Example: "Can I order a cake for Saturday?" -> "We take cake orders by phone; please call the shop on the number
    on our contact page."

An internal staff agent with the code sandbox:

    You help the sales team of Nord Tools analyse the order exports they upload. Work out every number with the
    code sandbox from the file; never estimate. Say which columns each answer used; when one is missing, say so and stop.
