// Amounts from the host are integer micro-units (1_000_000 = 1 unit of the currency). A person reads them as money in their
// language's own format: "$12.34" in English, Persian digits in Persian; two decimals, and "<$0.01" for a sum under one cent (never six digits, never "1 USD").

/** `micro` micro-units of `currency` as money, always two decimals; a positive sum under one cent reads "<$0.01". `locale` is the
 * browser's own when not given (English). An unknown currency code falls back to the number and the code, so the amount is never hidden. */
export function money(micro: number, currency: string, locale?: string): string {
  const amount = micro / 1_000_000;
  try {
    const format = (value: number) => new Intl.NumberFormat(locale, { style: 'currency', currency, minimumFractionDigits: 2, maximumFractionDigits: 2 }).format(value);
    return amount > 0 && amount < 0.01 ? `<${format(0.01)}` : format(amount);
  } catch { return `${amount} ${currency}`; }
}
