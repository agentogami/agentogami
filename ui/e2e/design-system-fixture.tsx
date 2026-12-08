import React, { useState } from 'react';
import { createRoot } from 'react-dom/client';
import { createMemoryRouter, RouterProvider } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import App from '../src/App';
import { Badge, Button, Card, ConfirmDialog, EmptyState, ErrorState, Field, Loader, SegmentedControl, Tabs, Toast } from '../src/components/ui/primitives';
import '../src/index.css';

function Gallery() {
  const [tab, setTab] = useState('overview');
  const [open, setOpen] = useState(false);
  const [done, setDone] = useState(false);
  const [fail, setFail] = useState(false);
  const [attempts, setAttempts] = useState(0);
  const [mode, setMode] = useState<'chat' | 'work'>('chat');
  return <div className="p-4 overflow-y-auto">
    <Card><h1>Design system</h1><Badge mark tone="success">Ready</Badge>
      <Tabs label="Agent details" value={tab} onChange={setTab} tabs={[
        { value: 'overview', label: 'Overview', content: <EmptyState title="Start with an idea" description="Describe the agent you need." /> },
        { value: 'activity', label: 'Activity', content: <><Loader label="Getting activity" /><ErrorState title="Could not reach the server" description="Please try again." /></> },
      ]} />
      <label><input type="checkbox" checked={fail} onChange={event => setFail(event.target.checked)} /> Fail next confirmation</label>
      <Button variant="primary" onClick={() => setOpen(true)}>Confirm change</Button>
      <Button variant="danger">Delete draft</Button>
      <Button variant="primary" disabled>Send disabled</Button>
      <Button variant="quiet">Quiet action</Button>
      <Badge mark tone="warning">Needs you</Badge> <Badge mark tone="danger">Failed</Badge> <Badge>Draft</Badge> <Badge tone="warning">Sensitive</Badge> <Badge tone="brand">Test</Badge>
      <SegmentedControl label="Mode" value={mode} onChange={setMode} options={[{ value: 'chat', label: 'Just talk' }, { value: 'work', label: 'Make changes' }]} />
      <form aria-label="Sample form">
        <Field label="Website address" hint="For example https://example.com">{(id, hint) => <input id={id} aria-describedby={hint} type="url" placeholder="https://example.com" />}</Field>
        <Field label="Your message">{id => <textarea id={id} />}</Field>
        <Field label="Kind">{id => <select id={id}><option>api_key</option></select>}</Field>
      </form>
      <p>Attempts: {attempts}</p>
      <ConfirmDialog open={open} title="Apply this change?" description="Review the change before applying it." onClose={() => setOpen(false)}
        onConfirm={async () => { setAttempts(count => count + 1); if (fail) throw new Error('Please try again'); setDone(true); }} />
      {done && <Toast message="Change applied" onDismiss={() => setDone(false)} />}
    </Card>
  </div>;
}
const router = createMemoryRouter([{ element: <App />, children: [{ path: '*', element: <Gallery /> }] }], {
  initialEntries: [new URLSearchParams(location.search).get('path') || '/'],
});
createRoot(document.getElementById('root')!).render(<React.StrictMode><QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><RouterProvider router={router} /></QueryClientProvider></React.StrictMode>);
