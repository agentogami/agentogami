import { useEffect, useState } from 'react';
import { createRoot } from 'react-dom/client';
import { listPendingApprovals } from '../src/api/approvalClient';
import type { PendingApprovalView } from '../src/api/generated';
import { KernelApprovalCard } from '../src/components/KernelApprovalCard';
import '../src/index.css';

function Fixture() {
  const [rows, setRows] = useState<ReadonlyArray<PendingApprovalView>>([]);
  const [refreshes, setRefreshes] = useState(0);
  const [note, setNote] = useState('');
  useEffect(() => {
    const controller = new AbortController();
    void listPendingApprovals({ runId: 'run-private-id', approvalIds: ['approval-private-id'], signal: controller.signal })
      .then(setRows);
    return () => controller.abort();
  }, []);
  return <main className="p-4"><h1>Requested actions</h1>
    <p>Refreshes: {refreshes}</p>
    {rows.map(approval => <KernelApprovalCard key={approval.approval_id} approval={approval}
      onRefresh={() => setRefreshes(count => count + 1)} onRequestChanges={setNote} />)}
    <label>Message your agent<textarea value={note} onChange={event => setNote(event.target.value)} /></label>
  </main>;
}
createRoot(document.getElementById('root')!).render(<Fixture />);
