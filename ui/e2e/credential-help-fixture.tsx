import { createRoot } from 'react-dom/client';
import { CredentialCard } from '../src/components/CredentialCard';
import { LanguageProvider } from '../src/i18n';
import '../src/index.css';

// T05.56 fixture: the real credential card with its guided steps and the developer link, in the real language provider.
const destination = { host: 'db.example.com', port: 3306, database: 'shop', schema: 'shop', driver: 'mysql' as const };
createRoot(document.getElementById('root')!).render(<LanguageProvider><main>
  <CredentialCard need={{ service: 'Shop database', ref: 'shop-db', kind: 'mysql', scope: 'Read order totals', destination }} />
</main></LanguageProvider>);
