import { useEffect, useRef, useState } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { readAgain } from '../api/readAgain';
import { useApiAuthRevision } from './useApiAuthRevision';
import { useHeaderTest } from './useHeaderTest';

/** How the report on the page stands to the self-test the header speaks of. `before`: a newer test runs beside it; the report that was here
 * while the test ran is the one before it, and one that arrives when it ends is its own, also while the header's read still says for a
 * moment that the test runs. `reading`: the header says the test ended and the report was not read since, so the one on the page is the test
 * before's: it is read at once and not shown meanwhile (a test that made no report leaves the last one, once that read is in). */
export function useTestBefore(workspaceId: string, evaluation: string | null | undefined): { before: boolean; reading: boolean } {
  const { open } = useHeaderTest(workspaceId);
  const revision = useApiAuthRevision();
  const cache = useQueryClient();
  const seen = useRef<string | null>(null);   // the report on the page while the header says a test runs ('' for none)
  const [, setReadSince] = useState(0);
  if (open && seen.current === null && evaluation !== undefined) seen.current = evaluation ?? '';
  const same = seen.current !== null && seen.current === (evaluation ?? '');
  useEffect(() => {
    if (open || seen.current === null) return;
    let left = false;
    void readAgain(cache, ['quality', revision, workspaceId]).then(() => { if (!left) { seen.current = null; setReadSince(count => count + 1); } });
    return () => { left = true; };
  }, [open, cache, revision, workspaceId]);
  return { before: open && same && Boolean(evaluation), reading: !open && same };
}
