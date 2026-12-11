import {useEffect, useState} from 'react';
import {ExternalLink, KeyRound, LogOut, RefreshCw} from 'lucide-react';
import {api, ApiError} from '@/api';
import {Button} from './ui/button';
import type {ModelAccounts, ModelProvider, ProviderId} from '@/types';

const SELECT = 'h-9 min-w-0 flex-1 rounded-lg border border-line bg-canvas px-2 text-sm outline-none focus:border-line-2';

const OTHER = '\u0000other';

/** Whose model answers, and which of its models: the person's own choice among the sign-ins they have (owner, 11 Dec
 *  2026: "allow people to select what model to use"). A provider they have not signed in to cannot be chosen. The
 *  models are the provider's own list where it gives one (ChatGPT: the account's); a model the list does not have yet
 *  can be typed by its id. */
export function ModelChooser({models, onChanged}: {models: ModelAccounts; onChanged: (m: ModelAccounts) => void}) {
  const [error, setError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [typing, setTyping] = useState(false);
  const [typed, setTyped] = useState('');
  const current = models.providers.find(p => p.id === models.provider);
  const offered = current?.models ?? [{id: models.model, name: models.model}];
  async function choose(provider: ProviderId, model?: string) {
    setSaving(true); setError(null);
    try { onChanged(await api.chooseModel(provider, model)); setTyping(false); setTyped(''); }
    catch (e) { setError(e instanceof ApiError ? e.message : 'The choice was not saved.'); }
    finally { setSaving(false); }
  }
  return (
    <div className="mt-3 space-y-2" data-testid="model-chooser">
      <div className="flex flex-wrap items-center gap-2">
        <select className={SELECT} aria-label="Answer with" data-testid="model-provider" value={models.provider} disabled={saving}
          onChange={e => { setTyping(false); void choose(e.target.value as ProviderId); }}>
          {models.providers.map(p => (
            <option key={p.id} value={p.id} disabled={p.id !== 'gemini' && !p.signed_in}>
              {p.name}{p.id !== 'gemini' && !p.signed_in ? ' (sign in below first)' : ''}</option>))}
        </select>
        <select className={SELECT} aria-label="Model" data-testid="model-select" value={typing ? OTHER : models.model} disabled={saving || !current}
          onChange={e => { if (e.target.value === OTHER) setTyping(true); else { setTyping(false); void choose(models.provider, e.target.value); } }}>
          {offered.map(m => <option key={m.id} value={m.id}>{m.name === m.id || m.id === 'default' ? m.name : `${m.name} (${m.id})`}</option>)}
          {current?.custom && <option value={OTHER}>Other model…</option>}
        </select>
      </div>
      {typing && (
        <form className="flex gap-2" onSubmit={e => { e.preventDefault(); if (typed.trim()) void choose(models.provider, typed.trim()); }}>
          <input value={typed} onChange={e => setTyped(e.target.value)} autoFocus aria-label="Model id" data-testid="model-typed"
            placeholder={`The model’s id, as ${current?.name ?? 'the provider'} names it`}
            className="h-9 min-w-0 flex-1 rounded-lg border border-line px-3 text-sm outline-none focus:border-line-2" />
          <Button type="submit" size="sm" variant="outline" disabled={saving || typed.trim().length < 2}>Use this model</Button>
        </form>)}
      {current?.id === 'chatgpt' && current.signed_in && current.models_source === 'built-in' && (
        <p className="text-xs text-ink-3" data-testid="chatgpt-built-in">OpenAI did not give your account’s own model list, so this is Wizard’s built-in one. A model that is missing can be typed under “Other model…”.</p>)}
      <p className="text-xs text-ink-3">Your next question is answered by this model, under your own sign-in. An answer that is already running keeps the model it started with.</p>
      {error && <p className="rounded-lg bg-danger-soft px-3 py-2 text-danger" role="alert">{error}</p>}
    </div>
  );
}

const FIELD = 'h-9 min-w-0 flex-1 rounded-lg border border-line px-3 text-sm outline-none focus:border-line-2';
const CODE = 'rounded bg-surface px-1 py-0.5 font-mono text-[12.5px]';

function Failure({error}: {error: string | null}) {
  return error ? <p className="rounded-lg bg-danger-soft px-3 py-2 text-danger" role="alert">{error}</p> : null;
}

/** One section of Your account per provider other than Gemini. */
export function ProviderSignIn({provider, chosen, onChanged}: {provider: ModelProvider; chosen?: boolean; onChanged: (m: ModelAccounts) => void}) {
  if (provider.id === 'chatgpt') return <ChatGPTSignIn provider={provider} onChanged={onChanged} />;
  if (provider.id === 'claude-code') return <ClaudeCode provider={provider} chosen={!!chosen} onChanged={onChanged} />;
  if (provider.id === 'claude') return <ClaudeKey provider={provider} onChanged={onChanged} />;
  return null;
}

function SignedIn({id, provider, onChanged}: {id: 'chatgpt' | 'claude'; provider: ModelProvider; onChanged: (m: ModelAccounts) => void}) {
  const [error, setError] = useState<string | null>(null);
  const [working, setWorking] = useState(false);
  async function out() {
    setWorking(true); setError(null);
    try { onChanged(await api.providerUnlink(id)); }
    catch (e) { setError(e instanceof ApiError ? e.message : 'Could not sign out.'); }
    finally { setWorking(false); }
  }
  return (
    <div className="mt-3 space-y-2" data-testid={`${id}-signed-in`}>
      <p>{id === 'claude' ? 'Using' : 'Signed in'}{provider.account ? <>{id === 'claude' ? ' ' : ' as '}<strong>{provider.account}</strong></> : ''}{provider.detail ? ` (${provider.detail})` : ''}.</p>
      <p className="text-xs text-ink-3">Questions run under this account only. It is kept encrypted on the PC that runs Wizard.</p>
      <Button variant="outline" size="sm" disabled={working} data-testid={`${id}-sign-out`} onClick={() => void out()}><LogOut />{id === 'claude' ? 'Remove the key' : 'Sign out'}</Button>
      <Failure error={error} />
    </div>
  );
}

/** Sign in with ChatGPT: the person's own account, as OpenAI's Codex signs in. Wizard never sees the password. */
function ChatGPTSignIn({provider, onChanged}: {provider: ModelProvider; onChanged: (m: ModelAccounts) => void}) {
  const [pending, setPending] = useState<{url: string; state: string; listening: boolean} | null>(null);
  const [code, setCode] = useState('');
  const [error, setError] = useState<string | null>(null);
  const [working, setWorking] = useState(false);
  // On the person's own PC the browser comes back to Wizard by itself: the page notices when the sign-in is there.
  useEffect(() => {
    if (!pending?.listening) return undefined;
    const timer = setInterval(() => {
      void api.models().then(status => {
        if (status.providers.find(p => p.id === 'chatgpt')?.signed_in) { setPending(null); setCode(''); onChanged(status); }
      }).catch(() => undefined);
    }, 2000);
    return () => clearInterval(timer);
  }, [pending]); // eslint-disable-line react-hooks/exhaustive-deps
  async function start() {
    setError(null);
    try {
      const r = await api.providerLinkStart('chatgpt');
      setPending({url: r.authorize_url, state: r.state, listening: !!r.listening});
      window.open(r.authorize_url, '_blank', 'noopener');
    } catch (e) { setError(e instanceof ApiError ? e.message : 'Could not start the sign-in.'); }
  }
  async function finish() {
    if (!pending) return;
    setWorking(true); setError(null);
    try { onChanged(await api.providerLinkComplete('chatgpt', pending.state, code.trim())); setPending(null); setCode(''); }
    catch (e) { setError(e instanceof ApiError ? e.message : 'That was not accepted.'); }
    finally { setWorking(false); }
  }
  if (provider.signed_in) return <SignedIn id="chatgpt" provider={provider} onChanged={onChanged} />;
  return (
    <div className="mt-3 space-y-3">
      <p className="text-ink-2">Wizard answers under your own ChatGPT plan, the way OpenAI’s Codex does, with the models your account has. A new tab opens at OpenAI.</p>
      <ol className="list-decimal space-y-2 pl-5 text-[13.5px]">
        <li><Button size="sm" variant="accent" onClick={() => void start()} data-testid="chatgpt-start"><ExternalLink />Sign in with ChatGPT</Button>
          {pending?.listening && <span className="mt-1 block text-xs text-ink-3" data-testid="chatgpt-waiting">Waiting for you to finish signing in in the browser…</span>}</li>
        <li>If the browser ends on a page it cannot open (localhost:1455), copy that page’s address and paste it here:
          <form className="mt-2 flex gap-2" onSubmit={e => { e.preventDefault(); void finish(); }}>
            <input value={code} onChange={e => setCode(e.target.value)} disabled={!pending} placeholder={pending ? 'Address of the page the browser ended on' : 'Start the sign-in first'}
              aria-label="Address after signing in" className={FIELD} />
            <Button type="submit" size="sm" disabled={!pending || code.trim().length < 4 || working}><KeyRound />Sign in</Button>
          </form>
          {pending && <a className="mt-1 block text-xs text-accent underline" href={pending.url} target="_blank" rel="noopener noreferrer">Open the ChatGPT sign-in again</a>}
        </li>
      </ol>
      <Failure error={error} />
    </div>
  );
}

/** Claude under the person's Claude plan (Enterprise, Team, Max, Pro): Wizard starts their own installed and signed-in
 *  Claude Code, as it starts Gemini CLI. Anthropic lets only its own programs take the plan sign-in, so there is no
 *  "Sign in with Claude" here and Wizard keeps no Claude sign-in: the person signs in in Claude Code itself. */
function ClaudeCode({provider, chosen, onChanged}: {provider: ModelProvider; chosen: boolean; onChanged: (m: ModelAccounts) => void}) {
  const [error, setError] = useState<string | null>(null);
  const [working, setWorking] = useState(false);
  const [checked, setChecked] = useState(false);
  async function attempt(action: () => Promise<ModelAccounts>, fallback: string) {
    setWorking(true); setError(null);
    try { onChanged(await action()); setChecked(true); }
    catch (e) { setError(e instanceof ApiError ? e.message : fallback); }
    finally { setWorking(false); }
  }
  const again = (
    <Button variant="outline" size="sm" disabled={working} data-testid="claude-code-check"
      onClick={() => void attempt(() => api.models(true), 'Could not check Claude Code.')}><RefreshCw />Check again</Button>);
  const about = (
    <p className="text-xs text-ink-3">Answers run in your own Claude Code on this PC, under your Claude plan, and count against that plan’s usage like anything else you do in Claude Code. Wizard starts it with Wizard’s read-only tools only (no file, shell or web tools) and keeps no Claude sign-in.</p>);
  if (provider.signed_in) return (
    <div className="mt-3 space-y-2" data-testid="claude-code-signed-in">
      <p>Claude Code on this PC is signed in{provider.account ? <> as <strong>{provider.account}</strong></> : ''}{provider.detail ? ` (${provider.detail})` : ''}.</p>
      {chosen ? <p className="text-ink-2" data-testid="claude-code-chosen">Wizard answers with it.</p> : (
        <Button size="sm" variant="accent" disabled={working} data-testid="claude-code-use"
          onClick={() => void attempt(() => api.chooseModel('claude-code'), 'The choice was not saved.')}>Answer with Claude Code</Button>)}
      {about}
      <p className="text-xs text-ink-3">To sign out or change account, run <code className={CODE}>claude auth logout</code> in a terminal.</p>
      <Failure error={error} />
    </div>
  );
  return (
    <div className="mt-3 space-y-3" data-testid="claude-code-setup">
      <p className="text-ink-2">Use this when your Claude is a plan (Enterprise, Team, Max or Pro) rather than API credit. Wizard answers through Claude Code, Anthropic’s own program, signed in as you.</p>
      {provider.installed ? (
        <ol className="list-decimal space-y-2 pl-5 text-[13.5px]">
          <li>Claude Code is installed on this PC, but not signed in. Open a terminal (PowerShell) and run <code className={CODE}>claude auth login</code>.</li>
          <li>Sign in with your work account in the browser tab that opens.</li>
          <li>Come back here: {again}</li>
        </ol>) : (
        <ol className="list-decimal space-y-2 pl-5 text-[13.5px]">
          <li>Claude Code is not installed on this PC. Install it from <a className="text-accent underline" href="https://claude.com/product/claude-code" target="_blank" rel="noopener noreferrer">Anthropic’s Claude Code page</a>.</li>
          <li>Open a terminal (PowerShell), run <code className={CODE}>claude auth login</code> and sign in with your work account.</li>
          <li>Come back here: {again}</li>
        </ol>)}
      {checked && !error && <p className="text-xs text-ink-3" data-testid="claude-code-still">{provider.installed ? 'Still not signed in.' : 'Still not found on this PC.'}</p>}
      {about}
      <Failure error={error} />
    </div>
  );
}

/** Claude through the Anthropic API: the person's own API key, for an organisation that has API usage. */
function ClaudeKey({provider, onChanged}: {provider: ModelProvider; onChanged: (m: ModelAccounts) => void}) {
  const [key, setKey] = useState('');
  const [error, setError] = useState<string | null>(null);
  const [working, setWorking] = useState(false);
  async function save() {
    setWorking(true); setError(null);
    try { onChanged(await api.claudeKey(key.trim())); setKey(''); }
    catch (e) { setError(e instanceof ApiError ? e.message : 'The key was not saved.'); }
    finally { setWorking(false); }
  }
  if (provider.signed_in) return <SignedIn id="claude" provider={provider} onChanged={onChanged} />;
  return (
    <form className="mt-3 space-y-2" onSubmit={e => { e.preventDefault(); void save(); }}>
      <label className="block text-ink-2" htmlFor="claude-key">For an organisation with Anthropic API usage: paste an API key from the Claude Console (Settings → API keys). Usage is billed to that organisation’s API account, not to a Claude plan.</label>
      <div className="flex gap-2">
        <input id="claude-key" type="password" autoComplete="off" value={key} onChange={e => setKey(e.target.value)} placeholder="sk-ant-…"
          data-testid="claude-key" className={FIELD} />
        <Button type="submit" size="sm" variant="outline" disabled={key.trim().length < 20 || working}><KeyRound />Save key</Button>
      </div>
      <p className="text-xs text-ink-3">Anthropic is asked whether it accepts the key; then it is kept encrypted and never shown again.</p>
      <Failure error={error} />
    </form>
  );
}
