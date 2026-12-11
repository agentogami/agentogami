import { useEffect, useRef, useState } from 'react';
import { CircleAlert, CircleCheck, Clock, FilePlus, History, Power, RotateCcw, ShieldCheck, Trash2, Upload } from 'lucide-react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { ApiFixError } from '../api/client';
import { SkillWriteError, adminSystemClient, brainSkillsClient, type BrainSkills, type SkillFinding, type SkillCheck, type SkillSetChange } from '../api/operatorClient';
import { useApiAuthRevision } from '../hooks/useApiAuthRevision';
import { hasMessage, useLanguage, useText } from '../i18n';
import { utcTime } from '../components/adminFormat';
import { Badge, Button, ErrorState, Field, Loader } from '../components/ui/primitives';
import './AdminBrainSkills.css';

// SK-A3 (skills design 3.3-3.6; owner decisions Q2-Q4): the brain's skills. The built-in playbooks are read-only (they can be switched
// off, never replaced); the owner adds a skill by pasting its SKILL.md, checks it, keeps it as a version, and switches a set on. The host
// decides every rule (the checks, 403 person_required, 409 stale): this screen only shows what the host answered. A saved set takes
// effect when the brain next starts, and the screen says which set is live and which is waiting.
type Notice = { kind: 'ok' | 'error'; text: string; findings?: SkillFinding[] };
type DraftFile = { id: number; path: string; text: string };
let fileIds = 0;
const nextFileId = () => ++fileIds;
const short = (pin: string) => pin.slice(7, 19);

function useErrorText() {
  const t = useText();
  return (failure: unknown): string => {
    if (failure instanceof ApiFixError) {
      const key = `admin.skills.err.${failure.code ?? ''}`;
      if (failure.code && hasMessage(key)) return t(key);
      if (failure.message && failure.status === 422) return failure.message;
    }
    return t('admin.skills.err.generic');
  };
}

/** The host's skills page. The console shows the section only when the system card says this host has it (the brain host). */
function useBrainSkills() {
  const revision = useApiAuthRevision();
  return useQuery<BrainSkills>({ queryKey: ['admin-brain-skills', revision], retry: false, refetchOnWindowFocus: false,
    queryFn: ({ signal }) => brainSkillsClient.read(signal) });
}

/** Whether this host has the Brain skills page, from the system card's read (no request to a route that is 404 elsewhere). */
/** Whether the Skills section is on, from the operator's system read: asked only once the person is known to be the operator
 * (`enabled`), so a visitor the area refuses sends no admin request. */
export function useBrainSkillsOn(enabled = true) {
  const revision = useApiAuthRevision();
  const system = useQuery({ queryKey: ['admin-system', revision], queryFn: ({ signal }) => adminSystemClient.read(signal), retry: false, refetchOnWindowFocus: false,
    enabled });
  return { on: Boolean(system.data?.brain_skills), loading: system.isLoading };
}

export function AdminBrainSkills() {
  const t = useText();
  const { language } = useLanguage();
  const errorText = useErrorText();
  const client = useQueryClient();
  const skills = useBrainSkills();
  const [notice, setNotice] = useState<Notice | null>(null);
  const [busy, setBusy] = useState(false);
  const [draft, setDraft] = useState<{ skill_md: string; files: DraftFile[] } | null>(null);
  const [editorKey, setEditorKey] = useState(0);   // a new editor (fresh state) for each version opened for editing
  const statusRef = useRef<HTMLParagraphElement>(null);
  useEffect(() => { if (notice?.kind === 'ok') statusRef.current?.focus(); }, [notice]);

  if (skills.isLoading) return <Loader label={t('admin.skills.loading')} />;
  if (skills.isError || !skills.data) return <ErrorState title={t('admin.skills.errorTitle')} description={t('admin.skills.errorBody')}>
    <Button onClick={() => void skills.refetch()}>{t('admin.people.retry')}</Button></ErrorState>;
  const data = skills.data;
  const saved = data.saved;
  const refresh = () => client.invalidateQueries({ queryKey: ['admin-brain-skills'] });
  /** A refused write: the sentence, and each finding the checks gave (review round 1, finding 5). */
  const refusal = (failure: unknown): Notice => ({ kind: 'error', text: errorText(failure),
    findings: failure instanceof SkillWriteError ? failure.findings : undefined });

  async function switchTo(change: Omit<SkillSetChange, 'revision'>, done: string) {
    setBusy(true);
    try {
      await brainSkillsClient.switch({ ...change, revision: saved.revision });
      setNotice({ kind: 'ok', text: done });
    } catch (failure) { setNotice(refusal(failure)); }
    finally { setBusy(false); void refresh(); }
  }
  const toggleBuiltIn = (name: string, on: boolean) => switchTo(
    { pins: saved.pins, disabled: on ? saved.disabled.filter(item => item !== name) : [...saved.disabled, name] },
    t(on ? 'admin.skills.builtInOn' : 'admin.skills.builtInOff', { name }));
  const activate = (name: string, pin: string, versions: string[]) => switchTo(
    { pins: [...saved.pins.filter(item => !versions.includes(item)), pin], disabled: saved.disabled }, t('admin.skills.activated', { name }));
  const retire = (name: string, versions: string[]) => switchTo(
    { pins: saved.pins.filter(item => !versions.includes(item)), disabled: saved.disabled }, t('admin.skills.retired', { name }));
  async function edit(pin: string) {
    try {
      const version = await brainSkillsClient.version(pin);
      const { 'SKILL.md': skillMd = '', ...rest } = version.files;
      setDraft({ skill_md: skillMd, files: Object.entries(rest).map(([path, text]) => ({ id: nextFileId(), path, text })) });
      setEditorKey(key => key + 1);
    } catch (failure) { setNotice({ kind: 'error', text: errorText(failure) }); }
  }

  return <div className="brain-skills">
    <div className="brain-skills-live">
      {notice?.kind === 'ok' && <p ref={statusRef} tabIndex={-1} role="status" className="skills-notice skills-notice--ok"><CircleCheck aria-hidden="true" strokeWidth={1.75} />{notice.text}</p>}
      {notice?.kind === 'error' && <div role="alert" className="skills-findings" data-testid="skills-refused">
        <p><CircleAlert aria-hidden="true" strokeWidth={1.75} />{notice.text}</p>
        {notice.findings && notice.findings.length > 0 && <Findings findings={notice.findings} />}</div>}
    </div>
    <p className={`skills-when${data.waiting ? ' skills-when--waiting' : ''}`} data-testid="skills-when">
      <Clock aria-hidden="true" strokeWidth={1.75} />
      <span>{t(data.live.revision === 0 ? 'admin.skills.inForceNone' : 'admin.skills.inForce', { live: data.live.revision })}
        {data.waiting ? ` ${t('admin.skills.waiting', { saved: saved.revision })}` : ''} {t('admin.skills.nextStart')}</span>
    </p>
    {data.live.skipped.length > 0 && <ul className="skills-skipped" aria-label={t('admin.skills.skipped')}>
      {data.live.skipped.map(item => <li key={item.name}><CircleAlert aria-hidden="true" strokeWidth={1.75} />{t('admin.skills.notLoaded', { name: item.name, reason: item.reason })}</li>)}
    </ul>}

    <section aria-labelledby="skills-built-in"><h2 id="skills-built-in">{t('admin.skills.builtIns')}</h2>
      <p className="ui-secondary">{t('admin.skills.builtInsNote')}</p>
      <div className="ui-table-wrap"><table className="ui-table skills-table" aria-label={t('admin.skills.builtIns')}>
        <thead><tr><th scope="col">{t('admin.skills.col.skill')}</th><th scope="col">{t('admin.skills.col.pin')}</th>
          <th scope="col">{t('admin.skills.col.state')}</th><th scope="col">{t('admin.people.col.actions')}</th></tr></thead>
        <tbody>{data.built_ins.map(item => <tr key={item.name}>
          <td data-label={t('admin.skills.col.skill')}><div className="skills-who"><strong dir="ltr">{item.name}</strong><span>{item.description}</span></div></td>
          <td data-label={t('admin.skills.col.pin')}><code dir="ltr">{short(item.pin)}</code></td>
          <td data-label={t('admin.skills.col.state')}><span className="skills-chips">
            <Badge tone={item.live ? 'success' : 'neutral'} mark={item.live}>{t(item.live ? 'admin.skills.liveNow' : 'admin.skills.offNow')}</Badge>
            {item.on !== item.live && <Badge tone="warning">{t(item.on ? 'admin.skills.onAtStart' : 'admin.skills.offAtStart')}</Badge>}</span></td>
          <td data-label={t('admin.people.col.actions')}><Button disabled={busy} onClick={() => void toggleBuiltIn(item.name, !item.on)}>
            <Power aria-hidden="true" strokeWidth={1.75} />{t(item.on ? 'admin.skills.turnOff' : 'admin.skills.turnOn')}</Button></td>
        </tr>)}</tbody></table></div>
    </section>

    <section aria-labelledby="skills-added"><h2 id="skills-added">{t('admin.skills.added')}</h2>
      {data.skills.length === 0 ? <p className="ui-secondary">{t('admin.skills.noneAdded')}</p> : <div className="ui-table-wrap">
        <table className="ui-table skills-table" aria-label={t('admin.skills.added')}>
          <thead><tr><th scope="col">{t('admin.skills.col.skill')}</th><th scope="col">{t('admin.skills.col.version')}</th>
            <th scope="col">{t('admin.skills.col.state')}</th><th scope="col">{t('admin.people.col.actions')}</th></tr></thead>
          <tbody>{data.skills.flatMap(skill => skill.versions.map(version => <tr key={version.pin}>
            <td data-label={t('admin.skills.col.skill')}><div className="skills-who"><strong dir="ltr">{skill.name}</strong><span>{version.description}</span></div></td>
            <td data-label={t('admin.skills.col.version')}><div className="skills-who"><code dir="ltr">{short(version.pin)}</code>
              <span className="skills-meta">{t('admin.skills.savedBy', { who: version.created_by, when: version.created_at ? utcTime(language, version.created_at) : '' })}</span></div></td>
            <td data-label={t('admin.skills.col.state')}><span className="skills-chips">
              {version.live && <Badge tone="success" mark>{t('admin.skills.liveNow')}</Badge>}
              {version.on !== version.live && <Badge tone="warning">{t(version.on ? 'admin.skills.onAtStart' : 'admin.skills.offAtStart')}</Badge>}
              {!version.on && !version.live && <Badge>{t('admin.skills.kept')}</Badge>}</span></td>
            <td data-label={t('admin.people.col.actions')}><div className="skills-actions">
              {version.on ? <Button disabled={busy} onClick={() => void retire(skill.name, skill.versions.map(item => item.pin))}>
                <Trash2 aria-hidden="true" strokeWidth={1.75} />{t('admin.skills.retire')}</Button>
                : <Button variant="primary" disabled={busy} onClick={() => void activate(skill.name, version.pin, skill.versions.map(item => item.pin))}>
                  <Upload aria-hidden="true" strokeWidth={1.75} />{t('admin.skills.activate')}</Button>}
              <Button variant="quiet" onClick={() => void edit(version.pin)}>{t('admin.skills.edit')}</Button></div></td>
          </tr>))}</tbody></table></div>}
    </section>

    {data.history.length > 0 && <section aria-labelledby="skills-history"><h2 id="skills-history">{t('admin.skills.history')}</h2>
      <ul className="skills-history">{data.history.map(item => <li key={item.revision}>
        <History aria-hidden="true" strokeWidth={1.75} />
        <span>{t('admin.skills.set', { revision: item.revision, count: item.pins.length, off: item.disabled.length,
          who: item.updated_by ?? '', when: item.updated_at ? utcTime(language, item.updated_at) : '' })}</span>
        <Button disabled={busy} onClick={() => void switchTo({ pins: item.pins, disabled: item.disabled }, t('admin.skills.rolledBack', { revision: item.revision }))}>
          <RotateCcw aria-hidden="true" strokeWidth={1.75} />{t('admin.skills.rollBack')}</Button>
      </li>)}</ul></section>}

    <SkillEditor key={editorKey} initial={draft} preview={data.preview}
      onSaved={name => { setNotice({ kind: 'ok', text: t('admin.skills.saved', { name }) }); setDraft(null); setEditorKey(key => key + 1); void refresh(); }}
      onRefused={failure => setNotice(refusal(failure))} />
  </div>;
}

function SkillEditor({ initial, preview, onSaved, onRefused }: {
  initial: { skill_md: string; files: DraftFile[] } | null; preview: BrainSkills['preview'];
  onSaved: (name: string) => void; onRefused: (failure: unknown) => void;
}) {
  const t = useText();
  const [skillMd, setSkillMd] = useState(initial?.skill_md ?? '');
  const [files, setFiles] = useState(initial?.files ?? []);
  const [check, setCheck] = useState<{ result: SkillCheck; text: string } | null>(null);
  const [busy, setBusy] = useState(false);
  const draft = () => ({ skill_md: skillMd, files: Object.fromEntries(files.filter(item => item.path.trim()).map(item => [item.path.trim(), item.text])) });
  const current = JSON.stringify(draft());
  const checked = check !== null && check.text === current;

  async function validate() {
    setBusy(true);
    try { setCheck({ result: await brainSkillsClient.validate(draft()), text: current }); }
    catch (failure) { onRefused(failure); }
    finally { setBusy(false); }
  }
  async function save() {
    setBusy(true);
    try { onSaved((await brainSkillsClient.save(draft())).name); }
    catch (failure) { onRefused(failure); }
    finally { setBusy(false); }
  }
  const shown = checked ? check.result.preview : preview;
  return <section aria-labelledby="skills-editor" className="skills-editor"><h2 id="skills-editor">{t('admin.skills.editor')}</h2>
    <p className="ui-secondary">{t('admin.skills.editorNote')}</p>
    <p className="ui-secondary" data-testid="skills-limits">{t('admin.skills.checksLimit')}</p>
    <Field label={t('admin.skills.skillMd')} hint={t('admin.skills.skillMdHint')}>
      {(id, hint) => <textarea id={id} aria-describedby={hint} dir="ltr" className="skills-text" rows={14} value={skillMd}
        onChange={event => setSkillMd(event.target.value)} spellCheck={false} />}
    </Field>
    {files.map((file, index) => <div className="skills-file" key={file.id}>
      <Field label={t('admin.skills.filePath')} hint={t('admin.skills.filePathHint')}>
        {(id, hint) => <input id={id} aria-describedby={hint} dir="ltr" value={file.path}
          onChange={event => setFiles(files.map((item, at) => at === index ? { ...item, path: event.target.value } : item))} />}
      </Field>
      <Field label={t('admin.skills.fileText')}>
        {id => <textarea id={id} dir="ltr" className="skills-text" rows={6} value={file.text}
          onChange={event => setFiles(files.map((item, at) => at === index ? { ...item, text: event.target.value } : item))} />}
      </Field>
      <Button variant="quiet" onClick={() => setFiles(files.filter((_, at) => at !== index))}>{t('admin.skills.removeFile')}</Button>
    </div>)}
    <div className="skills-actions">
      <Button variant="quiet" onClick={() => setFiles([...files, { id: nextFileId(), path: 'references/', text: '' }])}><FilePlus aria-hidden="true" strokeWidth={1.75} />{t('admin.skills.addFile')}</Button>
      <Button disabled={busy || !skillMd.trim()} aria-busy={busy || undefined} onClick={() => void validate()}><ShieldCheck aria-hidden="true" strokeWidth={1.75} />{t('admin.skills.validate')}</Button>
      <Button variant="primary" disabled={busy || !checked || !check?.result.ok} onClick={() => void save()}>{t('admin.skills.save')}</Button>
    </div>
    {checked && (check.result.ok
      ? <p role="status" className="skills-notice skills-notice--ok"><CircleCheck aria-hidden="true" strokeWidth={1.75} />{t('admin.skills.passed', { name: check.result.name, words: check.result.body_words })}</p>
      : <div role="alert" className="skills-findings"><p><CircleAlert aria-hidden="true" strokeWidth={1.75} />{t('admin.skills.refused', { count: check.result.findings.length })}</p>
        <Findings findings={check.result.findings} /></div>)}
    {checked && check.result.cautions.length > 0 && <ul className="skills-cautions" aria-label={t('admin.skills.cautions')}>
      {check.result.cautions.map((item, index) => <li key={index}><code dir="ltr">{item.path}:{item.line}</code> {item.what}</li>)}</ul>}
    <div className="skills-preview">
      <h3>{t('admin.skills.preview')}</h3>
      <p className="ui-secondary nums">{t('admin.skills.size', { chars: shown.chars, budget: shown.budget, count: shown.count, max: shown.max })}</p>
      <pre dir="ltr" data-testid="skills-preview">{shown.lines.join('\n')}</pre>
    </div>
  </section>;
}

/** Each refusal of the checks: the file and line, and the host's fixed sentence (never the matched text). */
function Findings({ findings }: { findings: SkillFinding[] }) {
  return <ul>{findings.map((finding, index) => <li key={`${finding.path}:${finding.line}:${finding.rule}:${index}`}>
    <code dir="ltr">{finding.path}{finding.line ? `:${finding.line}` : ''}</code> {finding.message}</li>)}</ul>;
}
