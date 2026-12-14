import {useEffect, useState} from 'react';
import {Leaf, ShieldCheck} from 'lucide-react';
import {api, ApiError} from '@/api';
import {shortCount} from '@/models';
import {Button} from './ui/button';
import {UsageLines} from './ModelPicker';
import type {GuardLevel, ModelAccounts} from '@/types';

const SELECT = 'h-9 rounded-lg border border-line bg-canvas px-2 text-sm outline-none focus:border-line-2';

/** How sparingly Wizard uses the person's ChatGPT and Claude (owner, 14 Dec 2026: "a safeguard against using a lot of
 *  tokens"): Eco, the usage guard, what today's answers used, and a monthly budget in dollars for Claude Code, which
 *  reports what each answer would cost. The same choices as the model menu beside the question box, with room to
 *  explain them. */
export function UsageSettings({models, onChanged}: {models: ModelAccounts; onChanged: (m: ModelAccounts) => void}) {
  const usage = models.usage;
  const eco = models.eco;
  const [error, setError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [budget, setBudget] = useState(usage?.claude_month_usd ? String(usage.claude_month_usd) : '');
  useEffect(() => { setBudget(usage?.claude_month_usd ? String(usage.claude_month_usd) : ''); }, [usage?.claude_month_usd]);
  if (!usage || !eco) return null;
  const lead = models.providers.find(p => p.id === models.provider);
  const level = usage.levels.find(l => l.id === usage.guard);
  const claudeCode = models.providers.some(p => p.id === 'claude-code');
  const typed = Number(budget);
  async function save(options: Parameters<typeof api.modelOptions>[0]) {
    setSaving(true); setError(null);
    try { onChanged(await api.modelOptions(options)); }
    catch (e) { setError(e instanceof ApiError ? e.message : 'That was not saved.'); }
    finally { setSaving(false); }
  }
  return (
    <section className="rounded-xl border border-line p-4" data-testid="usage-settings">
      <h3 className="font-semibold">Usage</h3>
      <p className="mt-1 text-ink-2">Each step of an answer sends the model everything read so far, so a long answer on a large model uses a lot of a plan. These keep it in hand. Gemini is not counted: Google resets its quota itself.</p>
      <label className="mt-3 flex items-start gap-2.5">
        <input type="checkbox" className="mt-1 size-4 accent-emerald-700" checked={eco.on} disabled={saving || (!eco.available && !eco.wanted)}
          onChange={e => void save({eco: e.target.checked})} data-testid="eco-setting" />
        <span><span className="flex items-center gap-1.5 font-medium"><Leaf className="size-4 text-ok" />Eco</span>
          <span className="block text-ink-2">{eco.available || eco.on
            ? `${lead?.name ?? 'Your model'} plans each question and writes its answer; Gemini${eco.worker ? ` (${eco.worker.model})` : ''} gathers the data in between, under your Google sign-in. An answer then uses two requests of your ${lead?.name ?? ''} plan instead of one for every step. Checks, briefs and tasks run on Gemini alone.`
            : eco.reason}</span></span>
      </label>
      <div className="mt-3 flex flex-wrap items-center gap-2">
        <span className="flex items-center gap-1.5 font-medium"><ShieldCheck className="size-4 text-accent" />Usage guard</span>
        <select className={SELECT} aria-label="Usage guard" value={usage.guard} disabled={saving} data-testid="guard-setting"
          onChange={e => void save({guard: e.target.value as GuardLevel})}>
          {usage.levels.map(l => <option key={l.id} value={l.id}>{l.name}{l.id === usage.default ? ' (default)' : ''}</option>)}
        </select>
      </div>
      <p className="mt-1 text-ink-2" data-testid="guard-about">{level?.about} {level?.answer
        ? `At about ${shortCount(level.answer)} weighted tokens an answer stops gathering data and is written from what it has; once a day's answers reach ${shortCount(level.day ?? 0)}, the next one waits for tomorrow. Tasks and the prompt queue stop there too.`
        : 'Only your plan’s own limit stops a long answer.'} <span className="text-ink-3">Weighted: input the provider reads from its cache counts a tenth, output five times, as providers price them.</span></p>
      <div className="mt-2"><UsageLines usage={usage} providers={models.providers} /></div>
      {claudeCode && (
        <form className="mt-2 flex flex-wrap items-center gap-2" onSubmit={e => { e.preventDefault(); void save({claude_month_usd: Number.isFinite(typed) && typed > 0 ? typed : 0}); }}>
          <label htmlFor="claude-month" className="font-medium">Claude budget a month</label>
          <span className="text-ink-3">$</span>
          <input id="claude-month" inputMode="decimal" value={budget} onChange={e => setBudget(e.target.value)} placeholder="none" data-testid="claude-month-input"
            className="h-9 w-24 rounded-lg border border-line px-2 text-sm outline-none focus:border-line-2" />
          <Button type="submit" size="sm" variant="outline" disabled={saving || (budget.trim() !== '' && !(Number.isFinite(typed) && typed >= 0))}>Save</Button>
          <span className="basis-full text-xs text-ink-3">For a plan with a monthly allowance. Claude Code reports what each answer would cost at list prices; Wizard adds them up and stops asking Claude when the month’s budget is used. Empty: no budget.</span>
        </form>
      )}
      {error && <p className="mt-2 rounded-lg bg-danger-soft px-3 py-2 text-danger" role="alert">{error}</p>}
    </section>
  );
}
