import { test, after } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, writeFileSync, mkdirSync, rmSync } from 'node:fs';
import { resolve } from 'node:path';
import { pathToFileURL } from 'node:url';
import ts from 'typescript';

// Owner bug 2026-11-02: a failed turn's cause is chosen by the exact class name the host sends (run.failed `error`), so a brain
// that got stuck (`UnexpectedModelBehavior`) is never told to the person as "the AI service is unavailable".
// runWords.ts compiled with the repo's own TypeScript; its one runtime import (i18n's hasMessage) is stubbed.
const directory = resolve(import.meta.dirname, '../.cache/run-words');
mkdirSync(directory, { recursive: true });
const compiled = resolve(directory, 'runWords.mjs');
writeFileSync(compiled, ts.transpileModule(readFileSync(resolve(import.meta.dirname, '../src/components/runWords.ts'), 'utf8'), {
  compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ESNext },
}).outputText.replace("from '../i18n'", `from ${JSON.stringify('data:text/javascript,export const hasMessage = () => false;')}`));
after(() => rmSync(directory, { recursive: true }));
const { failureCause, failureNext, failureKind, qualityRunReason } = await import(pathToFileURL(compiled).href);
const en = JSON.parse(readFileSync(resolve(import.meta.dirname, '../src/i18n/messages/run.en.json'), 'utf8'));
const fa = JSON.parse(readFileSync(resolve(import.meta.dirname, '../src/i18n/messages/run.fa.json'), 'utf8'));
const say = messages => key => { assert.ok(key in messages, key); return messages[key]; };
// hosts/quality_evidence.py ROOM_LINES, byte for byte (tests/capabilities/test_quality_room_lines.py pins runWords.ts to them)
const ROOM_RETRY = "today's spending limit, which this case shares with the account's other runs, stopped it before it finished while its own allowance had room; the case runs once more when room frees";
const ROOM_INCOMPLETE = "today's spending limit, which this case shares with the account's other runs, stopped it again before it finished, so it was not graded; this is not a fault of the agent";
const JUDGE_ROOM_RETRY = "today's spending limit, shared with the account's other runs, stopped the check of this answer before its verdict; the check runs once more when room frees";
const JUDGE_ROOM_INCOMPLETE = "today's spending limit, shared with the account's other runs, stopped the check of this answer again before its verdict, so it was not graded; this is not a fault of the agent";
const DOWN = 'The AI service is unavailable or did not answer, so this turn could not finish.';

test('the gateway, provider and transport classes say the AI service did not answer', () => {
  for (const name of ['Transient', 'Fatal', 'GatewayError', 'ModelHTTPError', 'ModelAPIError', 'ReadTimeout', 'ConnectTimeout',
    'ConnectError', 'RemoteProtocolError', 'ConnectionError', 'TimeoutError', 'APIConnectionError', 'APITimeoutError', 'RateLimitError',
    'APIError']) {
    assert.equal(failureKind(name), 'service', name);
    assert.equal(failureCause(say(en), name), DOWN, name);
    assert.equal(failureNext(say(en), name), en['run.failed.next'], name);
  }
});

test('the attack: a model that misbehaved or a tool past its retries is never blamed on the AI service', () => {
  for (const name of ['UnexpectedModelBehavior', 'IncompleteToolCall', 'pending_calls']) {
    assert.equal(failureKind(name), 'stuck', name);
    assert.notEqual(failureCause(say(en), name), DOWN, name);
    assert.equal(failureCause(say(en), name), 'The AI got stuck on this step and stopped, so this turn could not finish.', name);
    assert.equal(failureNext(say(en), name), 'Try again, or say it differently. Your message is kept.', name);
    assert.equal(failureCause(say(fa), name), fa['run.failed.causeStuck'], name);
    assert.notEqual(failureCause(say(fa), name), fa['run.failed.causeModel'], name);
  }
});

test('issue 419: a stuck turn says the same words live (its class name) and after a reload (the saved turn_stuck code)', () => {
  const TURN_STUCK = 'turn_stuck';
  const STUCK = 'The AI got stuck on this step and stopped, so this turn could not finish.';
  for (const name of ['UnexpectedModelBehavior', 'IncompleteToolCall', 'pending_calls']) {
    const live = { kind: failureKind(name), cause: failureCause(say(en), name), next: failureNext(say(en), name) };
    // after a reload the page has only the saved result: no class name, the fixed code alone
    assert.equal(failureKind(null, TURN_STUCK), 'stuck', name);
    assert.equal(failureCause(say(en), null, TURN_STUCK), STUCK, name);
    assert.equal(failureNext(say(en), null, TURN_STUCK), live.next, name);
    assert.equal(failureCause(say(en), name, TURN_STUCK), live.cause, name);
    assert.notEqual(failureCause(say(en), null, TURN_STUCK), DOWN, name);
    assert.equal(failureCause(say(fa), null, TURN_STUCK), fa['run.failed.causeStuck']);
  }
});

test('names that only contain a service word are not the service (exact names, never a part of one)', () => {
  for (const name of ['ModelRetry', 'UsageLimitExceeded', 'ToolRetryError', 'ContentFilterError', 'ContextExhausted', 'RateCard',
    'ProviderConfigMissing', 'VolatileStateFailed', 'WorkspaceError', 'transient', 'readtimeout']) {
    assert.notEqual(failureKind(name), 'service', name);
  }
  assert.equal(failureCause(say(en), 'VolatileStateFailed'), en['run.failed.causeOther']);
  assert.equal(failureNext(say(en), 'VolatileStateFailed'), en['run.failed.next']);
});

test('a missing AI service key says the service is not set up, never "try again in a moment"', () => {
  assert.equal(failureKind('SecretUnavailable'), 'setup');
  assert.equal(failureCause(say(en), 'SecretUnavailable'), 'The AI service is not set up for this agent, so this turn could not finish.');
  assert.equal(failureNext(say(en), 'SecretUnavailable'), 'Try again; if it keeps failing, ask the person who runs this Studio. Your message is kept.');
  assert.equal(failureNext(say(fa), 'SecretUnavailable'), fa['run.failed.nextSetup']);
  assert.equal(failureCause(say(fa), 'SecretUnavailable'), fa['run.failed.causeSetup']);
  assert.notEqual(failureNext(say(en), 'SecretUnavailable'), en['run.failed.next']);
});

test('no class name at all keeps the general sentence', () => {
  assert.equal(failureKind(null), 'unknown');
  assert.equal(failureCause(say(en), null), en['run.failed.cause']);
  assert.equal(failureCause(say(fa), null), fa['run.failed.cause']);
});

// Owner bug 2026-11-04: a quality case whose run failed showed the host's line with the class name as its reason ("its run failed
// on the agent's side (UnexpectedModelBehavior); the case is incomplete and is not run again"). The Quality tab says it in words.
test("a quality case the agent got stuck on says its answer did not match the format, in English and Persian", () => {
  // the second failure's line (the first runs once more), and the line of reports made before 
  for (const line of ["its run failed on the agent's side (UnexpectedModelBehavior), also when run again; the case is incomplete",
    "its run failed on the agent's side (UnexpectedModelBehavior); the case is incomplete and is not run again"]) {
    assert.equal(qualityRunReason(say(en), line),
      "The agent's answer did not match the format this test needs, so the test could not be graded. It is not run again.", line);
    assert.equal(qualityRunReason(say(fa), line), fa['quality.runFailed.stuck'], line);
    assert.ok(!qualityRunReason(say(en), line).includes('UnexpectedModelBehavior'));
    assert.ok(!qualityRunReason(say(fa), line).includes('UnexpectedModelBehavior'));
  }
});

test('a quality case whose AI service did not answer, twice, says the service', () => {
  for (const line of ['its run failed twice (ModelHTTPError); the case is incomplete',
    'its model request failed in transport twice (ReadTimeout); the case is incomplete']) {
    assert.equal(qualityRunReason(say(en), line), en['quality.runFailed.service'], line);
    assert.equal(qualityRunReason(say(fa), line), fa['quality.runFailed.service'], line);
  }
  assert.equal(qualityRunReason(say(en), 'its run failed (ReadTimeout); the case runs once more'), en['quality.runFailed.retry']);
});

test('the attack: an unknown class, or text that is not a class name, gives the general line and never repeats the text', () => {
  const secret = 'sk-ant-' + 'a1B2c3D4e5F6g7H8i9J0k1L2m3';
  for (const name of ['SomethingNew', `/srv/app/agentogami/x.py ${secret}`, 'unknown', '']) {
    const line = `its run failed twice (${name}); the case is incomplete`;
    const said = qualityRunReason(say(en), line);
    assert.equal(said, en['quality.runFailed.other'], line);
    if (name) assert.ok(!said.includes(name), line);
  }
  const garbled = `its run failed on the agent's side (${secret} /etc/passwd); the case is incomplete and is not run again`;
  assert.equal(qualityRunReason(say(en), garbled), en['quality.runFailed.other']);
  assert.equal(qualityRunReason(say(fa), garbled), fa['quality.runFailed.other']);
});

// Production 2026-12-11: eight cases stopped by a spending limit were told to the client as cases the check could not decide.
test('a test stopped by a limit says a limit stopped it and that it was not graded, never that the check could not tell', () => {
  for (const messages of [en, fa]) {
    assert.equal(qualityRunReason(say(messages), 'run stopped before completing (limit_reached: budget)'), messages['quality.runStopped.budget']);
    assert.equal(qualityRunReason(say(messages), 'run stopped before completing (limit_reached: active_time)'), messages['quality.runStopped.limit']);
    assert.equal(qualityRunReason(say(messages), 'run stopped before completing (limit_reached)'), messages['quality.runStopped.limit']);
    assert.equal(qualityRunReason(say(messages), 'judge run ended limit_reached without a verdict'), messages['quality.runStopped.judge']);
    for (const line of [ROOM_RETRY, ROOM_INCOMPLETE, JUDGE_ROOM_RETRY, JUDGE_ROOM_INCOMPLETE]) {
      assert.equal(qualityRunReason(say(messages), line), messages['quality.runStopped.dayRoom'], line);
    }
  }
  // hosts/quality_evidence.py UNPAID_LINE: the account ran out of credits before the case ran
  const unpaid = 'the account could not pay for this run (out of credits), so the case did not run and was not graded; this is not a fault of the agent';
  for (const messages of [en, fa]) assert.equal(qualityRunReason(say(messages), unpaid), messages['quality.runStopped.unpaid']);
  assert.match(en['quality.runStopped.unpaid'], /out of credits/);
  assert.match(en['quality.runStopped.budget'], /spending limit/);
  assert.equal(qualityRunReason(say(en), 'run stopped before completing (waiting_approval)'), null, 'a pause has its own line');
});

test("a judge's reason or any other line is not a run failure", () => {
  assert.equal(qualityRunReason(say(en), 'The answer does not name the store hours.'), null);
  assert.equal(qualityRunReason(say(en), 'its run failed twice'), null);
});

//  (Issue #149): the provider refused the workspace's account or key (HTTP 401 or 403, run.failed `reason: provider_auth`).
// "Try again in a moment" was misleading: retrying never helps. Its own line, whatever class it came with, in both languages.
test('a refused account or key says so and never says to try again in a moment', () => {
  for (const name of ['Fatal', null]) {
    assert.equal(failureKind(name, 'provider_auth'), 'account', String(name));
    assert.equal(failureCause(say(en), name, 'provider_auth'),
      "The AI provider did not accept this workspace's account or key, so this turn could not finish.", String(name));
    assert.equal(failureNext(say(en), name, 'provider_auth'),
      "Retrying will not help until the workspace's administrator checks the AI provider account. Your message is kept.", String(name));
    assert.equal(failureCause(say(fa), name, 'provider_auth'), fa['run.failed.causeAccount']);
    assert.equal(failureNext(say(fa), name, 'provider_auth'), fa['run.failed.nextAccount']);
    assert.notEqual(failureNext(say(en), name, 'provider_auth'), en['run.failed.next']);
  }
});

// First install 2026-12-21: on a self-hosted server with no model key, the owner was sent to "the workspace's administrator", who is
// themself. The owner of a self-hosted server is told where the server's key goes: the `.env` variable and `docker compose up -d`,
// and, for the operator, Studio's Models and keys page. Anyone else (no server help) keeps the administrator line.
test('a refused key on a self-hosted server names the .env variable for its owner, and the Studio page for its operator', () => {
  const sayWith = messages => (key, vars = {}) => { assert.ok(key in messages, key);
    return messages[key].replace(/\{(\w+)\}/g, (_, name) => String(vars[name])); };
  for (const [messages, lang] of [[en, 'en'], [fa, 'fa']]) {
    const owner = failureNext(sayWith(messages), 'Fatal', 'provider_auth', { variables: ['OPENROUTER_API_KEY'], operator: false });
    assert.match(owner, /OPENROUTER_API_KEY/, lang);
    assert.match(owner, /\.env/, lang);
    assert.match(owner, /docker compose up -d/, lang);
    assert.notEqual(owner, messages['run.failed.nextAccount'], lang);
    const operator = failureNext(sayWith(messages), 'Fatal', 'provider_auth', { variables: ['OPENROUTER_API_KEY'], operator: true });
    assert.match(operator, /OPENROUTER_API_KEY/, lang);
    assert.notEqual(operator, owner, lang);
  }
  assert.match(failureNext(sayWith(en), 'Fatal', 'provider_auth', { variables: ['OPENROUTER_API_KEY'], operator: true }), /Models and keys/);
  // the attack: no server help (a builder, Cloud, an older host) or no variable to name keeps the administrator line
  for (const server of [null, undefined, { variables: [], operator: true }]) {
    assert.equal(failureNext(sayWith(en), 'Fatal', 'provider_auth', server), en['run.failed.nextAccount'], JSON.stringify(server));
  }
  // and the help is for a refused key only: another failure keeps its own line
  assert.equal(failureNext(sayWith(en), 'Fatal', null, { variables: ['OPENROUTER_API_KEY'], operator: true }), en['run.failed.next']);
});

test('the attack: any other reason, or none, keeps the words of its class (a 5xx is still the service)', () => {
  for (const reason of [null, undefined, 'provider_billing', 'PROVIDER_AUTH', 'provider_auth ', '']) {
    assert.equal(failureKind('Fatal', reason), 'service', String(reason));
    assert.equal(failureCause(say(en), 'Fatal', reason), DOWN, String(reason));
    assert.equal(failureNext(say(en), 'Fatal', reason), en['run.failed.next'], String(reason));
  }
  assert.equal(failureCause(say(en), null, null), en['run.failed.cause']);
});

// The own-key journey: a turn refused because the agent's own provider key is missing, or because its model settings cannot run
// here, said only "This turn could not finish. The AI service may be unavailable". The registry's reason codes now name it, in
// English and Persian, and the notice links to Models & Providers, where it is fixed.
test('a missing own key or refused model settings is named and fixed in Models & Providers, never "the service may be down"', async () => {
  const { fixedInModels } = await import(pathToFileURL(compiled).href);
  for (const [reason, kind, cause, next] of [
    ['byok_key_unavailable', 'ownKey', 'run.failed.causeOwnKey', 'run.failed.nextOwnKey'],
    ['model_settings_refused', 'modelSettings', 'run.failed.causeModelSettings', 'run.failed.nextModelSettings'],
  ]) {
    for (const failure of [null, 'ByokKeyGone', 'ByokKeyUnavailable', 'ModelSettingsRefused', 'SecretUnavailable']) {
      assert.equal(failureKind(failure, reason), kind, `${failure} ${reason}`);
      for (const messages of [en, fa]) {
        assert.equal(failureCause(say(messages), failure, reason), messages[cause]);
        assert.equal(failureNext(say(messages), failure, reason), messages[next]);
        assert.notEqual(failureCause(say(messages), failure, reason), messages['run.failed.cause']);
      }
    }
    assert.ok(fixedInModels(reason) && en[next].includes('Models & Providers') && fa[next].includes('مدل‌ها و ارائه‌دهندگان'));
  }
  assert.ok(en['run.failed.openModels'] && fa['run.failed.openModels']);
  for (const reason of [null, undefined, 'provider_auth', 'provider_policy', 'byok_key']) assert.equal(fixedInModels(reason), false, String(reason));
});
