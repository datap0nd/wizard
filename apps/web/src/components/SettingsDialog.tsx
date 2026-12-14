import {useEffect, useMemo, useState} from 'react';
import {ArrowRight, CheckCircle2, ChevronDown, Download, KeyRound, Loader2, Lock, LockOpen, PlugZap, RefreshCw, RotateCcw, Sparkles, XCircle} from 'lucide-react';
import {api, ApiError} from '@/api';
import {formatDate} from '@/format';
import {inHost, toHost} from '@/host';
import {cn} from '@/lib/utils';
import {Button} from './ui/button';
import {Dialog, DialogContent} from './ui/dialog';
import {MappingHealthPanel} from './MappingHealth';
import {PortalSignIn} from './PortalSignIn';
import {SourceOrder} from './SourceOrder';
import {PromptQueuePanel} from './PromptQueuePanel';
import {QuickSetup} from './QuickSetup';
import {TasksPanel} from './TasksPanel';
import type {Bootstrap, GeminiAccount, SettingField, SettingsTest, SettingsTestResult, SettingsView, UpdateInfo} from '@/types';

const SOURCES: Record<string, string> = {
  environment: 'Set by an environment variable (locked)', env_file: 'From the .env file', this_pc: 'Set on this PC',
  company: 'From the company settings file', default: 'Default',
};
const TESTS: Record<string, SettingsTest> = {knowledge: 'knowledge', postgres: 'postgres', metronome: 'metronome', dashboards: 'dashboards', nerp: 'nerp', site: 'site'};
/** What a section's test button says: a connection test, finding the dashboards the token reads on the company GitHub,
 *  or checking the feedback token and putting feedback on the Cases site. */
const TEST_LABEL: Record<string, string> = {dashboards: 'Find dashboards', site: 'Turn feedback on'};
const SOURCE_ORDER = 'WIZARD_SOURCE_ORDER';
/** The sections a beginner sees (owner, 19 Nov 2026: "keep tasks and other 'developer' stuff behind a developer mode PIN"):
 *  Portals, for signing in again (its addresses and the maps are the developer's). With Quick setup at the top and Version
 *  and updates below. Every other section, the prompt queue and Tasks need developer mode; a new section does too. */
const EVERYDAY = new Set(['portals']);

/** One settings section, collapsed until the person opens it (owner, 31 Oct 2026: "make every section collapsed by default"). */
function Section({id, title, about, onToggle, children}: {id: string; title: string; about?: string;
  onToggle?: (open: boolean) => void; children: React.ReactNode}) {
  return (
    <details className="group rounded-xl border border-line" data-testid={`settings-${id}`}
      onToggle={onToggle ? e => onToggle(e.currentTarget.open) : undefined}>
      <summary className="flex cursor-pointer list-none items-start gap-2 p-4 [&::-webkit-details-marker]:hidden">
        <div className="flex-1"><h3 className="font-semibold">{title}</h3>{about && <p className="text-xs text-ink-3">{about}</p>}</div>
        <ChevronDown className="mt-0.5 size-4 shrink-0 text-ink-3 transition-transform group-open:rotate-180" aria-hidden />
      </summary>
      <div className="space-y-3 px-4 pb-4">{children}</div>
    </details>
  );
}

type Draft = Record<string, string | null>;
type Result = SettingsTestResult | null;

/** Wait for the local service to stop and come back (it restarts itself about a second after the save). */
export async function waitForRestart(): Promise<void> {
  const started = Date.now();
  let wentDown = false;
  while (Date.now() - started < 90_000) {
    await new Promise(r => setTimeout(r, 1000));
    try {
      await api.health();
      if (wentDown || Date.now() - started > 15_000) return;
    } catch { wentDown = true; }
  }
}

/** The settings the person may change on their own PC: Gemini, the run limits, the knowledge base, the read-only
 * database, the portals and the browser Wizard reads them in, attached files, the proxy, diagnostics. Secrets are write-only: the page learns only whether one is set. Also shows the version and installs updates.
 * Quick setup sits at its top (owner, 13 Nov 2026): with `boot`, a new person's walk through Wizard, the settings file,
 * the Gemini sign-in and the portals; `setup` opens Settings on it. */
export function SettingsDialog({open, onClose, onSaved, boot, onAccount, setup: startInSetup = false}: {open: boolean; onClose: () => void;
  onSaved: () => void; boot?: Bootstrap; onAccount?: (a: GeminiAccount) => void; setup?: boolean}) {
  const [view, setView] = useState<SettingsView | null>(null);
  const [draft, setDraft] = useState<Draft>({});
  const [editingSecret, setEditingSecret] = useState<Record<string, boolean>>({});
  const [error, setError] = useState<string | null>(null);
  const [tasksOpen, setTasksOpen] = useState(false);
  const [healthOpen, setHealthOpen] = useState(false);
  const [promptsOpen, setPromptsOpen] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [tests, setTests] = useState<Record<string, Result | 'running'>>({});
  const [update, setUpdate] = useState<UpdateInfo | 'checking' | null>(null);
  const [setup, setSetup] = useState(false);
  const [pin, setPin] = useState('');
  const [pinError, setPinError] = useState<string | null>(null);
  const [unlocking, setUnlocking] = useState(false);
  const developer = !!view?.developer_mode;

  useEffect(() => {
    if (!open) return;
    setDraft({}); setEditingSecret({}); setError(null); setNotice(null); setTests({}); setSetup(startInSetup && !!boot);
    setPin(''); setPinError(null);
    api.settings().then(setView).catch(e => setError(e instanceof Error ? e.message : 'Settings could not be read.'));
    api.updates().then(setUpdate).catch(() => setUpdate(null));
  }, [open]);
  // The tray's Quick setup… while Settings is already open.
  useEffect(() => { if (open && startInSetup && boot) setSetup(true); }, [startInSetup]); // eslint-disable-line react-hooks/exhaustive-deps

  const changed = useMemo(() => Object.keys(draft), [draft]);
  const value = (f: SettingField) => (f.key in draft ? draft[f.key] ?? '' : f.value ?? '');
  const edit = (key: string, text: string | null) => setDraft(d => ({...d, [key]: text}));

  async function save() {
    if (!changed.length) return;
    setSaving(true); setError(null); setNotice(null);
    try {
      const saved = await api.saveSettings(draft);
      setView(saved); setDraft({}); setEditingSecret({});
      if (saved.apply === 'now') {
        setNotice('Saved. Wizard is restarting to apply the change…');
        await waitForRestart();
        setNotice('Saved and applied.');
      } else if (saved.apply === 'after_run') {
        setNotice('Saved. Wizard restarts to apply the change when the running question, task queue or prompt queue finishes.');
      } else if (saved.apply === 'manual') {
        setNotice('Saved. Restart Wizard to apply it: close its window and run start.ps1 again.');
      } else setNotice('Saved. It applies to your next question.');
      onSaved();
    } catch (e) {
      setError(e instanceof ApiError ? e.message : 'The settings could not be saved.');
    } finally { setSaving(false); }
  }

  async function runTest(section: SettingsTest) {
    setTests(t => ({...t, [section]: 'running'}));
    const values = Object.fromEntries(Object.entries(draft).filter(([k]) => view?.fields.find(f => f.key === k)?.section === section));
    try {
      const result = await api.testSettings(section, values);
      setTests(t => ({...t, [section]: result}));
    }
    catch (e) { setTests(t => ({...t, [section]: {ok: false, message: e instanceof Error ? e.message : 'The test failed.'}})); }
  }

  /** Developer mode: the PIN unlocks every section on this PC until it is turned off again. */
  async function developerMode(on: boolean) {
    setUnlocking(true); setPinError(null);
    try {
      if (on) await api.developerMode(pin.trim()); else await api.leaveDeveloperMode();
      setPin(''); setDraft({}); setEditingSecret({});
      setView(await api.settings());
      onSaved();  // the app reads it again (Share as case)
    } catch (e) {
      setPinError(e instanceof ApiError ? e.message : 'Developer mode could not be changed.');
    } finally { setUnlocking(false); }
  }

  async function checkUpdate() {
    setUpdate('checking');
    try { setUpdate(await api.updates(true)); } catch (e) {
      setUpdate({installed: null, download: '', message: e instanceof Error ? e.message : 'Could not check for updates.'});
    }
  }

  function input(f: SettingField) {
    const disabled = !f.editable || saving;
    const common = 'h-9 w-full rounded-lg border border-line bg-canvas px-3 text-sm outline-none focus:border-line-2 disabled:bg-surface disabled:text-ink-3';
    if (f.secret && f.set && !editingSecret[f.key]) {
      return (
        <div className="flex items-center gap-2">
          <span className="flex h-9 flex-1 items-center gap-2 rounded-lg border border-line bg-surface px-3 text-sm text-ink-2"><KeyRound className="size-3.5" />Saved (hidden)</span>
          {f.editable && <Button size="sm" variant="outline" onClick={() => setEditingSecret(s => ({...s, [f.key]: true}))}>Change</Button>}
        </div>
      );
    }
    if (f.choices.length) {
      return (
        <select value={value(f) || f.placeholder} disabled={disabled} onChange={e => edit(f.key, e.target.value)} aria-label={f.label} className={common}>
          {f.choices.map((c, n) => <option key={c} value={c}>{f.choice_labels?.[n] || c}</option>)}
        </select>
      );
    }
    if (f.number) {  // a limit: typed in its unit (minutes for a run's time limit), checked against its bounds on Save
      return (
        <div className="flex items-center gap-2">
          <input type="number" inputMode={f.number.whole ? 'numeric' : 'decimal'} min={f.number.low} max={f.number.high}
            step={f.number.whole ? 1 : 'any'} value={value(f)} placeholder={f.placeholder} disabled={disabled} aria-label={f.label}
            onChange={e => edit(f.key, e.target.value)} className={cn(common, 'w-32')} data-testid={`setting-${f.key}`} />
          {f.number.unit && <span className="text-[13px] text-ink-2">{f.number.unit}</span>}
        </div>
      );
    }
    return <input type={f.secret ? 'password' : 'text'} value={value(f)} placeholder={f.placeholder} disabled={disabled} aria-label={f.label}
      autoComplete="off" spellCheck={false} onChange={e => edit(f.key, e.target.value)} className={common} data-testid={`setting-${f.key}`} />;
  }

  return (
    <Dialog open={open} onOpenChange={v => { if (!v) onClose(); }}>
      <DialogContent side="right" title={setup ? 'Quick setup' : 'Settings'} description={setup
        ? 'Wizard on this PC, step by step: how it works, the settings file, your Gemini sign-in and the portals.'
        : 'For Wizard on this PC. Secrets are stored encrypted and never shown again.'}>
        {setup && view && boot ? (
          <QuickSetup boot={boot} view={view} onExit={() => setSetup(false)} onFinish={onClose} onAccount={a => onAccount?.(a)}
            waitForRestart={waitForRestart}
            onImported={async () => { try { setView(await api.settings()); } catch { /* the next open reads it */ } onSaved(); }} />
        ) : <>
        <div className="space-y-6 pb-20 text-sm" data-testid="settings-dialog">
          {error && <p className="rounded-lg bg-danger-soft px-3 py-2 text-danger" role="alert">{error}</p>}
          {!view && !error && <p className="text-ink-3">Loading…</p>}
          {view && boot && (
            <button type="button" onClick={() => setSetup(true)} data-testid="quick-setup-open"
              className="flex w-full items-center gap-3 rounded-xl border border-accent-line bg-accent-soft/50 px-4 py-3 text-left hover:bg-accent-soft">
              <Sparkles className="size-5 shrink-0 text-accent" />
              <span className="flex-1"><strong className="block">Quick setup</strong>
                <span className="text-xs text-ink-2">New to Wizard? A few steps: how it works, the company settings file, your Gemini sign-in and the portals.</span></span>
              <ArrowRight className="size-4 shrink-0 text-accent" />
            </button>
          )}
          {view?.company_file && (
            <p className="rounded-lg bg-surface px-3 py-2 text-xs text-ink-2">Company settings file: <strong>{view.company_file.name || 'imported'}</strong>
              {view.company_file.imported_at ? `, imported ${formatDate(view.company_file.imported_at, true)}` : ''}.{developer ? ' What you set here wins over it; clear a field to use the company value again.' : ''}</p>
          )}
          {developer && (
            <p className="flex items-center gap-2 rounded-lg border border-warn-line bg-warn-soft px-3 py-2 text-xs text-ink" data-testid="developer-on">
              <LockOpen className="size-3.5 shrink-0 text-warn" />Developer mode is on: every setting, the prompt queue and Tasks are shown. Turn it off at the bottom.</p>
          )}
          {view?.sections.filter(section => developer || EVERYDAY.has(section.id)).map(section => !developer ? (
            <Section key={section.id} id={section.id} title={section.title} about={section.about}>
              {section.id === 'portals' && <PortalSignIn developer={false} />}
            </Section>
          ) : (
            <Section key={section.id} id={section.id} title={section.title} about={section.about}>
              {TESTS[section.id] && (
                <Button size="xs" variant="outline" onClick={() => void runTest(TESTS[section.id])} disabled={tests[section.id] === 'running'} data-testid={`test-${section.id}`}>
                  {tests[section.id] === 'running' ? <Loader2 className="animate-spin" /> : <PlugZap />}{TEST_LABEL[section.id] ?? 'Test connection'}
                </Button>
              )}
              {tests[section.id] && tests[section.id] !== 'running' && (() => {
                const result = tests[section.id] as SettingsTestResult;
                return <p className={cn('flex items-start gap-1.5 rounded-lg px-3 py-2 text-xs', result.ok ? 'bg-emerald-50 text-emerald-800' : 'bg-danger-soft text-danger')} role="status">
                  {result.ok ? <CheckCircle2 className="mt-px size-3.5 shrink-0" /> : <XCircle className="mt-px size-3.5 shrink-0" />}{result.message}</p>;
              })()}
              <div className="space-y-3">
                {view.fields.filter(f => f.section === section.id).map(f => {
                  const header = (
                    <span className="mb-1 flex items-center gap-2 text-[13px] font-medium">{f.label}
                      <span className="text-[11px] font-normal text-ink-3">{f.key in draft ? 'Changed' : SOURCES[f.source]}</span>
                      {f.editable && f.source === 'this_pc' && !(f.key in draft) && (
                        <button type="button" className="ml-auto inline-flex items-center gap-1 text-[11px] font-normal text-accent hover:underline"
                          onClick={e => { e.preventDefault(); edit(f.key, ''); }}><RotateCcw className="size-3" />{f.company_value ? 'Use company value' : 'Clear'}</button>
                      )}
                    </span>
                  );
                  const help = f.help && <span className="mt-1 block text-[11.5px] text-ink-3">{f.help}</span>;
                  if (f.key === SOURCE_ORDER && view.source_order) {  // a list to arrange, not a line to type
                    return (
                      <div key={f.key} data-testid={`setting-${f.key}`}>
                        {header}{help}
                        <div className="mt-2"><SourceOrder value={value(f)} defaults={view.source_order.default}
                          sources={view.source_order.sources ?? []} maxUse={view.source_order.max_use}
                          disabled={!f.editable || saving} onChange={next => edit(f.key, next)} /></div>
                      </div>
                    );
                  }
                  return <label key={f.key} className="block">{header}{input(f)}{help}</label>;
                })}
              </div>
              {section.id === 'portals' && <PortalSignIn />}
            </Section>
          ))}
          {view && developer && (
            <Section id="prompts" title="Prompt queue" onToggle={setPromptsOpen}
              about="Paste many prompts at once: Wizard asks them one after another, each in a chat of its own, and tries one that fails again up to twice. Run it overnight.">
              <PromptQueuePanel active={promptsOpen} />
            </Section>
          )}
          {view && developer && (
            <Section id="mapping-health" title="Mapping health" onToggle={setHealthOpen}
              about="How well Wizard knows each platform: the reports and datasets by maturity (discovered to verified, stale, blocked), the last verification, how reads went and the failures still open.">
              <MappingHealthPanel active={healthOpen} />
            </Section>
          )}
          {view && developer && (
            <Section id="tasks" title="Tasks" onToggle={setTasksOpen}
              about="Work the Wizard team prepared for Wizard’s model. Run one: it works in a conversation of its own and saves what it produces to the knowledge base.">
              <TasksPanel active={tasksOpen} />
            </Section>
          )}
          {view && (
            <Section id="updates" title="Version and updates"
              about={`Wizard ${view.build.version ?? `${view.version} (development copy)`}${view.build.commit ? ` · ${view.build.commit.slice(0, 12)}` : ''}`}>
              <div className="flex flex-wrap items-center gap-2">
                <Button size="sm" variant="outline" onClick={() => void checkUpdate()} disabled={update === 'checking'}>
                  {update === 'checking' ? <Loader2 className="animate-spin" /> : <RefreshCw />}Check for updates</Button>
                {update && update !== 'checking' && update.available && (inHost()
                  ? <Button size="sm" variant="accent" onClick={() => toHost({type: 'update'})} data-testid="update-now"><Download />Update to {update.latest}</Button>
                  : <a className="inline-flex h-8 items-center gap-1.5 rounded-lg bg-accent px-3 text-[13px] font-medium text-white" href={update.download} target="_blank" rel="noopener noreferrer"><Download className="size-4" />Download {update.latest}</a>)}
                {/* WizardBar checks and downloads with Windows' own connection, which can work where the service's does not. */}
                {update && update !== 'checking' && update.ok === false && inHost() && (
                  <Button size="sm" variant="outline" onClick={() => toHost({type: 'update'})} data-testid="update-with-windows"><Download />Check with Windows</Button>)}
              </div>
              {update && update !== 'checking' && <p className="text-xs text-ink-2" role="status" data-testid="update-message">{update.message}</p>}
            </Section>
          )}
          {view && (
            <Section id="developer" title="Developer mode" about={developer
              ? 'On for this PC: every setting, the prompt queue and Tasks.'
              : 'For the Wizard team: Tasks, the prompt queue and every setting. Asks for the developer PIN.'}>
              {developer ? (
                <Button size="sm" variant="outline" onClick={() => void developerMode(false)} disabled={unlocking || saving} data-testid="developer-off">
                  {unlocking ? <Loader2 className="animate-spin" /> : <Lock />}Turn off developer mode</Button>
              ) : (
                <form className="flex flex-wrap items-center gap-2" onSubmit={e => { e.preventDefault(); if (pin.trim()) void developerMode(true); }}>
                  <input type="password" inputMode="numeric" autoComplete="off" maxLength={32} value={pin} placeholder="Developer PIN"
                    aria-label="Developer PIN" onChange={e => { setPin(e.target.value); setPinError(null); }} data-testid="developer-pin"
                    className="h-9 w-40 rounded-lg border border-line bg-canvas px-3 text-sm outline-none focus:border-line-2" />
                  <Button type="submit" size="sm" variant="outline" disabled={!pin.trim() || unlocking} data-testid="developer-unlock">
                    {unlocking ? <Loader2 className="animate-spin" /> : <LockOpen />}Unlock</Button>
                </form>
              )}
              {pinError && <p className="rounded-lg bg-danger-soft px-3 py-2 text-xs text-danger" role="alert" data-testid="developer-error">{pinError}</p>}
            </Section>
          )}
        </div>
        {view && developer && (
          <div className="sticky bottom-0 -mx-5 flex items-center gap-3 border-t border-line bg-canvas px-5 py-3">
            <p className="min-w-0 flex-1 text-xs text-ink-2" role="status">{notice ?? (changed.length ? `${changed.length} unsaved change${changed.length === 1 ? '' : 's'}` : '')}</p>
            <Button variant="ghost" size="sm" onClick={() => { setDraft({}); setEditingSecret({}); }} disabled={!changed.length || saving}>Discard</Button>
            <Button variant="accent" size="sm" onClick={() => void save()} disabled={!changed.length || saving} data-testid="settings-save">
              {saving && <Loader2 className="animate-spin" />}Save</Button>
          </div>
        )}
        </>}
      </DialogContent>
    </Dialog>
  );
}
