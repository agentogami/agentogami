/** A given text that a sentence template closes with its own full stop, without the one it already ends with. */
export const withoutFinalStop = (text: string) => text.replace(/[\s.。．]+$/u, '');
