import type {Bootstrap, ModelProvider} from './types';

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
