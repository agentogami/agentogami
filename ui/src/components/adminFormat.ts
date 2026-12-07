// how the admin panel writes money and sizes. Dollars arrive as plain numbers (the people and models wires), never micro-units;
// null is "no figure" and is drawn by the caller as a dash. Numbers use the language's own digits (Persian digits for Persian).
export function usd(language: string, value: number): string {
  return new Intl.NumberFormat(language, { style: 'currency', currency: 'USD', minimumFractionDigits: 2, maximumFractionDigits: 4 }).format(value);
}
export function count(language: string, value: number): string {
  return new Intl.NumberFormat(language).format(value);
}
