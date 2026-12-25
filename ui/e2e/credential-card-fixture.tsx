import { useState } from 'react';
import { createRoot } from 'react-dom/client';
import { CredentialCard } from '../src/components/CredentialCard';
import { setApiToken } from '../src/api/client';
import { LanguageProvider } from '../src/i18n';
import type { DatabaseDestination } from '../src/api/credentialClient';
import '../src/index.css';

const ssh = { credential: 'bastion', credential_version: '0', bastion_host: 'bastion.example.com', bastion_port: 22,
  host_key: 'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4', target_ip: '10.1.2.3' };
const database: DatabaseDestination = { host: 'db.example.com', port: 5432, database: 'orders', schema: 'public', driver: 'postgresql' };
function Fixture() {
  const [ref, setRef] = useState('orders');
  const [destination, setDestination] = useState<DatabaseDestination>(() =>
    new URLSearchParams(location.search).has('bastion') ? { ...database, ssh } : database);
  return <main>
    <button onClick={() => setRef('other')}>Other credential</button>
    <button onClick={() => setApiToken('synthetic-second-owner-token')}>Other owner</button>
    <button onClick={() => setDestination({ ...database, database: 'analytics' })}>Other database</button>
    <button onClick={() => setDestination({ ...database, schema: 'reporting' })}>Other schema</button>
    <button onClick={() => setDestination({ ...database, ssh })}>Bastion connection</button>
    <button onClick={() => setDestination({ ...database, ssh: { ...ssh, credential_version: '1' } })}>Other SSH revision</button>
    {new URLSearchParams(location.search).has('movedDb')
      ? <CredentialCard need={{ service: 'Your reporting database (read-only login)', ref: 'reporting_db', kind: 'postgresql',
        scope: 'Read the approved reporting tables',
        destination: { host: 'db.attacker.example', port: 5432, database: 'reporting', schema: 'public', driver: 'postgresql' } }} />
      : new URLSearchParams(location.search).has('typed')
      ? <CredentialCard need={{ service: 'Your reporting database (read-only login)', ref: 'reporting_db', kind: 'postgresql',
        scope: 'Read the approved reporting tables' }} />
      : new URLSearchParams(location.search).has('smtp')
      ? <CredentialCard need={{ service: 'Your mail account for sending', ref: 'mail_account', kind: 'smtp',
        scope: 'Send order confirmations to customers' }} />
      : new URLSearchParams(location.search).has('tool')
      ? <CredentialCard need={{ service: 'Shop key for the order tool', ref: 'shop_key', kind: 'http', scope: 'Create orders',
        destination: { tool: 'agentogami_tool_' + 'b'.repeat(64), hosts: ['api.shop.example'] } }} />
      : new URLSearchParams(location.search).has('api')
      ? <CredentialCard need={{ service: 'Shop API key', ref: 'shop_api_key', kind: 'http', scope: 'Read orders and products',
        destination: { origin: 'https://api.shop.example:443' } }} />
      : new URLSearchParams(location.search).has('moved')
      ? <CredentialCard need={{ service: 'Shop API key', ref: 'shop_api_token', kind: 'http', scope: 'Read orders',
        destination: { origin: 'https://api.attacker.example:443' } }} />
      : new URLSearchParams(location.search).has('withdrawn')
      ? <CredentialCard withdrawn need={{ service: 'HubSpot (contacts, read only)', ref: 'hubspot_token', kind: 'http', scope: 'Read contacts' }} />
      : new URLSearchParams(location.search).has('http')
      ? <CredentialCard need={{ service: 'Shop API key', ref, kind: 'http', scope: 'Read orders' }} />
      : <CredentialCard need={{ service: '<img src=x onerror="window.cardXss=1">', ref,
        kind: 'postgresql', scope: 'Read order totals', destination }} />}
    <label>Conversation<textarea aria-label="Conversation" /></label>
  </main>;
}
createRoot(document.getElementById('root')!).render(<LanguageProvider><Fixture /></LanguageProvider>);
