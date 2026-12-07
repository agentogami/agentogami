export const forbiddenWords = ['BUILD DIRTY', 'LEDGER UNAVAILABLE', '§', 'dev spec', 'you said it · S2'];
export function visibleTextProblems(text, rawIds = []) {
  return [...forbiddenWords, ...rawIds.filter(Boolean)].filter(term => text.toLowerCase().includes(term.toLowerCase()));
}
