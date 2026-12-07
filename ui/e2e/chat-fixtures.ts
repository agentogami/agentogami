import type { Page, Route } from '@playwright/test';

// a mocked public channel (hosts/delivery_widget.py `/widget/v1`) for the chat page and widget specs. The run's progress stream can be held
// open and released by the test (the page is then in its pending state for as long as the test wants), the saved result is whatever the test
// sets, and every call the page makes is recorded.
export type Source = { title: string; url: string | null };
export type Result = { state: 'working' | 'waiting' | 'done' | 'failed'; answer: string; citations: Source[];
  /** the run handed the visitor to a person (hosts/handoff_contacts.py `door_view`). */
  handoff?: { state: string; contact: string; notice?: string } };
export const baseConfig = { public_key: 'pk_fixture_0123456789ab', title: 'Shop helper', language: 'auto', direction: 'auto',
  signed_identity: false, max_input_chars: 4000, feedback: false, starters: null as string[] | null };

export const activity = (step: string, state: 'started' | 'done') => `event: activity\ndata: ${JSON.stringify({ step, state })}\n\n`;
export const refresh = 'event: refresh\ndata: {}\n\n';
/** the three frames of the answer preview. A frame may carry other fields; the page reads none of them. */
export const answer = (text: string, extra: Record<string, unknown> = {}) => `event: answer\ndata: ${JSON.stringify({ text, ...extra })}\n\n`;
export const retract = 'event: retract\ndata: {}\n\n';
export const source = (title: string, extra: Record<string, unknown> = {}) => `event: source\ndata: ${JSON.stringify({ title, ...extra })}\n\n`;

/** a progress stream the test writes to while the page reads it (the mock above sends a body in one piece). Call it before
 * `page.goto`: it replaces the page's `fetch` of a run's `/events` with a stream the test pushes frames into; every other call goes on
 * to the mocked host. Each new run's stream replaces the last one. */
export async function liveStream(page: Page) {
  await page.addInitScript(() => {
    const real = window.fetch.bind(window);
    const held = window as unknown as { __stream?: { push(text: string): void; end(): void } };
    window.fetch = (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(input instanceof Request ? input.url : String(input), location.href);
      if (!/\/runs\/[^/]+\/events$/.test(url.pathname)) return real(input, init);
      const encoder = new TextEncoder();
      let controller!: ReadableStreamDefaultController<Uint8Array>;
      const body = new ReadableStream<Uint8Array>({ start(made) { controller = made; } });
      held.__stream = { push: text => controller.enqueue(encoder.encode(text)), end: () => controller.close() };
      init?.signal?.addEventListener('abort', () => { try { controller.error(new DOMException('aborted', 'AbortError')); } catch { /* closed */ } });
      return Promise.resolve(new Response(body, { status: 200, headers: { 'content-type': 'text/event-stream' } }));
    };
  });
  return {
    /** Waits for the page to open the run's stream, then writes the frames to it. */
    async push(frames: string) {
      await page.waitForFunction(() => !!(window as unknown as { __stream?: unknown }).__stream);
      await page.evaluate(([text]) => (window as unknown as { __stream: { push(text: string): void } }).__stream.push(text), [frames]);
    },
    async end() { await page.evaluate(() => (window as unknown as { __stream?: { end(): void } }).__stream?.end()); },
    /** Forget the last run's stream, so the next `push` waits for the next run's. */
    reset: () => page.evaluate(() => { delete (window as unknown as { __stream?: unknown }).__stream; }),
  };
}

export type Controller = {
  sent: { input: string; conversation_id?: string; request_key: string }[];
  cancelled: string[];
  requests: string[];
  result: Result;
  /** The body of every run's progress stream; with `hold` it is sent only after `release`. */
  events: string;
  hold: boolean;
  cancelStatus: number | 'abort';
  release(body?: string): void;
  /** #129: while true, a `/messages` call is recorded at once (the host has the question) but answered only after `releaseSend`. */
  holdSend: boolean;
  releaseSend(): void;
  /** The runs the host started: like the real host, a request key it has seen is answered with its first run, not a new one. */
  runs: string[];
  /** the contacts the page sent for a run's hand-off, and the status the host answers them with. */
  contacts: Record<string, unknown>[];
  contactStatus: number;
};

export async function mockHost(page: Page, init: { config?: Partial<typeof baseConfig>; result?: Partial<Result>; events?: string; hold?: boolean;
  cancelStatus?: number | 'abort'; corsOrigin?: string; refuseCors?: boolean; holdSend?: boolean } = {}): Promise<Controller> {
  const waiting: (() => void)[] = [];
  const sendWaiting: (() => void)[] = [];
  const byKey = new Map<string, string>();
  const host: Controller = {
    sent: [], cancelled: [], requests: [], runs: [], contacts: [], contactStatus: 201, holdSend: init.holdSend ?? false,
    releaseSend() { host.holdSend = false; for (const wake of sendWaiting.splice(0)) wake(); },
    result: { state: 'done', answer: 'The plan costs **10** a month.', citations: [], ...init.result },
    events: init.events ?? refresh, hold: init.hold ?? false, cancelStatus: init.cancelStatus ?? 202,
    release(body) { if (body !== undefined) host.events = body; host.hold = false; for (const wake of waiting.splice(0)) wake(); },
  };
  const config = { ...baseConfig, ...init.config };
  const cors: Record<string, string> = init.corsOrigin ? { 'Access-Control-Allow-Origin': init.corsOrigin, Vary: 'Origin' } : {};
  const answer = (route: Route, status: number, json: unknown) => route.fulfill({ status, json, headers: cors });
  await page.route('**/widget/v1/**', async route => {
    const request = route.request();
    // A site that is not allowed: the host's reply carries no CORS headers, so the browser fails the page's own read (a cors-mode request
    // carries an Origin header), while a no-cors request (none) still reaches the host and gets an opaque reply. Playwright does not enforce CORS on a fulfilled response, so this plays it.
    if (init.refuseCors && (await request.allHeaders()).origin !== undefined) return route.abort('failed');
    if (request.method() === 'OPTIONS') {
      return route.fulfill({ status: 204, headers: { ...cors, 'Access-Control-Allow-Methods': 'GET, POST, OPTIONS',
        'Access-Control-Allow-Headers': 'authorization, content-type' } });
    }
    const path = new URL(request.url()).pathname.replace(/^.*\/widget\/v1/, '');
    host.requests.push(`${request.method()} ${path}`);
    if (path === '/config') return answer(route, 200, config);
    if (path === '/session') return answer(route, 201, { token: 'wst1.fixture.token', expires_at: Math.floor(Date.now() / 1000) + 3600, identified: false });
    if (path === '/messages') {
      const body = request.postDataJSON() as Controller['sent'][number];
      host.sent.push(body);
      let runId = byKey.get(body.request_key);
      if (runId === undefined) { runId = `run_${host.sent.length}`; byKey.set(body.request_key, runId); host.runs.push(runId); }
      if (host.holdSend) await new Promise<void>(wake => sendWaiting.push(wake));
      // A page that reloaded while this call was held has gone: its answer has nowhere to go.
      return answer(route, 202, { run_id: runId, conversation_id: body.conversation_id ?? 'a'.repeat(24) }).catch(() => undefined);
    }
    const run = /^\/runs\/(run_\d+)(\/events|\/cancel|\/contact)?$/.exec(path);
    if (run?.[2] === '/contact') {
      host.contacts.push(request.postDataJSON() as Record<string, unknown>);
      if (host.contactStatus === 201 && host.result.handoff) host.result = { ...host.result, handoff: { ...host.result.handoff, contact: 'given' } };
      return answer(route, host.contactStatus, host.contactStatus === 201 ? { stored: true } : { code: 'invalid_contact' });
    }
    if (run?.[2] === '/cancel') {
      host.cancelled.push(run[1]);
      if (host.cancelStatus === 'abort') return route.abort();
      return answer(route, host.cancelStatus, host.cancelStatus === 202 ? { run_id: run[1] } : { detail: 'Not Found' });
    }
    if (run?.[2] === '/events') {
      if (host.hold) await new Promise<void>(wake => waiting.push(wake));
      return route.fulfill({ contentType: 'text/event-stream', body: host.events, headers: cors });
    }
    if (run) return answer(route, 200, { run_id: run[1], ...host.result });
    return answer(route, 404, { detail: 'Not Found' });
  });
  return host;
}
