// How Studio writes a count of credits or calls: in the language's own digits.
export function whole(language: string, value: number): string {
  return new Intl.NumberFormat(language).format(value);
}
