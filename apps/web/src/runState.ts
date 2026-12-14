import type {Attachment, Deck, PersonQuestion, PortalSignInState, RunEvent, RunKind, RunOutcome, RunRecord, RunView, Schedule, Steer, StorylineQuestion, SystemRequest, TimelineItem} from './types';

const REASON_WORDS: Record<string, string> = {table: 'Wrong table', filter: 'Wrong filter', period: 'Wrong period', other: 'Not this'};

/** A note as the timeline shows it: the step it is about, then the person's words. */
export function steerLabel(steer: Steer): string {
  const about = steer.about ? `${REASON_WORDS[steer.reason ?? 'other']}: ${steer.about.label ?? 'a step'}` : '';
  return [about, steer.text].filter(Boolean).join(' · ');
}

export const TERMINAL = new Set(['run_finished', 'run_failed']);

export function emptyRun(id: string, conversationId: string, question: string, kind: RunKind = 'ask'): RunView {
  return {id, conversationId, kind, question, status: 'queued', runtime: 'replay', runtimeLabel: '', model: '', modelName: null,
    eco: null, turn: null, writtenBy: null, usage: {}, timeline: [],
    streamText: '', answer: null, visuals: [], evidence: [], check: null, checkStatus: 'NOT_CHECKED', checkSummary: null,
    dataMode: null, reportId: null, error: null, warnings: [], lastSeq: 0, attachments: [], schedules: [],
    systems: null, steers: [], systemRequests: [], questions: [], storylines: [], decks: [], output: 'analysis', signIn: null, outcome: null,
    createdAt: new Date().toISOString(),
    startedAt: null, finishedAt: null, parentRunId: null, diagnostics: []};
}

/** Apply one observed run event. Pure: the same reducer rebuilds a stored run and follows a live one. */
export function applyEvent(run: RunView, event: RunEvent): RunView {
  if (event.seq <= run.lastSeq) return run;
  const p = event.payload;
  const next: RunView = {...run, lastSeq: event.seq};
  switch (event.type) {
    case 'run_started':
      return {...next, status: 'running', runtime: p.runtime, runtimeLabel: p.runtime_label, model: p.model, startedAt: event.ts,
        modelName: p.name ? String(p.name) : next.modelName, eco: p.eco && typeof p.eco === 'object' ? p.eco : null};
    case 'model_turn':
      return {...next, turn: {phase: p.phase, by: String(p.by ?? ''), model: p.model, alone: !!p.alone}};
    case 'model_usage': {
      const provider = String(p.provider ?? 'gemini');
      const kept = next.usage[provider] ?? {input: 0, cached: 0, output: 0, units: 0, steps: 0};
      const cost = typeof p.cost_usd === 'number' ? (kept.cost_usd ?? 0) + p.cost_usd : kept.cost_usd;
      return {...next, usage: {...next.usage, [provider]: {...kept, input: kept.input + Number(p.input ?? 0), cached: kept.cached + Number(p.cached ?? 0),
        output: kept.output + Number(p.output ?? 0), steps: kept.steps + (Number(p.input ?? 0) || Number(p.output ?? 0) ? 1 : 0), units: Number(p.units ?? kept.units), model: p.model ?? kept.model,
        budget: p.budget ?? kept.budget, ...(cost !== undefined ? {cost_usd: cost} : {})}}};
    }
    case 'eco_answer_failed':
      return {...next, streamText: ''};
    case 'agent_session':
      return {...next, model: p.model ?? next.model};
    case 'status':
      return {...next, timeline: [...next.timeline, {key: `s${event.seq}`, kind: 'status', label: String(p.message)}]};
    case 'text_delta':
      return {...next, streamText: next.streamText + String(p.text ?? '')};
    case 'note':
      // A plan arrives while nothing is being written; findings and ordinary notes take what was streamed so far.
      return {...next, streamText: p.role === 'plan' ? next.streamText : '', timeline: [...next.timeline, {key: `n${event.seq}`, kind: 'note',
        label: String(p.text), ...(p.role ? {role: p.role, by: p.by ? String(p.by) : undefined} : {})}]};
    case 'tool_started': {
      const item: TimelineItem = {key: String(p.call_id), kind: 'tool', label: String(p.label), state: 'running', name: p.name,
        category: p.category, at: event.ts, args: p.arguments && typeof p.arguments === 'object' ? p.arguments : undefined};
      return {...next, timeline: [...next.timeline, item]};
    }
    case 'tool_finished':
      return {...next,
        evidence: p.evidence ? [...next.evidence.filter(e => e.id !== p.evidence.id), p.evidence] : next.evidence,
        timeline: next.timeline.map(item => item.key === String(p.call_id) && item.kind === 'tool'
          ? {...item, state: p.ok ? 'ok' : 'error', summary: String(p.summary ?? ''), evidence: p.evidence, durationMs: p.duration_ms} : item)};
    case 'visual_added':
      return {...next, visuals: [...next.visuals.filter(v => v.id !== p.visual.id), p.visual]};
    case 'schedule_proposed':
      return withSchedule(next, p.schedule as Schedule);
    case 'steer': {
      const steer = p.steer as Steer;
      return {...next, steers: [...next.steers.filter(s => s.id !== steer.id), steer],
        timeline: [...next.timeline, {key: `steer-${steer.id}`, kind: 'steer', label: steerLabel(steer), state: steer.state === 'read' ? 'ok' : 'running', at: event.ts}]};
    }
    case 'steer_read':
      return {...next, steers: next.steers.map(s => (s.id === p.steer_id ? {...s, state: 'read'} : s)),
        timeline: next.timeline.map(item => (item.key === `steer-${p.steer_id}` ? {...item, state: 'ok'} : item))};
    case 'systems_changed':
      return {...next, systems: Array.isArray(p.systems) ? p.systems.map(String) : null};
    case 'system_requested':
      return {...next, systemRequests: [...next.systemRequests.filter(r => r.system !== p.system), p as SystemRequest]};
    case 'person_asked':
      return {...next, questions: [...next.questions, {question: String(p.question ?? ''),
        options: Array.isArray(p.options) ? p.options.map(String) : [], why: p.why ? String(p.why) : null} as PersonQuestion]};
    case 'storylines_proposed':
      return {...next, storylines: [...next.storylines, {question: String(p.question ?? ''), why: p.why ? String(p.why) : null,
        storylines: Array.isArray(p.storylines) ? p.storylines.map((s: Record<string, unknown>) => ({title: String(s.title ?? ''),
          arc: Array.isArray(s.arc) ? s.arc.map(String) : [], best_for: s.best_for ? String(s.best_for) : null})) : []} as StorylineQuestion]};
    case 'deck_added':
      return {...next, decks: [...next.decks.filter(d => d.id !== p.deck.id), p.deck as Deck]};
    case 'file_made':
      return {...next, attachments: [...next.attachments.filter(a => a.id !== p.attachment.id), p.attachment as Attachment]};
    case 'portal_sign_in':
      return {...next, signIn: p as PortalSignInState};
    case 'check_result':
      return {...next, check: {overall: p.overall, summary: p.summary, claims: p.claims ?? [], replays: p.replays ?? []}};
    case 'warning':
      return {...next, warnings: [...next.warnings, String(p.message)], timeline: [...next.timeline, {key: `w${event.seq}`, kind: 'warning', label: String(p.message)}]};
    case 'diagnostic':
      return {...next, diagnostics: [...next.diagnostics, p as Record<string, unknown>]};
    case 'run_finished':
      return {...next, status: 'succeeded', streamText: '', turn: null, answer: String(p.answer ?? ''), reportId: p.report_id, dataMode: p.data_mode,
        checkStatus: p.check_status ?? 'NOT_CHECKED', checkSummary: p.check_summary ?? null,
        warnings: Array.from(new Set([...next.warnings, ...(p.warnings ?? [])])), finishedAt: event.ts,
        writtenBy: p.written_by ? String(p.written_by) : next.writtenBy,
        outcome: p.outcome && typeof p.outcome === 'object' && typeof p.outcome.state === 'string' ? p.outcome as RunOutcome : null,
        // The run's own totals: a run opened again later has no model_usage events to add up.
        usage: p.usage && typeof p.usage === 'object' && Object.keys(p.usage).length ? p.usage : next.usage};
    case 'run_failed':
      return {...next, status: p.status === 'cancelled' ? 'cancelled' : 'failed', turn: null,
        error: {code: String(p.code), message: String(p.message), details: p.details && typeof p.details === 'object' ? p.details : undefined},
        finishedAt: event.ts, timeline: next.timeline.map(item => item.state === 'running' && item.kind === 'tool' ? {...item, state: 'error', summary: 'Stopped'} : item)};
    default:
      return next;
  }
}

export function fromRecord(record: RunRecord): RunView {
  let view = emptyRun(record.id, record.conversation_id, record.question, record.kind);
  view = {...view, runtime: record.runtime, runtimeLabel: record.runtime_label, model: record.model, createdAt: record.created_at,
    parentRunId: record.parent_run_id, status: record.status, systems: record.systems ?? null, output: record.output ?? 'analysis'};
  for (const event of record.events) view = applyEvent(view, event);
  return {...view, status: record.status, answer: record.answer ?? view.answer, reportId: record.report_id ?? view.reportId,
    dataMode: record.data_mode ?? view.dataMode, checkStatus: record.check_status, checkSummary: record.check_summary,
    visuals: record.visuals.length ? record.visuals : view.visuals, evidence: record.evidence.length ? record.evidence : view.evidence,
    error: record.error_code ? {code: record.error_code, message: record.error_message ?? '', details: view.error?.details} : view.error,
    attachments: record.attachments ?? [], schedules: record.schedules?.length ? record.schedules : view.schedules,
    decks: record.decks?.length ? record.decks : view.decks,
    finishedAt: record.finished_at};
}

/** The run with this schedule added, or replaced by its newer state. */
export function withSchedule(run: RunView, schedule: Schedule): RunView {
  const known = run.schedules.some(s => s.id === schedule.id);
  return {...run, schedules: known ? run.schedules.map(s => (s.id === schedule.id ? schedule : s)) : [...run.schedules, schedule]};
}

/** Error details for a failed run: what the server recorded, or for a run without it (one Wizard restarted under,
 * or from before) what the card knows. */
export function errorDetails(run: RunView): Record<string, string> {
  if (run.error?.details && Object.keys(run.error.details).length) return run.error.details;
  const known: Record<string, string> = {'Error code': run.error?.code ?? 'unknown'};
  if (run.model) known.Model = run.model;
  if (run.runtimeLabel) known.Connection = run.runtimeLabel;
  known.Started = run.createdAt;
  if (run.finishedAt) known.Stopped = run.finishedAt;
  known.Run = run.id;
  return known;
}

/** The decks an answer shows: the newest version of each deck it made or changed. */
export function shownDecks(run: RunView): Deck[] {
  const newest = new Map<string, Deck>();
  for (const deck of run.decks) newest.set(deck.family ?? deck.id, deck);
  return [...newest.values()];
}

export function sourcesConsulted(run: RunView): string[] {
  return Array.from(new Set(run.timeline.filter(t => t.kind === 'tool' && t.state === 'ok' && t.evidence).map(t => t.evidence!.system.toUpperCase())));
}
