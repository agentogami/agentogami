// Hand-written (not generated): the SDK against a recording fetch. Run with `node --test test/client.test.ts` (Node 22.18+ strips the
// types itself); `tests/hosts/test_delivery_sdk.py` runs it.
import assert from "node:assert/strict";
import { test } from "node:test";
import { Agentogami, AgentogamiError, sseFrames } from "../src/index.ts";

type Call = { url: string; init: RequestInit };
function recorder(reply: (call: Call) => Response) {
  const calls: Call[] = [];
  const fetch = async (url: string, init: RequestInit = {}) => {
    const call = { url, init };
    calls.push(call);
    return reply(call);
  };
  return { calls, fetch };
}
const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
const stream = (text: string) => new Response(text, { status: 200, headers: { "content-type": "text/event-stream" } });

test("startRun puts the session in the path, the token in the header and the body as JSON", async () => {
  const { calls, fetch } = recorder(() => json({ run_id: "run_1" }, 202));
  const agent = new Agentogami({ baseUrl: "https://agent.example.com/", token: "key-123", fetch });
  const started = await agent.startRun("a/b c", { input: "hi", request_key: "k1" });
  assert.deepEqual(started, { run_id: "run_1" });
  assert.equal(calls[0].url, "https://agent.example.com/api/sessions/a%2Fb%20c/runs");
  assert.equal(calls[0].init.method, "POST");
  assert.equal((calls[0].init.headers as Record<string, string>)["Authorization"], "Bearer key-123");
  assert.equal((calls[0].init.headers as Record<string, string>)["Content-Type"], "application/json");
  assert.deepEqual(JSON.parse(calls[0].init.body as string), { input: "hi", request_key: "k1" });
});

test("public operations send no token", async () => {
  const { calls, fetch } = recorder(() => json({ status: "ok" }));
  const agent = new Agentogami({ baseUrl: "https://agent.example.com", token: "key-123", fetch });
  await agent.getHealth();
  await agent.getWidgetConfig();
  for (const call of calls) assert.equal((call.init.headers as Record<string, string>)["Authorization"], undefined);
});

test("a refusal is an AgentogamiError with the status and the body", async () => {
  const { fetch } = recorder(() => json({ error: { message: "Invalid API key" } }, 401));
  const agent = new Agentogami({ baseUrl: "https://agent.example.com", fetch });
  await assert.rejects(agent.listModels(), (error: unknown) =>
    error instanceof AgentogamiError && error.status === 401 && JSON.stringify(error.body).includes("Invalid API key"));
});

test("chat completions: one call always asks for no stream, the other always for a stream", async () => {
  const chunks =
    'data: {"id":"c","object":"chat.completion.chunk","created":1,"model":"m","choices":[{"index":0,"delta":{"content":"Hel"},"finish_reason":null}]}\n\n' +
    'data: {"id":"c","object":"chat.completion.chunk","created":1,"model":"m","choices":[{"index":0,"delta":{"content":"lo"},"finish_reason":null}]}\n\n' +
    "data: [DONE]\n\n";
  const { calls, fetch } = recorder(call => JSON.parse(call.init.body as string).stream ? stream(chunks) : json({
    id: "c", object: "chat.completion", created: 1, model: "m",
    choices: [{ index: 0, message: { role: "assistant", content: "Hello" }, finish_reason: "stop" }] }));
  const agent = new Agentogami({ baseUrl: "https://agent.example.com", token: "key", fetch });
  const whole = await agent.createChatCompletion({ messages: [{ role: "user", content: "hi" }], stream: true });
  assert.equal(whole.choices[0].message.content, "Hello");
  assert.equal(JSON.parse(calls[0].init.body as string).stream, false);
  let text = "";
  for await (const chunk of agent.streamChatCompletion({ messages: [{ role: "user", content: "hi" }] })) text += chunk.choices[0].delta.content ?? "";
  assert.equal(text, "Hello");
  assert.equal(JSON.parse(calls[1].init.body as string).stream, true);
});

test("chat completions keep a conversation: `session` sets X-Agentogami-Session and `idempotencyKey` sets Idempotency-Key", async () => {
  const done = 'data: {"id":"c","object":"chat.completion.chunk","created":1,"model":"m","choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n';
  const { calls, fetch } = recorder(call => JSON.parse(call.init.body as string).stream ? stream(done) : json({
    id: "c", object: "chat.completion", created: 1, model: "m",
    choices: [{ index: 0, message: { role: "assistant", content: "ok" }, finish_reason: "stop" }] }));
  const agent = new Agentogami({ baseUrl: "https://agent.example.com", token: "key", fetch });
  const messages = [{ role: "user" as const, content: "and my second question" }];
  await agent.createChatCompletion({ messages }, { session: "customer-42", idempotencyKey: "turn-2" });
  for await (const _ of agent.streamChatCompletion({ messages }, { session: "customer-42" })) { /* drain */ }
  await agent.createChatCompletion({ messages });
  const headers = calls.map(call => call.init.headers as Record<string, string>);
  assert.equal(headers[0]["X-Agentogami-Session"], "customer-42");
  assert.equal(headers[0]["Idempotency-Key"], "turn-2");
  assert.equal(headers[0]["Authorization"], "Bearer key");
  assert.equal(headers[1]["X-Agentogami-Session"], "customer-42");
  assert.equal(headers[1]["Idempotency-Key"], undefined);
  assert.equal(headers[2]["X-Agentogami-Session"], undefined, "no session given, no header: the host names the conversation itself");
  assert.equal(headers[2]["Idempotency-Key"], undefined);
});

test("a run's event stream yields its frames and skips comments", async () => {
  const body = ": open\n\nretry: 1000\n\nid: 1\nevent: run.admitted\ndata: {\"seq\":1}\n\n: keepalive\n\nevent: delta\ndata: {\"kind\":\"text\"}\n\n: stream closed\n\n";
  const { calls, fetch } = recorder(() => stream(body));
  const agent = new Agentogami({ baseUrl: "https://agent.example.com", token: "key", fetch });
  const frames = [];
  for await (const frame of agent.streamRunEvents("run_1")) frames.push(frame);
  assert.deepEqual(frames.map(frame => frame.event), ["run.admitted", "delta"]);
  assert.equal(frames[0].id, "1");
  assert.equal(calls[0].url, "https://agent.example.com/api/runs/run_1/events");
  const direct = [];
  for await (const frame of sseFrames(stream("event: a\ndata: x\ndata: y\n\n"))) direct.push(frame);
  assert.equal(direct[0].data, "x\ny");
});

test("the widget calls use the widget paths", async () => {
  const { calls, fetch } = recorder(() => json({ token: "t", expires_at: 1, identified: false }, 201));
  const agent = new Agentogami({ baseUrl: "https://agent.example.com", fetch });
  await agent.createWidgetSession({ public_key: "pk_test_0123456789abcdef" });
  assert.equal(calls[0].url, "https://agent.example.com/widget/v1/session");
});

test("listConversations sends only the filters it is given, in the query; getConversation puts the session in the path", async () => {
  const { calls, fetch } = recorder(() => json({ items: [], next_cursor: null }));
  const agent = new Agentogami({ baseUrl: "https://agent.example.com", token: "staff-key", fetch });
  await agent.listConversations();
  await agent.listConversations({ feedback: "down", from: "2026-10-20", q: "100% sure", limit: 5 });
  await agent.getConversation("widget:abc:def");
  assert.equal(calls[0].url, "https://agent.example.com/api/conversations");
  assert.equal(calls[1].url, "https://agent.example.com/api/conversations?feedback=down&from=2026-10-20&q=100%25%20sure&limit=5");
  assert.equal(calls[2].url, "https://agent.example.com/api/conversations/widget%3Aabc%3Adef");
  for (const call of calls) assert.equal((call.init.headers as Record<string, string>)["Authorization"], "Bearer staff-key");
});
