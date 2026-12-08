# TypeScript SDK

Generated from the delivery surface's OpenAPI document (`openapi.json`, served by the host at `/api/openapi.json` when
`docs: true` is set in `deploy/<env>.delivery.yaml`). Do not edit `src/` by hand: `python scripts/gen_ts_sdk.py`
rewrites it, and the test suite fails when it is out of date.

```ts
import { Agentogami } from "./src/index.ts";

const agent = new Agentogami({ baseUrl: "https://agent.example.com", token: process.env.AGENT_TOKEN });
const { run_id } = await agent.startRun("my-session", { input: "Where is my order?", request_key: crypto.randomUUID() });
const run = await agent.getRun(run_id);

// The OpenAI-compatible endpoint, streamed, in one conversation that the next message continues:
for await (const chunk of agent.streamChatCompletion({ messages: [{ role: "user", content: "Hello" }] }, { session: "customer-42" })) {
  process.stdout.write(chunk.choices[0]?.delta.content ?? "");
}
```

**Keeping a conversation.** Pass the same `session` (sent as `X-Agentogami-Session`) with every message of one conversation, and
the agent answers each message knowing the ones before it. A new key always starts new conversations, because the key is part
of every conversation's name.

The token is a key of the deployment's token table. For an `internal` agent only a client-staff key is served.

**A key shared by several end users** (a chat front end with one server key) must send `user` in the chat completion body
(or the `X-Agentogami-Session` header) with each end user's id. The key is the principal, and the conversation is named by
the key plus `user`: without it, two people who open with the same words share one conversation. The
sources import with `.ts` extensions: use a bundler, or compile with TypeScript 5.7+ and `rewriteRelativeImportExtensions`.
