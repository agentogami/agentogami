// P39 /  (item 7, the display half): a source is shown by a readable title, not the raw file name. A page keeps its title as it
// is. A document (`url: null`) is a file name: its extension goes and its underscores become spaces, so
// `615_تأثیر_فناوری.pdf` reads `615 تأثیر فناوری`. The full name stays available (the title attribute).
import type { Source } from './api';

export function readableSourceTitle(source: Source): string {
  if (source.url !== null) return source.title;
  const readable = source.title.replace(/\.[A-Za-z0-9]{1,5}$/, '').replace(/_+/g, ' ').replace(/\s+/g, ' ').trim();
  return readable === '' ? source.title : readable;
}
