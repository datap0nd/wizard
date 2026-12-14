import {useEffect, useState} from 'react';
import {Check, ChevronDown, Leaf, LogIn, ShieldCheck, Sparkles, UserRound} from 'lucide-react';
import {api, ApiError} from '@/api';
import {cn} from '@/lib/utils';
import {shortCount} from '@/models';
import {DropdownMenu, DropdownMenuCheckboxItem, DropdownMenuContent, DropdownMenuItem, DropdownMenuLabel, DropdownMenuSeparator, DropdownMenuTrigger, Hint} from './ui/menu';
import type {GuardLevel, ModelAccounts, ModelProvider, PlanWindow, ProviderId, UsageSummary} from '@/types';

/** The model's name as the button shows it: short, the provider's own word for it. */
export function chosenLabel(models: ModelAccounts): string {
  const provider = models.providers.find(p => p.id === models.provider);
  if (!provider) return models.model;
  if (provider.id === 'claude-code' && provider.model === 'default') return 'Claude';
  return provider.models.find(m => m.id === provider.model)?.name ?? provider.model;
}

const SIGN_IN: Record<ProviderId, string> = {gemini: 'Link your Google account…', chatgpt: 'Sign in with ChatGPT…',
  'claude-code': 'Use your Claude plan…', claude: 'Add an Anthropic API key…'};

function windowWords(window: PlanWindow): string {
  const minutes = window.window_minutes ?? 0;
  const span = !minutes ? 'window' : minutes >= 6 * 24 * 60 ? 'week' : minutes >= 24 * 60 ? `${Math.round(minutes / 1440)} days` : `${Math.round(minutes / 60)} h`;
  return `${Math.round(window.used_percent)}% of the ${span}`;
}

function Bar({fraction}: {fraction: number}) {
  const shown = Math.max(0, Math.min(1, fraction));
  return <span className="mt-1 block h-1 overflow-hidden rounded-full bg-surface-2" aria-hidden="true">
    <span className={cn('block h-full rounded-full', shown >= 1 ? 'bg-danger' : shown >= 0.8 ? 'bg-warn' : 'bg-accent')} style={{width: `${Math.max(2, shown * 100)}%`}} /></span>;
}

/** What today's answers used of the person's ChatGPT and Claude, against their guard's daily budget; the ChatGPT plan's
 *  own windows as OpenAI last said them; and this month's Claude Code cost against the budget the person set. */
export function UsageLines({usage, providers}: {usage: UsageSummary; providers: ModelProvider[]}) {
  const level = usage.levels.find(l => l.id === usage.guard);
  const paid = providers.filter(p => p.id !== 'gemini' && p.signed_in);
  const lines = paid.map(p => {
    const today = usage.today[p.id];
    const plan = usage.limits[p.id];
    const month = usage.month[p.id]?.cost_usd ?? 0;
    return (
      <div key={p.id} className="py-1" data-testid="usage-line" data-provider={p.id}>
        <p className="flex items-baseline justify-between gap-2 text-[12px] text-ink-2">
          <span>{p.name} today</span>
          <span className="tabular-nums text-ink-3">{shortCount(today?.units ?? 0)}{level?.day ? ` of ${shortCount(level.day)}` : ''}</span>
        </p>
        {level?.day ? <Bar fraction={(today?.units ?? 0) / level.day} /> : null}
        {plan?.primary && <p className="mt-0.5 text-[11.5px] text-ink-3" data-testid="plan-window">Your plan, by OpenAI’s count: {windowWords(plan.primary)}
          {plan.secondary ? ` · ${windowWords(plan.secondary)}` : ''}</p>}
        {p.id === 'claude-code' && (month > 0 || usage.claude_month_usd) && (
          <p className="mt-0.5 text-[11.5px] text-ink-3" data-testid="claude-month">This month, by Claude Code’s count: ${month.toFixed(2)}
            {usage.claude_month_usd ? ` of your $${usage.claude_month_usd.toFixed(2)} budget` : ''}</p>
        )}
      </div>
    );
  });
  if (!lines.length) return null;
  return <div className="px-2 pb-1" data-testid="usage-lines">{lines}</div>;
}

interface Props {
  models: ModelAccounts;
  /** The person chose something: the page reloads what answers (its sign-in state, its name). */
  onModels: (models: ModelAccounts) => void;
  /** Opens Your account, where the sign-ins are. */
  onAccount: () => void;
  disabled?: boolean;
}

/** The model that answers, beside the question box (owner, 14 Dec 2026: "I dont have a model picker next to the chat
 *  box. I want to choose my model"): every model of the sign-ins the person has, Eco, and the usage guard. A sign-in
 *  that is missing opens Your account. The choice applies from the next question; an answer already running keeps its
 *  model. */
export function ModelPicker({models, onModels, onAccount, disabled}: Props) {
  const [open, setOpen] = useState(false);
  const [seen, setSeen] = useState<ModelAccounts | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  useEffect(() => { setSeen(null); }, [models]);
  useEffect(() => {
    if (!open) return;
    setError(null);
    let live = true;  // today's usage, as it is now
    api.models().then(next => { if (live) setSeen(next); }).catch(() => undefined);
    return () => { live = false; };
  }, [open]);
  const shown = seen ?? models;
  const eco = shown.eco;
  const usage = shown.usage;
  const lead = shown.providers.find(p => p.id === shown.provider);

  async function save(change: () => Promise<ModelAccounts>) {
    setSaving(true); setError(null);
    try { const next = await change(); setSeen(next); onModels(next); }
    catch (e) { setError(e instanceof ApiError || e instanceof Error ? e.message : 'That could not be saved.'); }
    finally { setSaving(false); }
  }

  const label = chosenLabel(shown);
  return (
    <DropdownMenu open={open} onOpenChange={setOpen}>
      <Hint text={`Answers with ${lead?.name ?? 'Gemini'} · ${label}${eco?.on ? ' in Eco (Gemini gathers the data)' : ''}. Choose your model.`}>
        <DropdownMenuTrigger asChild>
          <button type="button" disabled={disabled} data-testid="model-picker" data-provider={shown.provider} data-model={shown.model} data-eco={eco?.on || undefined}
            aria-label={`Model: ${lead?.name ?? ''} ${label}${eco?.on ? ', Eco' : ''}`}
            className={cn('mb-1 inline-flex h-9 max-w-[11.5rem] shrink-0 items-center gap-1 rounded-full px-2.5 text-[12.5px] font-medium transition-colors disabled:text-ink-3',
              eco?.on ? 'bg-ok-soft text-ok hover:bg-ok-line/60' : 'text-ink-2 hover:bg-surface hover:text-ink')}>
            {eco?.on ? <Leaf className="size-4 shrink-0" /> : <Sparkles className="size-4 shrink-0" />}
            <span className="hidden truncate sm:inline">{label}</span><ChevronDown className="size-3.5 shrink-0 opacity-70" />
          </button>
        </DropdownMenuTrigger>
      </Hint>
      <DropdownMenuContent align="start" className="max-h-[min(34rem,var(--radix-dropdown-menu-content-available-height))] w-[20rem] overflow-y-auto scroll-thin" data-testid="model-menu">
        {shown.providers.map(provider => (
          <div key={provider.id} data-testid="model-group" data-provider={provider.id}>
            <DropdownMenuLabel className="flex items-baseline justify-between gap-2">
              <span>{provider.name}</span>
              {provider.signed_in && provider.account && <span className="truncate font-normal">{provider.account}</span>}
            </DropdownMenuLabel>
            {provider.signed_in ? provider.models.map(model => {
              const current = provider.id === shown.provider && model.id === provider.model;
              return (
                <DropdownMenuItem key={model.id} disabled={saving} data-testid="model-option" data-provider={provider.id} data-model={model.id} data-current={current || undefined}
                  onSelect={event => { event.preventDefault(); if (!current) void save(() => api.chooseModel(provider.id, model.id)); }}>
                  <span className="min-w-0 flex-1 truncate">{model.name}</span>
                  {current && <Check className="size-4 shrink-0 text-accent" />}
                </DropdownMenuItem>
              );
            }) : (
              <DropdownMenuItem onSelect={onAccount} data-testid="model-sign-in" data-provider={provider.id} className="text-ink-2">
                <LogIn className="size-4 shrink-0" /><span className="flex-1">{SIGN_IN[provider.id]}</span>
              </DropdownMenuItem>
            )}
          </div>
        ))}
        {eco && <>
          <DropdownMenuSeparator />
          <DropdownMenuCheckboxItem checked={eco.on} disabled={saving || (!eco.available && !eco.wanted)} data-testid="eco-toggle" data-on={eco.on || undefined}
            onSelect={() => void save(() => api.modelOptions({eco: !eco.wanted}))} className="items-start">
            <Leaf className={cn('mt-0.5 size-4 shrink-0', eco.on ? 'text-ok' : 'text-ink-3')} />
            <span className="min-w-0 flex-1">
              <span className="flex items-center justify-between gap-2"><span>Eco</span>
                <span className={cn('rounded-full px-1.5 text-[11px] font-semibold', eco.on ? 'bg-ok-soft text-ok' : 'bg-surface text-ink-3')}>{eco.on ? 'On' : 'Off'}</span></span>
              <span className="block text-[11.5px] leading-snug text-ink-3">{eco.available || eco.on
                ? `${lead?.name ?? 'Your model'} plans the question and writes the answer; Gemini gathers the data in between. Uses a fraction of your ${lead?.name ?? ''} plan.`
                : eco.reason}</span>
            </span>
          </DropdownMenuCheckboxItem>
        </>}
        {usage && <>
          <DropdownMenuSeparator />
          <DropdownMenuLabel className="flex items-center gap-1.5"><ShieldCheck className="size-3.5" />Usage guard for ChatGPT and Claude</DropdownMenuLabel>
          <div className="flex gap-1 px-2 pb-1" role="radiogroup" aria-label="Usage guard">
            {usage.levels.map(level => (
              <Hint key={level.id} text={level.answer ? `${level.about} An answer stops gathering data at about ${shortCount(level.answer)} weighted tokens; a day's answers at ${shortCount(level.day ?? 0)}.` : level.about}>
                <button type="button" role="radio" aria-checked={usage.guard === level.id} disabled={saving} data-testid="guard-option" data-level={level.id}
                  onClick={() => { if (usage.guard !== level.id) void save(() => api.modelOptions({guard: level.id as GuardLevel})); }}
                  className={cn('flex-1 rounded-md border px-1.5 py-1 text-[12px] font-medium transition-colors',
                    usage.guard === level.id ? 'border-accent-line bg-accent-soft text-accent' : 'border-line text-ink-2 hover:bg-surface')}>{level.name}</button>
              </Hint>
            ))}
          </div>
          <UsageLines usage={usage} providers={shown.providers} />
        </>}
        {error && <p className="px-2 py-1 text-[12px] text-danger" role="alert" data-testid="model-error">{error}</p>}
        <DropdownMenuSeparator />
        <DropdownMenuItem onSelect={onAccount} data-testid="model-accounts"><UserRound className="size-4 text-ink-2" />Sign-ins and budgets…</DropdownMenuItem>
      </DropdownMenuContent>
    </DropdownMenu>
  );
}
