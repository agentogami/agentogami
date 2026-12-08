// dollars <-> whole micro-units (1 USD = 1,000,000), by string parsing only. A float multiply (2.3 * 1e6 = 2299999.9999999995)
// could send a limit one micro-unit off, so no number arithmetic touches the fraction.

export type ParsedDollars = { micro: number } | { error: string };

/** "5000" -> 5000000000, "2.5" -> 2500000. Up to 6 decimals; zero, negatives, empty and non-numbers are refused with a sentence that says how to fix it. */
export function parseDollars(text: string): ParsedDollars {
  const value = text.trim();
  if (!value) return { error: 'Enter an amount in dollars, like 5000 or 2.50.' };
  if (value.startsWith('-')) return { error: 'The limit cannot be negative. Enter an amount above zero.' };
  const match = /^(\d+)(?:\.(\d{1,6}))?$/.exec(value);
  if (!match) return { error: /^\d+\.\d{7,}$/.test(value) ? 'Use at most 6 digits after the decimal point.' : 'Use digits and one decimal point only, like 5000 or 2.50.' };
  const micro = BigInt(match[1]) * 1_000_000n + BigInt((match[2] ?? '').padEnd(6, '0'));
  if (micro === 0n) return { error: 'The limit must be above zero. A limit of zero would stop all work.' };
  if (micro > BigInt(Number.MAX_SAFE_INTEGER)) return { error: 'That amount is too large.' };
  return { micro: Number(micro) };
}

/** 5000000000 -> "5000", 2500000 -> "2.5": the text for an input, exact and without trailing zeros. */
export function toDollarsText(micro: number): string {
  const whole = Math.floor(micro / 1_000_000);
  const fraction = String(micro - whole * 1_000_000).padStart(6, '0').replace(/0+$/, '');
  return fraction ? `${whole}.${fraction}` : String(whole);
}

/** 5000000000 -> "$5,000.00", 2500000 -> "$2.50", 1 -> "$0.000001": money for reading (commas; always at least two decimals). */
export function showDollars(micro: number): string {
  const whole = Math.floor(micro / 1_000_000);
  const fraction = String(micro - whole * 1_000_000).padStart(6, '0').replace(/0+$/, '');
  return `$${whole.toLocaleString('en-US')}.${fraction.padEnd(2, '0')}`;
}

export type ParsedCount = { count: number } | { error: string };

/** "3" -> 3. A whole number from 1 to `upper`; anything else is refused with a sentence that says how to fix it. */
export function parseCount(text: string, upper: number | null): ParsedCount {
  const value = text.trim();
  const range = upper === null ? 'at least 1' : upper === 1 ? '1' : `from 1 to ${upper}`;
  if (!/^\d{1,9}$/.test(value)) return { error: `Enter a whole number ${range}.` };
  const count = Number(value);
  if (count < 1 || (upper !== null && count > upper)) return { error: `Enter a whole number ${range}.` };
  return { count };
}
