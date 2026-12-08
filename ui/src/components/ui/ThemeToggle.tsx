import { Moon, Sun } from 'lucide-react';
import { useText } from '../../i18n';
import { useTheme } from './theme';

/** Design kit v2, palette.md §5: one tap between light and dark, remembered. It is the one theme control (the Account menu has none); a stored "system" choice still applies. */
export function ThemeToggle() {
  const [, setTheme] = useTheme();
  const t = useText();
  return <button type="button" className="shell-icon-button" aria-label={t('shell.themeToggle')}
    onClick={() => setTheme(document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark')}>
    <Sun className="theme-icon-light" aria-hidden="true" /><Moon className="theme-icon-dark" aria-hidden="true" />
  </button>;
}
