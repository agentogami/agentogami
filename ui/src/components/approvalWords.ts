import type { PendingApprovalView } from '../api/generated';
import { hasMessage, translate, type MessageKey } from '../i18n';
import { taskScope } from './approvalPresentation';
import { requestOf } from './actionWords';
import { hostPhrase } from './hostPhrases';

type Say = (key: MessageKey, vars?: Record<string, string | number>) => string;
type Subject = Pick<PendingApprovalView, 'tool' | 'description'> & Partial<Pick<PendingApprovalView, 'args'>>;

/** A description the platform wrote in English (a card for retiring a test question) is said in Persian from the phrase table; a sentence
 * of the agent's or of this build's unknown tools is shown as written, and English is never touched. The request behind an action is not
 * part of it (`RequestDetails` shows it). */
const described = (description: string, t: Say, language: string): string => language === 'en' ? requestOf(description).said : hostPhrase(requestOf(description).said, t);

/** M2: what a person is asked to approve, in plain words, when the host sent no description of its own. A description from
 * the host or the agent is never replaced (it is shown as written). Otherwise the tool's own verb ("Setting up a task",
 * "Running a script in the sandbox") and, for a task, its goal; a tool this build has no words for gets one honest line. */
export function approvalHeading(approval: Subject, t: Say, language: string): string {
  if (approval.description) return described(approval.description, t, language);
  const task = approval.args === undefined ? null : taskScope({ tool: approval.tool, args: approval.args });
  if (task) return t(approval.tool === 'revise_task' ? 'approval.task.titleRevise' : 'approval.task.title');
  const verb = `tool.${approval.tool}.doing`;
  return hasMessage(verb) ? translate(language, verb) : t('approval.unknown');
}

/** The one line the Inbox shows for a request: the host's own description, or the heading plus the goal of a task. */
export function approvalSummary(approval: Subject, t: Say, language: string): string {
  if (approval.description) return described(approval.description, t, language);
  const task = approval.args === undefined ? null : taskScope({ tool: approval.tool, args: approval.args });
  const heading = approvalHeading(approval, t, language);
  return task ? t('approval.inbox.task', { title: heading, goal: task.goal }) : heading;
}
