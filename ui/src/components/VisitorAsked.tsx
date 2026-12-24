import { useText } from '../i18n';

/** What the visitor of a live agent asked, on a card of its Inbox: their last messages of the conversation, oldest first, or, from a
 * served agent that sends none, the one that started the turn. Theirs, so shown as written. */
export function VisitorAsked({ asked, question }: { asked?: ReadonlyArray<string>; question?: string }) {
  const t = useText();
  const messages = asked?.length ? asked : question ? [question] : [];
  if (messages.length === 0) return null;
  return <><p className="live-desk-who">{t('inbox.live.asked')}</p>
    <blockquote className="live-desk-quote">{messages.map((said, index) => <p key={index} className="bidi-auto" dir="auto">{said}</p>)}</blockquote></>;
}
