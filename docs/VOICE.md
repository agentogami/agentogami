# Talk to your agent by voice

Who this is for: anyone who wants people to speak with a live agent, through a voice platform they already use · 6 minutes

A voice platform listens, decides when the caller has finished, and speaks. Your agent is what thinks in between. The two meet at the agent's [API](USE-YOUR-AGENT.md#3-the-api-openai-format): most voice platforms can take an OpenAI-format address in place of a built-in model, often under the name "custom LLM". The same governed agent answers, with its documents, tools, approvals, budgets and limits.

```
caller → speech to text → your agent → text to speech → caller
         (the platform)   (/v1, here)  (the platform)
```

## Connect it

You need a live customer agent and a key: in Studio, **Connect your software → Create key**.

| On the voice platform | Set it to |
|---|---|
| Address (base URL) | `https://<your-host>/agents/<agent-slug>/v1`. It ends in `/v1`; the platform adds `/chat/completions`. |
| API key | The key, as a secret of the platform. |
| Model | Any name. The agent answers as itself. |
| Header `X-Agentogami-Voice` | `on` |
| Header `X-Agentogami-Session` | The platform's id of the call, usually a variable. |
| Wait for an answer | 15 seconds or more. One platform we tried gave up after 4. |
| Spoken filler | On, after about 1.2 seconds: "One moment." |
| Early or speculative answers | Off |
| The platform's own tools | Off, also "end call" and "transfer" |

Why each of the last six matters:

- **The voice header** makes the answer leave sentence by sentence, as the next part explains.
- **The session header** keeps each call its own conversation. Without it, two callers who both open with "Hello" share one.
- **The wait.** An answer that searches your documents takes 3 to 5 seconds, and an answer with several tools takes longer.
- **The filler** covers the silence while the agent thinks or looks something up.
- **Speculative answers** ask the agent before the caller has finished and then ask again with more words. The agent is still writing the first answer, so the second request gets `409 session_busy`.
- **The platform's tools** arrive as `tools` in the request, which the agent refuses with `400`. Its tools are part of the agent.

Try it without a platform first. The words should arrive in several `data:` lines:

```bash
curl -N "https://<your-host>/agents/<agent-slug>/v1/chat/completions" \
  -H "Authorization: Bearer $AGENTOGAMI_API_KEY" \
  -H "Content-Type: application/json" \
  -H "X-Agentogami-Voice: on" -H "X-Agentogami-Session: call-1" \
  -d '{"model": "agent", "stream": true,
       "messages": [{"role": "user", "content": "When are you open, and do you deliver?"}]}'
```

**Say in the agent how it should talk.** The platform's own system prompt does not reach the agent. Tell the Brain instead, for example: "The answers are spoken on the phone. Use one or two short sentences, no lists, and no source names."

## What the voice header changes

- **Each sentence leaves when it is complete.** Without the header, an answer under 600 characters arrives in one piece at the end.
- **A short note before a tool runs is spoken**, such as "Let me check." Without the header it is held back.
- **Nothing is taken back,** because spoken words cannot be. If an answer is refused or stopped at a limit after its first words were spoken, the agent's fixed sentence follows them. The saved conversation holds the final answer.
- **What must never leave still does not:** a model's thinking text, and an answer in a fixed data format before it is checked.
- **An answer that takes too long** says "I need a little longer for this. Please ask me again in a moment." The run id is in `x_agentogami`, not in the words.

## How fast it is

Seconds after the request, on a small bakery agent with one short document and a small hosted model. Each number is the median of five answers. The model alone needs 1.3 seconds to its first word. Without the voice header, the first words come with the whole answer.

| Question | First words | Whole answer |
|---|---|---|
| Small talk | 1.6 | 1.6 |
| One fact, document always in view | 1.5 | 1.6 |
| Two facts, document always in view | 1.9 | 2.4 |
| A long answer, document always in view | 2.2 | 3.3 |
| One fact, document searched | 2.8 | 2.8 |
| Two facts, document searched | 4.9 | 5.0 |
| A long answer, document searched | 4.1 | 5.1 |

Speech to text, turn taking and text to speech come on top; they belong to the platform.

To make it faster:

- Keep a small document always in view of the agent instead of searched. That saves a whole model call.
- Choose a model that starts quickly. Its first word is most of the wait.
- Ask for short answers.

## What is not there yet

- **An agent told to cite says its sources aloud.** The names of the documents are in `x_agentogami.citations`, never added to the spoken words. But when the agent's own instructions say "cite the document", it says the name in its answer. Take that line out of an agent that speaks.
- **After an interruption, the first answer is still being written.** The platform closes the request when the caller speaks over the agent, and the agent finishes its answer. A new question in those seconds gets `409 session_busy`.
- **Phone numbers and speech.** Agentogami has none of its own: both come from the voice platform.
- **Tools of the voice platform**, such as transferring the call.
- **Many calls at once on one key.** On a hosted platform a key has 4 answers in flight and starts 30 a minute. Use more keys for more calls. See [Limits](USE-YOUR-AGENT.md#limits).
