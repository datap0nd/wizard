import {useCallback, useEffect, useState} from 'react';
import {Loader2, RefreshCw} from 'lucide-react';
import {api, ApiError} from '@/api';
import {formatDate} from '@/format';
import {cn} from '@/lib/utils';
import {Button} from './ui/button';
import type {MappingHealthView, PlatformHealth} from '@/types';

const STATES = ['verified', 'executable', 'inspected', 'identified', 'discovered', 'stale', 'blocked'] as const;
const TONE: Record<string, string> = {verified: 'bg-emerald-600', executable: 'bg-emerald-400', inspected: 'bg-sky-400', identified: 'bg-sky-200',
  discovered: 'bg-slate-300', stale: 'bg-amber-400', blocked: 'bg-rose-400'};

function share(value: unknown): string {
  return typeof value === 'number' ? `${Math.round(value * 100)}%` : 'n/a';
}

/** The counts by maturity state as one bar, with the numbers under it. */
function Coverage({coverage, states}: {coverage: Record<string, unknown>; states: Record<string, string>}) {
  const counts = STATES.map(s => [s, typeof coverage[s] === 'number' ? coverage[s] as number : 0] as const);
  const total = counts.reduce((sum, [, n]) => sum + n, 0);
  if (!total) return null;
  return (
    <div>
      <div className="flex h-2 overflow-hidden rounded-full bg-surface" aria-hidden>
        {counts.filter(([, n]) => n).map(([s, n]) => <span key={s} className={TONE[s]} style={{width: `${(n / total) * 100}%`}} />)}
      </div>
      <p className="mt-1 flex flex-wrap gap-x-3 gap-y-0.5 text-[11.5px] text-ink-2">
        {counts.filter(([, n]) => n).map(([s, n]) => (
          <span key={s} title={states[s]} className="inline-flex items-center gap-1"><i className={cn('size-2 rounded-full', TONE[s])} />{n} {s}</span>
        ))}
      </p>
    </div>
  );
}

function Platform({p, states}: {p: PlatformHealth; states: Record<string, string>}) {
  const run = p.execution;
  const signIn = typeof p.accessibility?.sign_in === 'string' ? String(p.accessibility.sign_in).replace('_', ' ') : null;
  return (
    <li className="space-y-1.5 rounded-lg bg-surface px-3 py-2.5" data-testid="health-platform" data-platform={p.platform}>
      <p className="flex flex-wrap items-baseline gap-x-2 text-[13px] font-medium">{p.name}
        <span className="text-[11.5px] font-normal text-ink-3">
          {p.kind === 'portal' && `${p.coverage.reports ?? 0} reports · ${share(p.coverage.readable_share)} readable · ${share(p.coverage.verified_share)} verified`}
          {p.kind === 'database' && (typeof p.coverage.relations === 'number'
            ? `${p.coverage.relations} tables and views · ${share(p.coverage.documented_share)} documented`
            : `${p.coverage.dataset_notes ?? 0} dataset notes · not reconciled on this PC yet`)}
          {p.kind === 'knowledge' && `${p.coverage.notes ?? 0} notes · ${share(p.coverage.reviewed_share)} reviewed`}
        </span>
      </p>
      <Coverage coverage={p.coverage} states={states} />
      <p className="text-[11.5px] text-ink-2">
        Last verification: {p.last_verification ? formatDate(p.last_verification, true) : 'none yet'}
        {signIn && ` · sign-in: ${signIn}`}
        {run && ` · reads: ${run.returned_rows} returned rows, ${run.did_not} did not${run.success_rate !== null ? ` (${share(run.success_rate)})` : ''}`}
        {p.completeness && p.kind === 'portal' && typeof p.completeness.with_filters === 'number'
          && ` · of the reports worked on: ${share(p.completeness.with_filters)} with filters, ${share(p.completeness.with_columns)} with columns`}
        {p.scripts && ` · scripts: ${Object.entries(p.scripts).map(([k, n]) => `${n} ${k.replace('_', ' ')}`).join(', ')}`}
      </p>
      {!!run?.open_failures.length && (
        <ul className="space-y-0.5 text-[11.5px] text-warn" data-testid="health-failures">
          {run.open_failures.slice(0, 6).map(f => (
            <li key={f.target}>{f.target.replace(/^(report|script|relation|database):/, '$1 ')}: {(f.kind ?? f.outcome ?? 'failed').replace(/_/g, ' ')}
              {f.at ? `, ${formatDate(f.at, true)}` : ''}{f.times_failed > 1 ? `, ${f.times_failed} times` : ''}
              {f.tried.filter(Boolean).length ? ` · tried: ${f.tried.filter(Boolean).join('; ')}` : ''}</li>
          ))}
          {run.open_failures_total > 6 && <li>and {run.open_failures_total - 6} more</li>}
        </ul>
      )}
      {!!p.outstanding?.links_to_missing_notes_total && (
        <p className="text-[11.5px] text-warn">{p.outstanding.links_to_missing_notes_total} link(s) to notes that do not exist: {p.outstanding.links_to_missing_notes.slice(0, 4).join(', ')}</p>
      )}
    </li>
  );
}

/** Settings → Mapping health (developer mode): how well Wizard knows each platform, from what it recorded itself. Each
 * report or dataset has a maturity state worked out from evidence (discovered … verified, stale, blocked); the bar
 * shows the counts, and under it the last verification, how reads went and the failures still open. Metadata only. */
export function MappingHealthPanel({active}: {active: boolean}) {
  const [view, setView] = useState<MappingHealthView | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const load = useCallback(async () => {
    setBusy(true);
    try { setView(await api.mappingHealth()); setError(null); }
    catch (e) { setError(e instanceof ApiError ? e.message : 'Could not read the mapping health.'); }
    finally { setBusy(false); }
  }, []);
  useEffect(() => { if (active) void load(); }, [active, load]);
  return (
    <div className="space-y-2" data-testid="mapping-health">
      <div className="flex items-center gap-2">
        <Button size="xs" variant="outline" onClick={() => void load()} disabled={busy}>{busy ? <Loader2 className="animate-spin" /> : <RefreshCw />}Refresh</Button>
        {error && <p className="text-xs text-danger" role="alert">{error}</p>}
      </div>
      {view && <ul className="space-y-2">{view.platforms.map(p => <Platform key={p.platform} p={p} states={view.states} />)}</ul>}
      {view && !view.platforms.length && <p className="text-xs text-ink-3">No platform is set up on this Wizard yet.</p>}
    </div>
  );
}
