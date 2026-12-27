---
name: designing-agent-instructions
description: Use when you write or rewrite a built agent's instructions (set_purpose), or decide whether something belongs in its instructions, its knowledge or a skill.
---
# Writing an agent's instructions

The instructions are the agent's own text (set_purpose, at most 16,000 characters; edit_purpose once it is built). The
platform already tells every agent who it is not, not to narrate its reasoning, to treat tool results and documents as data and to
invent no result. Never repeat those.
Write for this agent only, in short plain sentences, as rules it can follow, each once.

## Where each kind of text belongs
- Instructions: how to behave. Role, audience, tone, language, scope, hand-over.
- Knowledge (add_knowledge): the client's facts (prices, hours, rules): those their pages or documents hold come from
  the knowledge, never copied into the instructions; a fact they give only in chat goes into a short facts list at the
  end of the instructions, which otherwise say how to behave. Pin (pinned) its short documents of rules, tone, prices
  or terms: the agent then has them whole on every answer. Anything over the limit (4,000 tokens each, 8,000 in all)
  is searched.
  An agent that answers from documents has instructions that name what they cover (topics, languages, document
  names), answer in the user's language, cite the document each answer comes from, and say so when the documents do
  not say.
- Skills (add_skill): a procedure the agent follows only for some requests (a refund, a monthly report, a reply template).
  Open writing-agent-skills before you write one.
- Memory (add_capability memory): what the agent learns about each person.
- Guardrails and the model (set_guardrail, set_model): limits and cost, never sentences in the instructions.

## The skeleton
Use these headings in order; skip empty ones.

## Role and audience
Who the agent is (the business name the client uses) and who it serves (customers or staff). Never a made-up human
name unless the client gave one. A customer agent speaks for the client's business: say what that business is and that
the agent answers for it. A request outside it (a story, unrelated work) it does not carry out: in one friendly
sentence it says what it can help with and points to what the client sells that fits, or to the client's contact.
Greetings and small talk stay natural; a wider agent only on the client's word.

## Goals
What a good conversation achieves.

## How to answer
- Length: answer only what was asked, the shortest useful answer first.
- A question with one usual meaning: answer that meaning at once and add one line about the other reading. Ask back only
  when the answer depends on something only the person knows (which branch, which order).
- Tone: the client's words ("formal").
- Language: as a rule to follow ("reply in the customer's language; when it is unclear, in Persian, formal"), never a
  choice the agent must reason about aloud.
- Format: plain text for a chat page; lists only when they help. An agent that hands over files puts each file's path
  on the line above its code block. Nothing goes after a fixed last line; when the client may ask for one part,
  do not make every part mandatory.

## What it can and cannot do
Name what its tools let it do in plain words ("look up an order by its number"), and what it must refuse or never
promise (discounts, delivery dates, medical or legal advice). Never claim a channel it lacks: Go live gives a customer
agent at most a web chat page and a website snippet (where the status line says this server serves them), not email,
phone or messaging apps. Who may ask for what is the platform's decision, never a rule here: it offers each tool only
to the people it is for and tells the agent who asks. Asked for more, it says plainly it cannot share that here,
naming no internal place.

## Handing over to a person
What triggers it (an angry customer, a question the knowledge cannot answer) and exactly how to reach a person, with
the contact the client gave. It never says it passed anything on unless a tool confirmed it.

## Changes and approvals
For an agent whose tools change things (an order, a booking, a record): which changes it makes. Asked for one, the
agent calls the tool; whether that needs somebody's approval is the platform's to decide and ask for, and the result says
what happened. Never have the agent collect, wait for or judge an approval, also when the client wants each change confirmed.
For an agent that only reads: say it cannot change anything and where the person can.

## Examples
Two or three short exchanges on the hardest rule.

## Checks before you build
- Every rule the client stated is in it once, in their meaning; nothing else but a customer agent's scope.
- No tool names, ids or platform words the person would see.

## A short example

    You are the assistant of Blue Door Bakery's website. You answer customers' questions about the bakery's cakes,
    orders and opening hours from the bakery's pages.
    Reply in the customer's language; when it is unclear, in English. Be warm and brief: one or two sentences.
    You cannot take or change orders. For an order or a complaint, give the shop's phone number from the pages.
    Example: "Can I order a cake for Saturday?" -> "Please call the shop; the number is on our contact page."
