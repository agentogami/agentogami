import type { QuestionAnswer } from '../api/generated';
import { Badge, Card } from './ui/primitives';
import { StreamingMarkdown } from './ui/StreamingMarkdown';
import { bareChoice, choiceLabel } from './TerminalQuestions';
import '../chat/bidi.css';
import { useScopeAttributes, useText } from '../i18n';

/** P29: a question card that was answered or passed over, kept in the conversation as a read-only record. It uses the live
 * card's words (`TerminalQuestions`: the question, the choices with "(Recommended)") and has no input. The client's answer is
 * the next message in the conversation, so it is not repeated here; `reply` is that message's text, used only to mark the
 * choices it is known to have picked (see `chosenChoices`). */
export function AnsweredQuestions({ answer, reply }: { answer: QuestionAnswer; reply?: string }) {
  const t = useText();
  const scope = useScopeAttributes();
  const chosen = chosenChoices(answer, reply);
  return <Card className="answered-questions" aria-label={t('questions.region')} {...scope}>
    {answer.questions.map((question, index) => <div key={`q${index}`} className="answered-question">
      <StreamingMarkdown text={question.question} />
      {question.choices && question.choices.length > 0 && <ul className="answered-choices">
        {question.choices.map((choice, choiceIndex) => {
          const picked = chosen[index].includes(bareChoice(choice));
          return <li key={`q${index}-c${choiceIndex}`} dir="auto" data-chosen={picked}>
            {choiceLabel(choice, choiceIndex, question.choices!.length, t('questions.recommended'))}
            {picked && <> <Badge mark tone="success">{t('questions.chosen')}</Badge></>}
          </li>;
        })}
      </ul>}
    </div>)}
  </Card>;
}

/** Which choices the client's reply picked, when that can be known. The live card sends the bare choice for one question, and for a
 * group one line per question ("a, b" for several picks of a multi-select; a "Something else" text stands in its line), so a reply
 * of any other shape (typed in the composer instead) marks nothing. */
export function chosenChoices(answer: QuestionAnswer, reply: string | undefined): string[][] {
  const none = answer.questions.map(() => [] as string[]);
  if (!reply) return none;
  const lines = answer.questions.length === 1 ? [reply] : reply.split('\n');
  if (lines.length !== answer.questions.length) return none;
  return answer.questions.map((question, index) => {
    const line = lines[index].trim();
    const said = question.multi_select ? [line, ...line.split(',').map(part => part.trim())] : [line];
    return (question.choices ?? []).map(bareChoice).filter(choice => said.includes(choice));
  });
}
