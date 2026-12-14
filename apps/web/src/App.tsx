import {useCallback, useEffect, useMemo, useRef, useState} from 'react';
import {Share2} from 'lucide-react';
import {api, ApiError, eventsUrl, onSession, type SteerResult} from './api';
import {buildEmail, emlFile, emlName} from './email';
import {applyEvent, emptyRun, fromRecord, TERMINAL, withSchedule} from './runState';
import {AccountDialog} from './components/AccountDialog';
import {LocalFilesDialog, type PendingFile} from './components/Attachments';
import {LogDialog} from './components/LogDialog';
import {ShareCaseDialog} from './components/cases/ShareCaseDialog';
import {Button} from './components/ui/button';
import {RuntimeBadge} from './components/Badges';
import {Composer} from './components/Composer';
import {Conversation} from './components/Conversation';
import {DropZone} from './components/DropZone';
import {EmptyState} from './components/EmptyState';
import {EvidenceDrawer} from './components/EvidenceDrawer';
import {LoginScreen} from './components/LoginScreen';
import {QuickEmpty, QuickHeader, QuickHistory} from './components/QuickPanel';
import {SettingsDialog} from './components/SettingsDialog';
import {SteerContext, type SteerActions} from './components/Steering';
import {SignInBar, useSignInWatch} from './components/SignInBar';
import {SystemsContext} from './components/SystemsStage';
import {Sidebar} from './components/Sidebar';
import {WizardSprite} from './components/WizardSprite';
import {dropToHost, onHost, toHost, type DroppedFile} from './host';
import {cn} from './lib/utils';
import {setSignIn} from './portalSignIn';
import {autoSystems, choosable, conversationChoice, conversationOutput, withFiles} from './systems';
import {wizardAnimation} from './wizard';
import type {Attachment, Bootstrap, Cadence, ConversationSummary, EvidenceSummary, GeminiAccount, LocalFile, ModelAccounts, Output, PortalSignInState, RunEvent, RunView, Schedule, SteerReason,
  SystemRequest, TimelineItem} from './types';
import {ModelNameContext, needsSignIn} from './models';

/** Make a PowerPoint under an analysis: the follow-up that turns it into a presentation (Gemini asks the storyline first). */
const PRESENTATION_REQUEST = 'Turn this analysis into a PowerPoint presentation.';

const LAST = 'wizard-conversation';
const HISTORY = 'wizard-quick-history';     // the panel's history beside the chat: 'hidden' once the person hides it
const WIDE = '(min-width: 640px)';          // a panel this wide keeps its history beside the chat; a narrower one over it
const SETUP = 'wizard-quick-setup';         // 'shown' once Quick setup opened by itself on this PC's first start

function useWide(): boolean {
  const [wide, setWide] = useState(() => typeof matchMedia !== 'function' || matchMedia(WIDE).matches);
  useEffect(() => {
    if (typeof matchMedia !== 'function') return;
    const query = matchMedia(WIDE), change = () => setWide(query.matches);
    query.addEventListener('change', change);
    return () => query.removeEventListener('change', change);
  }, []);
  return wide;
}

/** `compact`: the view WizardBar shows in its panel under the button at the top of the screen (/quick). */
export function App({compact = false}: {compact?: boolean}) {
  const [boot, setBoot] = useState<Bootstrap | null>(null);
  const [fatal, setFatal] = useState<string | null>(null);
  const [conversations, setConversations] = useState<ConversationSummary[]>([]);
  const [currentId, setCurrentId] = useState<string | null>(null);
  const [runs, setRuns] = useState<RunView[]>([]);
  const [draft, setDraft] = useState('');
  /** The systems picker for this conversation: null is Auto. */
  const [chosen, setChosen] = useState<string[] | null>(null);
  // The composer's Output (analysis or PowerPoint), kept per conversation like the systems picker.
  const [output, setOutput] = useState<Output>('analysis');
  const [notice, setNotice] = useState<string | null>(null);
  const [drawer, setDrawer] = useState<{items: EvidenceSummary[]; focus: string | null} | null>(null);
  // The desktop panel's history (owner, 6 Nov 2026): beside the chat unless hidden, or over it on a narrow panel.
  const wide = useWide();
  const [historyShown, setHistoryShown] = useState(() => { try { return localStorage.getItem(HISTORY) !== 'hidden'; } catch { return true; } });
  const [historyOver, setHistoryOver] = useState(false);
  const [accountOpen, setAccountOpen] = useState(false);
  const [logOpen, setLogOpen] = useState(false);
  const [files, setFiles] = useState<PendingFile[]>([]);
  const [sharing, setSharing] = useState(false);
  const [localOpen, setLocalOpen] = useState(false);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [settingsSetup, setSettingsSetup] = useState(false);  // Settings opens on Quick setup
  const streams = useRef(new Map<string, EventSource>());
  const refollows = useRef(new Map<string, number>());
  const [focusTick, setFocusTick] = useState(0);
  const [answersEnded, setAnswersEnded] = useState(0);  // the portals' sign-in is read again after each answer
  const [entering, setEntering] = useState(false);
  const questions = useRef(new Map<string, string>());
  const reopen = useRef<() => void>(() => undefined);
  const moved = useRef(0);  // counts the person's own moves (a new question, a chat opened, a question asked)

  const settle = useCallback((key: string, attempt: Promise<{attachment: Attachment}>) => {
    attempt.then(({attachment}) => setFiles(prev => prev.map(f => (f.key === key
      ? {...f, attachment, state: attachment.status === 'ok' ? 'ok' : 'failed', note: attachment.note} : f))))
      .catch((e: unknown) => setFiles(prev => prev.map(f => (f.key === key
        ? {...f, state: 'failed', note: e instanceof Error ? e.message : 'The file could not be read.'} : f))));
  }, []);
  const addFiles = useCallback((chosen: File[]) => {
    for (const file of chosen.slice(0, 5)) {
      const key = `${file.name}-${Date.now()}-${Math.random().toString(36).slice(2, 7)}`;
      setFiles(prev => [...prev, {key, filename: file.name, state: 'reading'}]);
      settle(key, api.upload(file));
    }
  }, [settle]);
  const attachPath = useCallback((path: string, filename: string) => {
    const key = `${path}-${Date.now()}`;
    setFiles(prev => [...prev, {key, filename, state: 'reading'}]);
    settle(key, api.attachLocal(path));
  }, [settle]);
  const addLocal = useCallback((file: LocalFile) => attachPath(file.path, file.name), [attachPath]);
  /** Files dropped on the button at the top of the screen (or on this page in its panel): WizardBar has allowed Wizard
   *  to read each where it is. */
  const addDropped = useCallback((dropped: DroppedFile[]) => {
    for (const file of dropped) {
      if (file.error) setFiles(prev => [...prev, {key: `${file.path}-${Date.now()}`, filename: file.name, state: 'failed', note: file.error}]);
      else attachPath(file.path, file.name);
    }
  }, [attachPath]);
  const drop = useCallback((dropped: File[]) => { if (!dropToHost(dropped)) addFiles(dropped); }, [addFiles]);
  const removeFile = useCallback((key: string) => {
    setFiles(prev => {
      const found = prev.find(f => f.key === key);
      if (found?.attachment) void api.removeAttachment(found.attachment.id).catch(() => undefined);
      return prev.filter(f => f.key !== key);
    });
  }, []);

  const refreshConversations = useCallback(async () => { try { setConversations((await api.conversations()).conversations); } catch { /* keep list */ } }, []);
  const loadBoot = useCallback(async () => {
    try { setBoot(await api.bootstrap()); } catch (e) { setFatal(e instanceof Error ? e.message : 'Wizard could not start.'); }
  }, []);

  const follow = useCallback((runId: string, after: number, parentId: string | null) => {
    streams.current.get(runId)?.close();
    const source = new EventSource(eventsUrl(runId, after));
    streams.current.set(runId, source);
    source.onopen = () => refollows.current.delete(runId);
    source.onmessage = message => {
      const event = JSON.parse(message.data) as RunEvent;
      setRuns(prev => prev.map(r => (r.id === runId ? applyEvent(r, event) : r)));
      // The check before this answer: the yellow bar at the top and the stage show which portals ended the sign-in.
      if (event.type === 'portal_sign_in') setSignIn(event.payload as PortalSignInState);
      if (TERMINAL.has(event.type)) {
        source.close(); streams.current.delete(runId);
        setAnswersEnded(n => n + 1);
        if (!parentId) toHost({type: 'finished', runId, question: questions.current.get(runId) ?? '', ok: event.type === 'run_finished'});
        void refreshConversations();
        if (parentId) void api.run(parentId).then(record => setRuns(prev => prev.map(r => (r.id === parentId ? {...fromRecord(record), timeline: r.timeline, check: r.check} : r)))).catch(() => undefined);
      }
    };
    source.onerror = () => {
      if (source.readyState === EventSource.CLOSED) {
        streams.current.delete(runId);
        void api.run(runId).then(record => {
          setRuns(prev => prev.map(r => (r.id === runId ? fromRecord(record) : r)));
          // The stream was refused (a lapsed session, renewed by api.run) while the answer goes on: follow the rest.
          const tries = (refollows.current.get(runId) ?? 0) + 1;
          if (record.active && tries <= 3) {
            refollows.current.set(runId, tries);
            setTimeout(() => { if (!streams.current.has(runId)) follow(runId, Math.max(0, ...record.events.map(e => e.seq)), parentId); }, 1000 * tries);
          }
        }).catch(() => undefined);
      }
    };
  }, [refreshConversations]);

  const loadConversation = useCallback(async (id: string) => {
    moved.current++;
    const data = await api.conversation(id);
    streams.current.forEach(s => s.close()); streams.current.clear();
    setCurrentId(id); localStorage.setItem(LAST, id);
    const views = data.runs.map(fromRecord);
    views.forEach(v => questions.current.set(v.id, v.question));
    setRuns(views);
    setChosen(conversationChoice(views));
    setOutput(conversationOutput(views));
    for (const record of data.runs) if (record.active) follow(record.id, Math.max(0, ...record.events.map(e => e.seq)), record.parent_run_id);
  }, [follow]);

  /** The desktop panel opens on the person's latest analysis (owner, 6 Nov 2026: "Should default to opening latest
   *  chat"): the newest in the server's list, wherever it was asked (the panel, the full window, the prompt queue). */
  const openLatest = useCallback(async () => {
    const at = moved.current;
    let list: ConversationSummary[];
    try { list = (await api.conversations()).conversations; } catch { return; }
    setConversations(list);
    // Only if the person has not moved on meanwhile (a new question, another chat, a question asked).
    if (list[0] && moved.current === at) await loadConversation(list[0].id).catch(() => undefined);
  }, [loadConversation]);

  useEffect(() => { void loadBoot(); }, [loadBoot]);
  // A session lapses after hours without Wizard (WizardBar keeps this page open for days, through sleep): sign in
  // again as the same person without asking, as the desktop app signs in at start. Otherwise show sign-in.
  const signedInAs = boot?.auth.mode === 'fixture' ? boot.identity?.id : undefined;
  useEffect(() => onSession({renew: signedInAs ? async () => { await api.login(signedInAs); } : null,
    signedOut: () => void loadBoot()}), [signedInAs, loadBoot]);
  useEffect(() => {
    if (!boot?.identity) return;
    // "Open in a full window" from the compact view links here with ?c=<conversation>.
    const linked = new URLSearchParams(location.search).get('c');
    if (linked) history.replaceState(null, '', location.pathname);
    if (compact && !linked) { void openLatest(); return; }
    void refreshConversations();
    const last = linked ?? localStorage.getItem(LAST);
    if (last) void loadConversation(last).catch(() => localStorage.removeItem(LAST));
  }, [boot?.identity?.id]); // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => () => { streams.current.forEach(s => s.close()); }, []);
  // A new install (owner, 13 Nov 2026: "When someone downloads wizard, there should be a quick setup"): the first time
  // Wizard opens on this PC with no Gemini sign-in yet, Quick setup opens by itself, once. It stays at the top of Settings.
  useEffect(() => {
    if (!boot?.identity || !boot.settings_editable || !needsSignIn(boot) || boot.gemini_account?.link_note) return;
    try {
      if (localStorage.getItem(SETUP)) return;
      localStorage.setItem(SETUP, 'shown');
    } catch { return; }  // no storage: never open it by itself, so it cannot open on every start
    setSettingsSetup(true); setSettingsOpen(true);
  }, [boot?.identity?.id]); // eslint-disable-line react-hooks/exhaustive-deps

  const busy = runs.some(r => r.status === 'running' || r.status === 'queued');
  const dialogOpen = !!drawer || accountOpen || logOpen || localOpen || settingsOpen;
  useEffect(() => { toHost({type: 'busy', busy}); }, [busy]);
  // The button at the top of the screen acts out what the wizard on the page acts out.
  const working = [...runs].reverse().find(r => r.status === 'running' || r.status === 'queued');
  const activity = working ? wizardAnimation(working) : null;
  useEffect(() => { if (activity) toHost({type: 'activity', animation: activity}); }, [activity]);
  useEffect(() => onHost(message => {
    if (message.type === 'focus') { setFocusTick(t => t + 1); setEntering(true); if (compact) reopen.current(); }
    if (message.type === 'open-settings') { setSettingsSetup(!!message.setup); setSettingsOpen(true); }
    if (message.type === 'attach') addDropped(message.files);
  }), [addDropped]);
  useEffect(() => {
    if (!entering) return;
    const timer = setTimeout(() => setEntering(false), 700);
    return () => clearTimeout(timer);
  }, [entering, focusTick]);
  useEffect(() => {
    if (!compact) return;
    const keydown = (e: KeyboardEvent) => {
      if (e.key !== 'Escape' || dialogOpen || e.defaultPrevented) return;
      if (historyOver) setHistoryOver(false); else toHost({type: 'hide'});  // a history open over the chat closes first
    };
    window.addEventListener('keydown', keydown);
    return () => window.removeEventListener('keydown', keydown);
  }, [compact, dialogOpen, historyOver]);
  const available = useMemo(() => choosable(boot?.systems ?? []), [boot?.systems]);
  useSignInWatch(!!boot?.identity && (boot.systems ?? []).some(s => s.kind === 'portal'), answersEnded + focusTick);
  const ask = useCallback(async (question: string, systems: string[] | null = chosen, wanted: Output = output) => {
    moved.current++;
    setNotice(null);
    try {
      const ready = files.filter(f => f.state === 'ok' && f.attachment).map(f => f.attachment!.id);
      const using = ready.length ? withFiles(systems, available) : systems;
      const started = await api.ask(question, currentId, ready, using, wanted);
      questions.current.set(started.run_id, question);
      if (started.conversation_id !== currentId) { setCurrentId(started.conversation_id); localStorage.setItem(LAST, started.conversation_id); }
      setChosen(using);
      setRuns(prev => [...(started.conversation_id === currentId ? prev : []),
        {...emptyRun(started.run_id, started.conversation_id, question), attachments: started.attachments ?? [], systems: using, output: wanted}]);
      setDraft('');
      files.filter(f => f.state === 'failed' && f.attachment).forEach(f => void api.removeAttachment(f.attachment!.id).catch(() => undefined));
      setFiles([]);
      follow(started.run_id, 0, null);
      void refreshConversations();
    } catch (e) {
      setNotice(e instanceof ApiError && e.loginRequired ? 'You were signed out. Your question is still here: send it again.' : e instanceof Error ? e.message : 'The question could not be sent.');
    }
  }, [available, chosen, currentId, files, follow, output, refreshConversations]);

  /** A note that became the next question (an answer already finished, or a connection that cannot take notes). */
  const followed = useCallback((result: SteerResult) => {
    const next = result.follow_up;
    if (!next) return;
    questions.current.set(next.run_id, next.question);
    setRuns(prev => [...prev, {...emptyRun(next.run_id, next.conversation_id, next.question), systems: next.systems, output: next.output ?? 'analysis'}]);
    follow(next.run_id, 0, null);
    void refreshConversations();
  }, [follow, refreshConversations]);

  const steerRun = useCallback(async (runId: string, note: {text?: string; call_id?: string; reason?: SteerReason}) => {
    setNotice(null);
    try { followed(await api.steer(runId, note)); return true; }
    catch (e) { setNotice(e instanceof Error ? e.message : 'The note could not be sent.'); return false; }
  }, [followed]);

  const choose = useCallback((next: string[] | null) => {
    setChosen(next);
    const running = runs.find(r => r.status === 'running' || r.status === 'queued');
    if (running) void api.setSystems(running.id, next).catch(() => undefined);  // it may have just finished
  }, [runs]);

  const steerActions: SteerActions = useMemo(() => ({
    live: !!boot?.runtime?.steering,
    notThis: async (run: RunView, step: TimelineItem, reason: SteerReason, text: string) => {
      await steerRun(run.id, {text, call_id: step.key, reason});
    },
    remember: async (text: string, runId: string | null) => {
      try { await api.remember(text, runId); setNotice('Wizard will remember this in your next questions. Account → What Wizard remembers lists your notes.'); return true; }
      catch (e) { setNotice(e instanceof Error ? e.message : 'The note could not be kept.'); return false; }
    },
    turnOn: (run: RunView, request: SystemRequest) => {
      // From Auto: every system Auto uses (not the ones kept for when asked), and the one Gemini asked for.
      const next = Array.from(new Set([...(chosen ?? run.systems ?? autoSystems(available)), request.system]));
      if (run.status === 'running' || run.status === 'queued') { choose(next); return; }
      setChosen(next);
      void ask(`Continue with ${request.name} switched on.`, next);
    },
    reply: (_run: RunView, text: string) => { void ask(text); },
    story: (_run: RunView, text: string) => { setOutput('presentation'); void ask(text, chosen, 'presentation'); },
  }), [ask, available, boot?.runtime?.steering, choose, chosen, steerRun]);

  const check = useCallback(async (run: RunView) => {
    try {
      const started = await api.check(run.id);
      setRuns(prev => [...prev, {...emptyRun(started.run_id, started.conversation_id, 'Check my data', 'check'), parentRunId: run.id}]);
      follow(started.run_id, 0, run.id);
    } catch (e) { setNotice(e instanceof Error ? e.message : 'The check could not start.'); }
  }, [follow]);

  const recurring = useCallback(async (run: RunView, cadence: Cadence | null) => {
    try {
      const started = await api.recurring(run.id, cadence);
      setRuns(prev => [...prev, {...emptyRun(started.run_id, started.conversation_id, started.question, 'recurring'), parentRunId: run.id}]);
      follow(started.run_id, 0, run.id);
    } catch (e) { setNotice(e instanceof Error ? e.message : 'Could not start making this recurring.'); }
  }, [follow]);

  /** The person's answer on a recurring-extraction card: only this reaches Metronome. */
  const decide = useCallback(async (run: RunView, schedule: Schedule, action: 'create' | 'dismiss') => {
    const update = (next: Schedule) => setRuns(prev => prev.map(r => (r.id === run.id ? withSchedule(r, next) : r)));
    if (action === 'create') update({...schedule, status: 'creating', error: null});
    try {
      const result = action === 'create' ? await api.createSchedule(schedule.id) : await api.dismissSchedule(schedule.id);
      update(result.schedule);
    } catch (e) {
      update(schedule);
      setNotice(e instanceof Error ? e.message : 'Metronome could not be reached.');
    }
  }, []);

  const email = useCallback(async (run: RunView) => {
    setNotice('Preparing the email…');
    try {
      const report = run.reportId ? await api.report(run.reportId).then(r => r.report, () => null) : null;
      const draft = await buildEmail({question: run.question, answer: run.answer ?? '', visuals: run.visuals,
        evidence: report?.evidence ?? run.evidence, createdAt: run.createdAt, finishedAt: run.finishedAt,
        dataMode: run.dataMode, checkStatus: run.checkStatus, model: report?.runtime.model ?? run.model});
      try {
        await api.emailDraft(run.id, draft.subject, draft.html);
        setNotice('The answer is open in Outlook as a draft. Add the recipient, review it and send it.');
      } catch (e) {
        if (!(e instanceof ApiError) || ![409, 503].includes(e.status)) throw e;
        const link = document.createElement('a');
        link.href = URL.createObjectURL(emlFile(draft));
        link.download = emlName(run.question);
        link.click();
        setTimeout(() => URL.revokeObjectURL(link.href), 60_000);
        setNotice(`${e.message} The email was downloaded instead: open the .eml file to edit and send it in Outlook.`);
      }
    } catch (e) { setNotice(e instanceof Error ? e.message : 'The email could not be prepared.'); }
  }, []);

  const allEvidence = useMemo(() => {
    const seen = new Map<string, EvidenceSummary>();
    runs.forEach(r => r.evidence.forEach(e => seen.set(e.id, e)));
    return Array.from(seen.values());
  }, [runs]);

  const newChat = useCallback(() => { moved.current++; streams.current.forEach(s => s.close()); streams.current.clear(); setCurrentId(null); setRuns([]); setDraft(''); setChosen(null); setOutput('analysis'); localStorage.removeItem(LAST); }, []);
  // Each time the panel opens: a blank question goes back to the latest analysis; an open one stays, its list refreshed.
  reopen.current = () => { if (!currentId && runs.length === 0 && !draft.trim() && files.length === 0) void openLatest(); else void refreshConversations(); };
  const rename = (id: string, title: string) => void api.rename(id, title).then(refreshConversations);
  const remove = (id: string) => void api.remove(id).then(async () => { if (id === currentId) newChat(); await refreshConversations(); });
  const historyOpen = wide ? historyShown : historyOver;
  const toggleHistory = () => {
    if (!wide) { setHistoryOver(v => !v); return; }
    const next = !historyShown;
    setHistoryShown(next);
    try { localStorage.setItem(HISTORY, next ? 'shown' : 'hidden'); } catch { /* kept for this session only */ }
  };

  if (fatal) return <div className="grid min-h-dvh place-items-center p-6 text-sm text-danger" role="alert">{fatal}</div>;
  if (!boot) return <div className="grid min-h-dvh place-content-center justify-items-center gap-2 text-sm text-ink-3"><WizardSprite animation="idle" scale={2} />Loading Wizard…</div>;
  if (boot.auth.login_required || !boot.identity) return <LoginScreen mode={boot.auth.mode} onLogin={() => void loadBoot()} />;

  const runtime = boot.runtime!;
  const accountChanged = (account: GeminiAccount) => { setBoot(b => (b ? {...b, gemini_account: account} : b)); void loadBoot(); };
  const modelsChanged = (models: ModelAccounts) => { setBoot(b => (b ? {...b, models} : b)); void loadBoot(); };
  const synthetic = (boot.data_modes ?? []).includes('SYNTHETIC');
  const blocked = runtime.ready ? null : runtime.reason ?? 'The model is not available.';
  const title = conversations.find(c => c.id === currentId)?.title ?? (compact ? 'Ask Wizard' : 'New analysis');
  const conversation = (empty: React.ReactNode) => (
    <ModelNameContext.Provider value={runtime.name ?? 'Gemini'}><SystemsContext.Provider value={boot.systems ?? []}><SteerContext.Provider value={steerActions}>
      <Conversation runs={runs} busy={busy} empty={empty}
        onEvidence={(run, id) => setDrawer({items: id ? allEvidence : run.evidence, focus: id})}
        onCheck={run => void check(run)} onCancel={run => void api.cancel(run.id)} onRetry={run => void ask(run.question, run.systems)}
        onFeedback={(run, category) => void api.feedback(run.id, category).then(() => setNotice('Thanks — recorded in the evaluation log.'))}
        onEmail={run => void email(run)} onRecurring={(run, cadence) => void recurring(run, cadence)}
        onSchedule={(run, schedule, action) => void decide(run, schedule, action)} canRecur={!!boot.metronome?.enabled}
        onPresentation={() => { setOutput('presentation'); void ask(PRESENTATION_REQUEST, chosen, 'presentation'); }} />
    </SteerContext.Provider></SystemsContext.Provider></ModelNameContext.Provider>
  );
  const composer = (
    <div className={compact ? 'border-t border-line bg-canvas px-3 pb-2 pt-2.5' : 'border-t border-line bg-canvas px-4 pb-3 pt-3 md:px-6'}>
      {notice && <p className="mx-auto mb-2 max-w-[820px] rounded-lg bg-surface px-3 py-2 text-[13px] text-ink-2" role="status">{notice}</p>}
      <Composer busy={busy} draft={draft} onDraftChange={setDraft} onSubmit={question => ask(question)} disabledReason={blocked} focusSignal={focusTick}
        placeholder={compact ? 'Ask Wizard anything' : undefined} systems={available} chosen={chosen} onChoose={choose} output={output} onOutput={setOutput}
        models={boot.models} onModels={modelsChanged} onAccount={() => setAccountOpen(true)}
        steer={working ? {live: !!runtime.steering, onSteer: async text => { if (await steerRun(working.id, {text})) setDraft(''); }} : null}
        files={files} onFiles={addFiles} onRemoveFile={removeFile} onLocal={boot.attachments?.from_this_pc ? () => setLocalOpen(true) : undefined} />
    </div>
  );
  const overlays = <>
    <EvidenceDrawer conversationId={currentId} open={!!drawer} focus={drawer?.focus ?? null} items={drawer?.items ?? []} onClose={() => setDrawer(null)} />
    <LogDialog open={logOpen} onClose={() => setLogOpen(false)} />
    <ShareCaseDialog conversationId={currentId} open={sharing} onClose={() => setSharing(false)} />
    <LocalFilesDialog open={localOpen} onClose={() => setLocalOpen(false)} onPick={addLocal} />
    <DropZone onDrop={drop} disabled={!!blocked || files.length >= 5} />
    <AccountDialog open={accountOpen} boot={boot} onClose={() => setAccountOpen(false)} onChanged={accountChanged} onModels={modelsChanged} />
    {boot.settings_editable && <SettingsDialog open={settingsOpen} onClose={() => { setSettingsOpen(false); setSettingsSetup(false); }}
      onSaved={() => void loadBoot()} boot={boot} onAccount={accountChanged} setup={settingsSetup} />}
  </>;

  if (compact) return (
    <div className={cn('flex h-dvh w-screen flex-col overflow-hidden bg-page', entering && 'panel-enter')} data-testid="quick">
      <QuickHeader boot={boot} title={title} conversationId={currentId} synthetic={synthetic} history={historyOpen} onHistory={toggleHistory}
        onNew={newChat} onAccount={() => setAccountOpen(true)} onSettings={boot.settings_editable ? () => setSettingsOpen(true) : undefined} />
      <SignInBar compact />
      <div className="relative flex min-h-0 flex-1">
        {historyOpen && <QuickHistory conversations={conversations} currentId={currentId} overlay={!wide} onRename={rename} onDelete={remove}
          onSelect={id => { setHistoryOver(false); void loadConversation(id); }} onClose={() => setHistoryOver(false)} />}
        <div className="flex min-w-0 flex-1 flex-col">
          {conversation(<QuickEmpty boot={boot} greeting={focusTick} onAccount={() => setAccountOpen(true)} onPick={q => { if (!blocked) void ask(q); else setDraft(q); }} />)}
          {composer}
        </div>
      </div>
      {overlays}
    </div>
  );

  return (
    <div className="flex h-dvh w-screen overflow-hidden bg-page">
      <Sidebar boot={boot} conversations={conversations} currentId={currentId} onNew={newChat}
        onSelect={id => void loadConversation(id)} onRename={rename} onDelete={remove}
        busy={busy} onAccount={() => setAccountOpen(true)} onLog={() => setLogOpen(true)}
        onSettings={boot.settings_editable ? () => setSettingsOpen(true) : undefined} onLogout={() => void api.logout().then(() => { localStorage.removeItem(LAST); void loadBoot(); })}
        onAsk={text => setDraft(text)} />
      <main className="flex min-w-0 flex-1 flex-col">
        <div className="flex flex-wrap items-center gap-2 border-b border-line bg-canvas px-4 py-2.5 md:px-6">
          <h2 className="mr-2 truncate text-[14px] font-semibold" data-testid="conversation-title">{title}</h2>
          {runtime.kind === 'replay' && <RuntimeBadge kind={runtime.kind} label={runtime.label} />}
          {synthetic && <span className="inline-flex items-center gap-1 rounded-full border border-warn-line bg-warn-soft px-2 py-0.5 text-[11.5px] font-semibold text-warn" data-testid="synthetic-banner">SYNTHETIC DATA</span>}
          {boot.developer_mode && boot.site?.enabled && currentId && runs.some(r => r.status === 'succeeded' && (r.kind === 'ask' || r.kind === 'check')) && (
            <Button variant="outline" size="xs" className="ml-auto" onClick={() => setSharing(true)} data-testid="share-case-open"><Share2 />Share as case</Button>
          )}
        </div>
        <SignInBar />
        {conversation(<EmptyState suggestions={boot.suggestions} synthetic={synthetic} onPick={q => { if (!blocked) void ask(q); else setDraft(q); }} />)}
        {composer}
      </main>
      {overlays}
    </div>
  );
}
