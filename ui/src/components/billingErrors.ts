import { ApiFixError } from '../api/client';
import { hasMessage, useText, type MessageKey } from '../i18n';

/**  / spec B7: the plain sentence for a billing refusal, in the person's language. The code picks our wording (the host's English is
 * never shown); anything unexpected gets the general sentence. */
export function useBillingErrorText() {
  const t = useText();
  return (failure: unknown, fallback: MessageKey = 'billing.err.generic'): string => {
    if (failure instanceof ApiFixError) {
      const key = `billing.err.${failure.code ?? ''}`;
      if (failure.code && hasMessage(key)) return t(key);
      if (failure.status === 401) return t('billing.err.not_authenticated');
    }
    return t(fallback);
  };
}
