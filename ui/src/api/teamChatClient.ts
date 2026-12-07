/** a live team agent's team chat, opened in Studio by the signed-in people of the agent's account. The chat is the public chat
 * page's own client (`chat/api.ts`) talking to `/api/workspaces/<id>/team-chat/widget/v1/...` with the person's Studio sign-in; the
 * platform names them to the agent as a team member and the agent checks it (hosts/agent_gateway.py `team`, hosts/delivery_widget.py). */
import { ChatApi } from '../chat/api';
import { getApiToken, getAuthSessionState, requestWithAuth } from './client';

/** Whose chat this tab keeps (the visitor token, the conversation, the transcript): the signed-in person, so a second person signing in
 * to the same tab never meets the first one's. A short digest of their email or of the saved token, never either one itself (the key
 * names in the tab's storage carry no personal data). */
function personScope(): string {
  const email = getAuthSessionState().session.email;
  let hash = 2166136261;
  for (const char of email ? `e:${email}` : `t:${getApiToken()}`) hash = Math.imul(hash ^ char.charCodeAt(0), 16777619) >>> 0;
  return hash.toString(16).padStart(8, '0');
}

export function teamChatApi(workspaceId: string): ChatApi {
  return new ChatApi(`/api/workspaces/${encodeURIComponent(workspaceId)}/team-chat`, undefined, undefined,
    { send: (url, init) => requestWithAuth(url, init), tokenHeader: 'X-Agentogami-Visitor-Token', member: true, scope: personScope() });
}
