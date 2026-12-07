import { useState } from 'react';
import { createRoot } from 'react-dom/client';
import { ConfirmDialog, Loader, Toast } from '../src/components/ui/primitives';
import { LanguageProvider, useScopeAttributes } from '../src/i18n';
import '../src/index.css';

// M6 (e2e lane B): the shared primitives with no words of their own given (Loader, ConfirmDialog, Toast) take the person's
// language. The real provider reads the saved choice; the page shows the defaults and nothing else.
function Gallery() {
  const scope = useScopeAttributes();
  const [open, setOpen] = useState(false);
  return <div {...scope}>
    <Loader />
    <button type="button" onClick={() => setOpen(true)}>open</button>
    <ConfirmDialog open={open} title="Title from the caller" onClose={() => setOpen(false)}
      onConfirm={() => new Promise<void>((_, reject) => setTimeout(() => reject('no Error object'), 600))} />
    <Toast message="Message from the caller" onDismiss={() => undefined} />
  </div>;
}
createRoot(document.getElementById('root')!).render(<LanguageProvider><Gallery /></LanguageProvider>);
