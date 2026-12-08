/** 05.28: the one host projection owns Inbox identity, eligibility and count. */
import { requestJson } from './client';
import type { PrincipalInbox } from './generated';

export const inboxClient = {
  /** The shell badge polls the cheap read; the Inbox page also asks for weekly alerts and comments to review. */
  read: (signal?: AbortSignal, checks = false) => requestJson<PrincipalInbox>(checks ? '/api/inbox?checks=true' : '/api/inbox', { signal }),
};
