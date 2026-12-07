import { requestJson } from './client';
import type { QuestionContext, RunResult, StartBody } from './generated';

/** 05.15: the source read owns the destination and mode. Never read either
 * from model output, query parameters or the currently selected session mode. */
export const questionClient = {
  context: (runId: string, signal?: AbortSignal) => requestJson<QuestionContext>(
    `/api/runs/${encodeURIComponent(runId)}/question-context`, { signal }),
  result: (runId: string, signal?: AbortSignal) => requestJson<RunResult>(
    `/api/runs/${encodeURIComponent(runId)}`, { signal }),
  reply: (source: QuestionContext, input: string) => {
    // Stable per-source key also dedupes retries after a lost POST response or
    // a reload. A different answer cannot silently reuse an admitted key.
    const body: StartBody = { input, request_key: `question:${source.run_id}`, mode: source.mode };
    return requestJson<{ run_id: string }>(`/api/sessions/${encodeURIComponent(source.session_id)}/runs`, {
      method: 'POST', body: JSON.stringify(body),
    });
  },
};
