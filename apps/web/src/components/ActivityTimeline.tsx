import {useState} from 'react';
import {AlertTriangle, BookOpen, Calculator, ChartColumn, CheckCircle2, ChevronDown, Clock3, Database, Globe, Loader2, MessageSquareText, Search, ShieldCheck, UserRound, XCircle} from 'lucide-react';
import {clock, spoken} from '@/format';
import {cn} from '@/lib/utils';
import {useModelName, workingWords} from '@/models';
import type {RunView, TimelineItem} from '@/types';
import {PortalSignIn} from './PortalSignIn';
import {NotThis} from './Steering';

function icon(item: TimelineItem) {
  if (item.kind === 'note') return <MessageSquareText />;
  if (item.kind === 'warning') return <AlertTriangle className="text-warn" />;
  if (item.kind === 'status') return <Loader2 />;
  if (item.kind === 'steer') return <UserRound className="text-accent" />;
  const name = item.name ?? '';
  if (name === 'portal_run') return <Globe />;
  if (name.endsWith('run_report')) return <Database />;
  if (name.includes('search') || name.includes('schema') || name.includes('list_sources')) return <Search />;
  if (name.includes('definitions')) return <BookOpen />;
  if (name.includes('calculate')) return <Calculator />;
  if (name.includes('render_visual')) return <ChartColumn />;
  if (name.includes('check_my_data')) return <ShieldCheck />;
  return <Search />;
}

function stateIcon(item: TimelineItem) {
  if (item.kind === 'steer') return item.state === 'ok'
    ? <CheckCircle2 className="size-3.5 text-ok" aria-label="read by Wizard" /> : <Clock3 className="size-3.5 text-ink-3" aria-label="waiting for the current step" />;
  if (item.kind !== 'tool') return null;
  if (item.state === 'running') return <Loader2 className="size-3.5 animate-spin text-accent" aria-label="running" />;
  if (item.state === 'error') return <XCircle className="size-3.5 text-danger" aria-label="failed" />;
  return <CheckCircle2 className="size-3.5 text-ok" aria-label="done" />;
}

/** When the step started in the run, and how long the tool itself took. The gap between one step's end and the next
 *  step's start is Gemini deciding, so a slow run shows whether the time went to the data or to the model. */
function Timing({item, startedAt}: {item: TimelineItem; startedAt: string | null}) {
  if (item.kind !== 'tool' || !item.at || !startedAt) return null;
  const offset = new Date(item.at).getTime() - new Date(startedAt).getTime();
  if (!Number.isFinite(offset)) return null;
  const took = item.durationMs !== undefined ? spoken(item.durationMs) : null;
  return (
    <span className="mt-0.5 shrink-0 text-[11px] tabular-nums text-ink-3" data-testid="step-timing"
      title={`Started ${clock(offset)} into the run${took ? `; the tool took ${took}` : ''}`}>
      {clock(offset)}{took && ` · ${took}`}
    </span>
  );
}

/** Observed actions only: tool calls Wizard executed (with their evidence), Gemini's interim notes, warnings.
 *  Not chain of thought, and nothing is invented to look busy. */
export function ActivityTimeline({run, onEvidence}: {run: RunView; onEvidence: (id: string) => void}) {
  const running = run.status === 'running' || run.status === 'queued';
  const who = useModelName(run);
  const [open, setOpen] = useState<boolean | null>(null);
  const expanded = open ?? false;  // the systems stage above shows the run live; this is the step-by-step record
  const tools = run.timeline.filter(t => t.kind === 'tool');
  const systems = Array.from(new Set(tools.filter(t => t.evidence).map(t => t.evidence!.system.toUpperCase())));
  const summary = running ? (tools.length ? `Working · ${tools.length} step${tools.length === 1 ? '' : 's'} so far` : 'Starting')
    : `${tools.length} step${tools.length === 1 ? '' : 's'}${systems.length ? ` · consulted ${systems.join(', ')}` : ''}`;
  if (!run.timeline.length && !running) return null;
  return (
    <div className="rounded-xl border border-line bg-surface/60" data-testid="timeline">
      <button type="button" onClick={() => setOpen(!expanded)} aria-expanded={expanded}
        className="flex w-full items-center gap-2 px-3 py-2 text-left text-[13px] font-medium text-ink-2 hover:text-ink">
        {running ? <Loader2 className="size-4 animate-spin text-accent" /> : <ShieldCheck className="size-4 text-ink-3" />}
        <span>Step by step</span><span className="font-normal text-ink-3">· {summary}</span>
        <ChevronDown className={cn('ml-auto size-4 transition-transform', expanded && 'rotate-180')} />
      </button>
      {expanded && (
        <ol className="space-y-1 border-t border-line px-3 py-2" aria-live="polite">
          {run.timeline.map(item => (
            <li key={item.key} className="flex items-start gap-2 text-[13px]" data-testid="timeline-item" data-kind={item.kind} data-state={item.state}>
              <span className="mt-0.5 shrink-0 text-ink-3 [&_svg]:size-4">{icon(item)}</span>
              <div className="min-w-0 flex-1">
                <div className={cn('flex flex-wrap items-center gap-1.5', item.kind === 'note' ? 'italic text-ink-2' : 'text-ink')}>
                  <span className="whitespace-pre-wrap break-words">{item.kind === 'steer' ? `You: ${item.label}`
                    : item.role === 'plan' ? <><strong className="not-italic text-ink" data-testid="eco-plan">{item.by ?? 'The model'}’s plan: </strong>{item.label}</>
                    : item.role === 'findings' ? <><strong className="not-italic text-ink" data-testid="eco-findings">What {item.by ?? 'Gemini'} found: </strong>{item.label}</>
                    : item.label}</span>{stateIcon(item)}
                  {item.evidence && <button type="button" onClick={() => onEvidence(item.evidence!.id)} className="rounded bg-accent-soft px-1.5 text-[11px] font-semibold text-accent hover:bg-accent-line/60">{item.evidence.id}</button>}
                </div>
                {item.summary && <p className={cn('text-xs', item.state === 'error' ? 'text-danger' : 'text-ink-3')}>{item.summary}</p>}
                {item.state === 'error' && item.summary?.startsWith('sign_in_required') && <div className="mt-1.5"><PortalSignIn compact /></div>}
                {item.evidence?.access_note && <p className="text-xs text-warn">{item.evidence.access_note}</p>}
                {item.evidence?.warnings?.map(w => <p key={w} className="text-xs text-warn">{w}</p>)}
                <NotThis run={run} item={item} />
              </div>
              <Timing item={item} startedAt={run.startedAt} />
            </li>
          ))}
          {running && <li className="flex items-center gap-2 text-[13px] text-ink-3"><span className="inline-flex gap-1" aria-hidden="true"><i className="size-1.5 animate-pulse rounded-full bg-ink-3" /><i className="size-1.5 animate-pulse rounded-full bg-ink-3 [animation-delay:150ms]" /><i className="size-1.5 animate-pulse rounded-full bg-ink-3 [animation-delay:300ms]" /></span>{workingWords(run, who)}</li>}
        </ol>
      )}
    </div>
  );
}
