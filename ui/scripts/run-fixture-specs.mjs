// T05.22: run every fixture-backed Playwright config, one after another, and fail when any fails.
// These specs mock the host at the network edge and need nothing else. The specs that need the real
// kernel host (the *-native ones, brain-mounting and the walk) are started by `pytest tests_e2e -m ring3`,
// which boots the host and the database first. Each config owns its own port, so they run one at a time.
import { spawnSync } from 'node:child_process';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const root = join(dirname(fileURLToPath(import.meta.url)), '..');
export const configs = ['agent-page', 'attachments', 'blueprint-tiles', 'build-profile', 'busy-stopping', 'chat-sources', 'chat-progress', 'console', 'credential-card', 'credential-help', 'designer-cards', 'designer-checklist',
  'e2e-b', 'google-signin', 'connect', 'final-pass', 'webhooks', 'public-chat', 'copy-agent',
  'design-system', 'named-home', 'page-choice', 'brain-home', 'native-approvals', 'native-build-display', 'native-console', 'native-studio',
  'conversations', 'inbox-live', 'feedback-staff', 'operator-area', 'quality-tab', 'questions', 'reconnect', 'rtl-cards', 'run-timeline', 'studio-language', 'scaffold-execution', 'session-mode', 'task-control', 'views', 'workspace-deletion', 'redesign'];   // e2e-b (above) runs the lane-B and lane-A re-test fixes, e2e/e2e-b-*.spec.ts, on its own port

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  const only = process.argv.slice(2);
  const totals = { passed: 0, failed: 0, skipped: 0 };
  const failing = [];
  for (const name of configs.filter(name => only.length === 0 || only.includes(name))) {
    const run = spawnSync(process.execPath, ['node_modules/@playwright/test/cli.js', 'test',
      '--config', `${name}.playwright.config.ts`, '--reporter=list'], { cwd: root, encoding: 'utf8', maxBuffer: 1 << 28 });
    process.stdout.write(run.stdout ?? '');
    process.stderr.write(run.stderr ?? '');
    const count = word => Number((new RegExp(`(\\d+) ${word}\\b`).exec(run.stdout ?? '') ?? [0, 0])[1]);
    totals.passed += count('passed'); totals.failed += count('failed'); totals.skipped += count('skipped');
    if (run.status !== 0) failing.push(name);
  }
  console.log(`\nfixture specs: ${totals.passed} passed, ${totals.failed} failed, ${totals.skipped} skipped`);
  if (failing.length) { console.error(`failing configs: ${failing.join(', ')}`); process.exit(1); }
}
