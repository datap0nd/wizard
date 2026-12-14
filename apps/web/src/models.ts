import {createContext, useContext} from 'react';
import type {Bootstrap, ModelProvider, RunView} from './types';

/** The sign-in that answers this person's questions (Gemini until they choose another in Account), or null in replay
 *  mode, where no model is called. */
export function answering(boot: Bootstrap): ModelProvider | null {
  const models = boot.models;
  if (!models?.enabled) return null;
  return models.providers.find(p => p.id === models.provider) ?? null;
}

/** Whether a sign-in is still missing before Wizard can answer: the one the person chose, Gemini by default. */
export function needsSignIn(boot: Bootstrap): boolean {
  const account = boot.gemini_account;
  if (!account?.needs_link) return false;
  const provider = answering(boot);
  return provider ? !provider.signed_in : !account.linked;
}

/** What to call the missing sign-in. */
export function signInWords(boot: Bootstrap): string {
  const provider = answering(boot);
  if (!provider || provider.id === 'gemini') return 'Link your Gemini account';
  if (provider.id === 'claude-code') return 'Sign in to Claude Code';
  return provider.id === 'claude' ? 'Add your Anthropic API key' : `Sign in with ${provider.name}`;
}

/** Whose model answers this person's questions now (Gemini, ChatGPT, Claude): what a run says before it has started. */
export const ModelNameContext = createContext<string>('Gemini');

type Named = Pick<RunView, 'runtime' | 'modelName'> & Partial<Pick<RunView, 'turn' | 'eco' | 'runtimeLabel'>>;

/** Whose model a run's steps are, for what the page says while it works and afterwards. In an Eco run it is the one
 *  working now. A run from before Wizard recorded the name is read from its kind; one that has not started yet has
 *  none (`fallback`: the person's current model). */
export function modelName(run: Named | null | undefined, fallback = 'Gemini'): string {
  if (run?.turn?.by) return run.turn.by;
  if (run?.modelName) return run.modelName;
  if (run?.runtime === 'chatgpt') return 'ChatGPT';
  if (run?.runtime === 'claude' || run?.runtime === 'claude-code') return 'Claude';
  if (run && (run.runtime === 'gemini-cli' || run.runtime === 'code-assist' || (run.runtime === 'replay' && run.runtimeLabel))) return 'Gemini';
  return fallback;
}

/** modelName with the person's current model for a run that has not started. */
export function useModelName(run: Named | null | undefined): string {
  return modelName(run, useContext(ModelNameContext));
}

/** What a working run is doing when no tool is running, naming the model that is doing it. */
export function workingWords(run: Pick<RunView, 'streamText' | 'turn' | 'eco'>, name: string): string {
  const phase = run.turn?.phase;
  if (phase === 'plan') return `${name} is planning the approach`;
  if (phase === 'answer') return run.streamText ? `${name} is writing the answer` : `${name} is reading what ${run.eco?.worker.name ?? 'Gemini'} found`;
  return run.streamText ? (run.eco ? `${name} is writing up what it found` : 'Writing the answer') : `${name} is deciding the next step`;
}

/** A token count as the page says it: 950, 12k, 1.4M. */
export function shortCount(count: number): string {
  if (count >= 1_000_000) return `${(count / 1_000_000).toFixed(1).replace(/\.0$/, '')}M`;
  return count >= 1000 ? `${Math.round(count / 1000)}k` : String(Math.round(count));
}

const USAGE_NAMES: Record<string, string> = {gemini: 'Gemini', chatgpt: 'ChatGPT', 'claude-code': 'Claude Code', claude: 'Claude API'};

/** What a run's model steps used, one line per provider: "ChatGPT gpt-6.2-sol: 182k tokens read (140k from its cache), 4k written, 9 steps". */
export function usageWords(run: Pick<RunView, 'usage'>): string[] {
  return Object.entries(run.usage).map(([provider, used]) =>
    `${USAGE_NAMES[provider] ?? provider}${used.model && used.model !== 'default' ? ` ${used.model}` : ''}: ${shortCount(used.input)} tokens read`
    + `${used.cached ? ` (${shortCount(used.cached)} from its cache)` : ''}, ${shortCount(used.output)} written, ${used.steps} step${used.steps === 1 ? '' : 's'}`
    + (used.cost_usd ? `, $${used.cost_usd.toFixed(2)} by its own count` : ''));
}

/** All the tokens a run's models read and wrote. */
export function usageTotal(run: Pick<RunView, 'usage'>): number {
  return Object.values(run.usage).reduce((sum, used) => sum + used.input + used.output, 0);
}
