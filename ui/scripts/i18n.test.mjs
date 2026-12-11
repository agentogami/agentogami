import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';

const root = resolve(import.meta.dirname, '..');
const messages = resolve(root, 'src/i18n/messages');

// Keep this order identical to the merge order in src/i18n/index.tsx.
const parts = [
  'en.json',
  'shell.en.json',
  'agent.en.json',
  'run.en.json',
  'home.en.json',
  'console.en.json',
  'admin.en.json',
  'connect.en.json',
  'billing.en.json',
  'webhooks.en.json',
  'redesign.en.json',
  'team.en.json',
  'models.en.json',
];

function loadMessages(language) {
  return Object.assign(
    {},
    ...parts.map(file => {
      const translatedFile = language === 'en'
        ? file
        : file === 'en.json'
          ? `${language}.json`
          : file.replace('.en.json', `.${language}.json`);

      const path = resolve(messages, translatedFile);
      const content = readFileSync(path, 'utf8');
      return JSON.parse(content);
    }),
  );
}

function placeholders(value) {
  return [...value.matchAll(/\{(\w+)\}/g)]
    .map(match => match[1])
    .sort();
}

test('Spanish has exactly the same message keys as English', () => {
  const en = loadMessages('en');
  const es = loadMessages('es');

  assert.deepEqual(
    Object.keys(es).sort(),
    Object.keys(en).sort(),
    'Spanish and English must contain the same message keys',
  );
});

test('Spanish messages are non-empty and preserve English placeholders', () => {
  const en = loadMessages('en');
  const es = loadMessages('es');

  for (const [key, englishValue] of Object.entries(en)) {
    const spanishValue = es[key];

    assert.equal(typeof spanishValue, 'string', `${key} must be a string`);
    assert.ok(spanishValue.trim().length > 0, `${key} must not be empty`);

    assert.deepEqual(
      placeholders(spanishValue),
      placeholders(englishValue),
      `${key} must preserve its placeholders`,
    );
  }
});
test('Spanish does not leave untranslated English messages', () => {
  const en = loadMessages('en');
  const es = loadMessages('es');

  const allowedIdentical = new Set([
    'language.fa',
    'language.es',
    'deletion.count',
    'buildcard.checks.status',
    'auth.terms.after',
    'ui.number',
    'shell.brand',
    'shell.brand.product',
    'shell.view.simple',
    'shell.token',
    'inbox.live.agentUnavailable',
    'quality.duration.s',
    'quality.duration.ms',
    'quality.no',
    'versions.card.change',
    'tools.arrow',
    'knowledge.failed',
    'host.error.http',
'download.file',
'conversations.reply.seconds',
'conversations.reply.minutes',
'conversations.estimate.sentiment.neutral',
'conversations.channel.api',
'agent.where.api',
'agent.where.instagram',
'conversations.channel.webhook',
'conversations.kind.webhook',
'conversations.calls.duration',
'numbers.seconds',
'numbers.share',
'version.nameAndVersion',
'run.sep',
'run.listSep',
'approval.inbox.task',
'attach.entry',
'attach.failedFile',
  'owner.channel.api',
  'owner.overview.tip',
  'owner.conv.filter.api',
  'owner.usage.tokens',
  'owner.usage.tokensTip',
  'owner.usage.conversation',
  'owner.channels.api',
  'admin.people.col.plan',
  'admin.people.invite.plan',
  'admin.skills.skillMd',
  'connect.mcp.python',
  'connect.test.labelApi',
  'connect.test.labelMcp',
  'billing.pack.credits',
  'billing.credits.amount',
  'billing.card.plan',
  'affiliate.rates.plan',
  'affiliate.col.plan',
  'billing.payout.method.paypal',
  'billing.payout.method.etransfer',
  'billing.compare.plan.title',
  'webhooks.list',
  'advanced.webhooks',
  'models.slot.embedding',
  'models.probe.latency',
  'models.mode.local',
  'agentModel.pill',
  'usageModels.tokens',
  'usageModels.local',
  ]);

  const unexpectedIdentical = Object.entries(en)
  .filter(([key, englishValue]) =>
    englishValue === es[key] && !allowedIdentical.has(key)
  )
  .map(([key, englishValue]) => `${key} = ${englishValue}`);

assert.deepEqual(
  unexpectedIdentical,
  [],
  `These Spanish messages are identical to English:\n${unexpectedIdentical.join('\n')}`,
);
});
test('Spanish is registered in the Studio language system', () => {
  const source = readFileSync(resolve(root, 'src/i18n/index.tsx'), 'utf8');

  assert.match(source, /import esBase from '\.\/messages\/es\.json'/);
  assert.match(source, /export const messageSets = \{ en, fa, es \}/);
  assert.match(source, /const files: Record<string, Partial<Record<MessageKey, string>>> = \{/);
assert.match(source, /\bes,/);
});
