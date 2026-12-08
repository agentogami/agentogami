import { createRoot } from 'react-dom/client';
import { MemoryRouter } from 'react-router-dom';
import { Blueprint } from '../src/components/Blueprint';
import { TerminalQuestions } from '../src/components/TerminalQuestions';
import type { Blueprint as BlueprintRecord, QuestionAnswer } from '../src/api/generated';
import '../src/index.css';

// T05.57b fixture: the designer's question card and the blueprint's summaries with Persian text (and English words in it),
// in a right-to-left page, on a phone. The text is the client's and the agent's own, shown as written.
const questions: QuestionAnswer = { questions: [{
  question: 'محصولات شما در **فروشگاه آنلاین** (Shopify) فروخته می‌شوند یا حضوری؟',
  choices: ['فروشگاه آنلاین', 'حضوری', 'Both online and in store'], multi_select: false },
  { question: 'Which platform takes your **orders**?', choices: ['WooCommerce', 'سایر'], multi_select: false }] };

const blueprint: BlueprintRecord = {
  source_hash: null, spec_hash: null, build_identity: null, changed_since_build: false, fingerprint: 'rtl-fixture',
  ready_count: 2, attention_count: 0, missing: ['آدرس سایت شما', 'Return policy page'],
  steps: [
    { key: 'describe', state: 'verified', summary: 'هدف: پاسخ به سؤال‌های مشتری درباره سفارش' },
    { key: 'design', state: 'drafted', summary: 'Draft in progress' },
    { key: 'build', state: 'not_started', summary: 'هنوز شروع نشده' },
    { key: 'test', state: 'not_started', summary: 'هنوز شروع نشده' },
    { key: 'live', state: 'not_started', summary: 'هنوز شروع نشده' },
  ],
  tiles: [
    { key: 'purpose', state: 'verified', summary: 'پاسخ به پرسش‌های مشتریان درباره سفارش ORD-123 و ارسال', explanation: 'این برداشت ما از هدف شماست (Purpose).', origin: 'گفتگوی شما' },
    { key: 'knowledge', state: 'drafted', summary: 'دو صفحه راهنما، یک سند', explanation: 'صفحه‌ها از سایت شما خوانده شدند.', origin: 'https://shop.example.com/help' },
    { key: 'connections', state: 'needs_you', summary: 'WooCommerce: نیاز به کلید', explanation: 'کلید فقط‌نوشتنی را وارد کنید.', origin: 'Store settings', action: 'add_key' },
    { key: 'actions', state: 'not_started', summary: 'Actions: هنوز هیچ', explanation: 'بعد از اتصال.', origin: 'Design' },
    { key: 'guardrails', state: 'drafted', summary: 'بدون بازپرداخت بدون تأیید', explanation: 'قانون ایمنی.', origin: 'Design' },
    { key: 'model', state: 'verified', summary: 'Default model for chat', explanation: 'برای گفتگو.', origin: 'Default' },
  ],
};

createRoot(document.getElementById('root')!).render(<MemoryRouter><div className="rtl-fixture" dir="rtl" lang="fa">
  <TerminalQuestions answer={questions} onAnswer={async () => undefined} />
  <Blueprint data={blueprint} loading={false} error={false} refresh={() => undefined} working={false} />
</div></MemoryRouter>);
