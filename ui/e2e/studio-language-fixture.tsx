import { createRoot } from 'react-dom/client';
import { MemoryRouter } from 'react-router-dom';
import { Blueprint } from '../src/components/Blueprint';
import { TerminalQuestions } from '../src/components/TerminalQuestions';
import { AdvancedScope, LanguageProvider, LanguageSetting } from '../src/i18n';
import type { Blueprint as BlueprintRecord, QuestionAnswer } from '../src/api/generated';
import '../src/index.css';

// T05.57b fixture (Studio language): the real provider and setting, reading the person's saved choice. The question and the
// blueprint text come from the agent and the client and must come through exactly as written, in any language.
const questions: QuestionAnswer = { questions: [{ question: 'Do you sell **online** or in a shop?', choices: ['Online', 'In a shop'], multi_select: false },
  { question: 'محصولات شما کجا فروخته می‌شوند؟', choices: ['آنلاین', 'حضوری'], multi_select: false }] };
const blueprint: BlueprintRecord = {
  source_hash: null, spec_hash: null, build_identity: null, changed_since_build: true, fingerprint: 'language-fixture',
  ready_count: 2, attention_count: 3, missing: ['Return policy page', 'آدرس سایت شما'],
  steps: ['describe', 'design', 'build', 'test', 'live', 'archive'].map(key => ({ key, state: 'not_started', summary: `Summary of ${key}` })) as BlueprintRecord['steps'],
  tiles: [
    { key: 'purpose', state: 'verified', summary: 'Answer order questions for ORD-123', explanation: 'This is our reading of your goal.', origin: 'Your chat' },
    { key: 'connections', state: 'needs_you', summary: 'WooCommerce: key needed', explanation: 'Enter the write-only key.', origin: 'Store settings', action: 'add_key' },
    { key: 'model', state: 'drafted', summary: 'Default model for chat', explanation: 'For chat.', origin: 'Default' },
  ] as BlueprintRecord['tiles'],
};

createRoot(document.getElementById('root')!).render(<MemoryRouter><LanguageProvider>
  <div className="lang-fixture"><LanguageSetting />
    <TerminalQuestions answer={questions} onAnswer={async () => undefined} />
    <Blueprint data={blueprint} loading={false} error={false} refresh={() => undefined} working={false} />
    <AdvancedScope className="advanced-sample"><h3>Advanced</h3><p>Raw spec, English only</p></AdvancedScope>
  </div></LanguageProvider></MemoryRouter>);
