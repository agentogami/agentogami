import { useCallback } from 'react';
import { useLanguage, useText } from '../i18n';
import { useNumber } from './hostPhrases';

/** a conversation's cost and reply time in words, from the host's records only. What the client pays is the platform's credits
 * when the Studio bills (`pays_in: credits`), else the provider's currency (the client pays its own provider). A cost the host could
 * not price is said as "Not measured", never 0. */
export type PaysIn = 'credits' | 'currency';

/** A currency amount from micro-units: small amounts keep their first significant digits ($0.0123), never a rounded $0.00. */
export function useMoney(): (micro: number, currency: string) => string {
  const { language } = useLanguage();
  return useCallback((micro: number, currency: string) => {
    const value = micro / 1_000_000;
    const digits = value === 0 || value >= 1 ? 2 : Math.min(6, Math.max(2, 1 - Math.floor(Math.log10(value)) + 1));
    try {
      return new Intl.NumberFormat(language === 'en' ? 'en' : language, { style: 'currency', currency, maximumFractionDigits: digits,
        minimumFractionDigits: Math.min(2, digits) }).format(value);
    } catch { return `${value.toFixed(digits)} ${currency}`; }
  }, [language]);
}

/** What one conversation, or a period, cost the client: credits, or the currency amount; null when there is nothing to say. */
export function useCost(): (cost: { credits?: number | null; micro?: number | null; currency?: string | null; paysIn?: PaysIn }) => string | null {
  const t = useText();
  const num = useNumber();
  const money = useMoney();
  return ({ credits, micro, currency, paysIn }) => {
    if (paysIn === 'credits') return credits == null ? null : t(credits === 1 ? 'conversations.cost.credit' : 'conversations.cost.credits', { n: num(credits) });
    return micro == null || !currency ? null : money(micro, currency);
  };
}

/** A reply time: "8.4 s" under a minute (one decimal under 10 s), "2 min 5 s" above. */
export function useDuration(): (ms: number) => string {
  const t = useText();
  const num = useNumber();
  return (ms: number) => {
    const seconds = ms / 1000;
    if (seconds < 60) return t('conversations.reply.seconds', { n: num(seconds < 10 ? Math.round(seconds * 10) / 10 : Math.round(seconds)) });
    const whole = Math.round(seconds);
    return t('conversations.reply.minutes', { m: num(Math.floor(whole / 60)), s: num(whole % 60) });
  };
}
