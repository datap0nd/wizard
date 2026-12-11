import {useEffect, useState} from 'react';
import {ExternalLink, KeyRound, LogOut} from 'lucide-react';
import {api, ApiError} from '@/api';
import {Button} from './ui/button';
import type {ModelAccounts, ModelProvider, ProviderId} from '@/types';

const SELECT = 'h-9 min-w-0 flex-1 rounded-lg border border-line bg-canvas px-2 text-sm outline-none focus:border-line-2';

/** Whose model answers, and which of its models: the person's own choice among the sign-ins they have (owner, 11 Dec
 *  2026: "allow people to select what model to use"). A provider they have not signed in to cannot be chosen. */
export function ModelChooser({models, onChanged}: {models: ModelAccounts; onChanged: (m: ModelAccounts) => void}) {
  const [error, setError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const current = models.providers.find(p => p.id === models.provider);
  async function choose(provider: ProviderId, model?: string) {
    setSaving(true); setError(null);
    try { onChanged(await api.chooseModel(provider, model)); }
    catch (e) { setError(e instanceof ApiError ? e.message : 'The choice was not saved.'); }
    finally { setSaving(false); }
  }
  return (
    <div className="mt-3 space-y-2" data-testid="model-chooser">
      <div className="flex flex-wrap items-center gap-2">
        <select className={SELECT} aria-label="Answer with" data-testid="model-provider" value={models.provider} disabled={saving}
          onChange={e => void choose(e.target.value as ProviderId)}>
          {models.providers.map(p => (
            <option key={p.id} value={p.id} disabled={p.id !== 'gemini' && !p.signed_in}>
              {p.name}{p.id !== 'gemini' && !p.signed_in ? ' (sign in below first)' : ''}</option>))}
        </select>
        <select className={SELECT} aria-label="Model" data-testid="model-select" value={models.model} disabled={saving || !current}
          onChange={e => void choose(models.provider, e.target.value)}>
          {(current?.models ?? [models.model]).map(m => <option key={m} value={m}>{m}</option>)}
        </select>
      </div>
      <p className="text-xs text-ink-3">Your next question is answered by this model, under your own sign-in. An answer that is already running keeps the model it started with.</p>
      {error && <p className="rounded-lg bg-danger-soft px-3 py-2 text-danger" role="alert">{error}</p>}
    </div>
  );
}

const WORDS = {
  chatgpt: {
    button: 'Sign in with ChatGPT',
    about: 'Wizard answers under your own ChatGPT plan, the way OpenAI’s Codex does. A new tab opens at OpenAI.',
    paste: 'If the browser ends on a page it cannot open (localhost:1455), copy that page’s address and paste it here:',
    placeholder: 'Address of the page the browser ended on',
    field: 'Address after signing in',
    again: 'Open the ChatGPT sign-in again',
  },
  claude: {
    button: 'Sign in with Claude',
    about: 'This is the Claude Console sign-in (platform.claude.com). Usage is billed to that Console organisation like an API key’s, not to a claude.ai plan: Anthropic does not let other apps answer under a Pro or Max subscription. A new tab opens at Anthropic.',
    paste: 'After signing in, the Console shows a code. Paste it here:',
    placeholder: 'Code from the Console',
    field: 'Code from the Claude Console',
    again: 'Open the Claude sign-in again',
  },
} as const;

/** Sign in with ChatGPT, or with Claude (and, for Claude, an API key instead): the person's own account, kept encrypted
 *  on the PC that runs Wizard. Wizard never sees the password. */
export function ProviderSignIn({provider, onChanged}: {provider: ModelProvider & {id: 'chatgpt' | 'claude'}; onChanged: (m: ModelAccounts) => void}) {
  const id = provider.id;
  const words = WORDS[id];
  const [pending, setPending] = useState<{url: string; state: string; listening: boolean} | null>(null);
  const [code, setCode] = useState('');
  const [key, setKey] = useState('');
  const [error, setError] = useState<string | null>(null);
  const [working, setWorking] = useState(false);
  // On the person's own PC the browser comes back to Wizard by itself: the page notices when the sign-in is there.
  useEffect(() => {
    if (!pending?.listening) return undefined;
    const timer = setInterval(() => {
      void api.models().then(status => {
        if (status.providers.find(p => p.id === id)?.signed_in) { setPending(null); setCode(''); onChanged(status); }
      }).catch(() => undefined);
    }, 2000);
    return () => clearInterval(timer);
  }, [pending, id]); // eslint-disable-line react-hooks/exhaustive-deps
  async function attempt(action: () => Promise<ModelAccounts>, fallback: string) {
    setWorking(true); setError(null);
    try { onChanged(await action()); setPending(null); setCode(''); setKey(''); }
    catch (e) { setError(e instanceof ApiError ? e.message : fallback); }
    finally { setWorking(false); }
  }
  async function start() {
    setError(null);
    try {
      const r = await api.providerLinkStart(id);
      setPending({url: r.authorize_url, state: r.state, listening: !!r.listening});
      window.open(r.authorize_url, '_blank', 'noopener');
    } catch (e) { setError(e instanceof ApiError ? e.message : 'Could not start the sign-in.'); }
  }
  if (provider.signed_in) return (
    <div className="mt-3 space-y-2" data-testid={`${id}-signed-in`}>
      <p>Signed in{provider.account ? <> as <strong>{provider.account}</strong></> : ''}{provider.detail ? ` (${provider.detail})` : ''}.</p>
      <p className="text-xs text-ink-3">Questions run under this account only. It is kept encrypted on the PC that runs Wizard.</p>
      <Button variant="outline" size="sm" disabled={working} data-testid={`${id}-sign-out`}
        onClick={() => void attempt(() => api.providerUnlink(id), 'Could not sign out.')}><LogOut />Sign out</Button>
      {error && <p className="rounded-lg bg-danger-soft px-3 py-2 text-danger" role="alert">{error}</p>}
    </div>
  );
  return (
    <div className="mt-3 space-y-3">
      <p className="text-ink-2">{words.about}</p>
      <ol className="list-decimal space-y-2 pl-5 text-[13.5px]">
        <li><Button size="sm" variant="accent" onClick={() => void start()} data-testid={`${id}-start`}><ExternalLink />{words.button}</Button>
          {pending?.listening && <span className="mt-1 block text-xs text-ink-3" data-testid={`${id}-waiting`}>Waiting for you to finish signing in in the browser…</span>}</li>
        <li>{words.paste}
          <form className="mt-2 flex gap-2" onSubmit={e => { e.preventDefault(); if (pending) void attempt(() => api.providerLinkComplete(id, pending.state, code.trim()), 'That was not accepted.'); }}>
            <input value={code} onChange={e => setCode(e.target.value)} disabled={!pending} placeholder={pending ? words.placeholder : 'Start the sign-in first'}
              aria-label={words.field} className="h-9 min-w-0 flex-1 rounded-lg border border-line px-3 text-sm outline-none focus:border-line-2" />
            <Button type="submit" size="sm" disabled={!pending || code.trim().length < 4 || working}><KeyRound />Sign in</Button>
          </form>
          {pending && <a className="mt-1 block text-xs text-accent underline" href={pending.url} target="_blank" rel="noopener noreferrer">{words.again}</a>}
        </li>
      </ol>
      {id === 'claude' && (
        <form className="space-y-2 border-t border-line pt-3" onSubmit={e => { e.preventDefault(); void attempt(() => api.claudeKey(key.trim()), 'The key was not saved.'); }}>
          <label className="block text-[13.5px]" htmlFor="claude-key">Or use an Anthropic API key from the Claude Console (Settings → API keys):</label>
          <div className="flex gap-2">
            <input id="claude-key" type="password" autoComplete="off" value={key} onChange={e => setKey(e.target.value)} placeholder="sk-ant-…"
              data-testid="claude-key" className="h-9 min-w-0 flex-1 rounded-lg border border-line px-3 text-sm outline-none focus:border-line-2" />
            <Button type="submit" size="sm" variant="outline" disabled={key.trim().length < 20 || working}><KeyRound />Save key</Button>
          </div>
          <p className="text-xs text-ink-3">Anthropic is asked whether it accepts the key; then it is kept encrypted and never shown again.</p>
        </form>)}
      {error && <p className="rounded-lg bg-danger-soft px-3 py-2 text-danger" role="alert">{error}</p>}
    </div>
  );
}
