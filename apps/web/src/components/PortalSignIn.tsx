import {useCallback, useEffect, useState} from 'react';
import {CheckCircle2, Globe, KeyRound, Loader2, LogIn, Trash2, XCircle} from 'lucide-react';
import {api, ApiError} from '@/api';
import {formatDate} from '@/format';
import {cn} from '@/lib/utils';
import {setSignIn} from '@/portalSignIn';
import {Button} from './ui/button';
import {PortalMaps} from './PortalMaps';
import type {PortalAccount, PortalCheck, PortalStatus} from '@/types';

/** A portal's name, with its applications when it has several: "Big Data Portal (Superset, information catalog)". */
export function portalLabel(portal: PortalStatus['portals'][number]): string {
  return portal.parts?.length ? `${portal.name} (${portal.parts.map(p => p.name).join(', ')})` : portal.name;
}

/** How the sign-in is kept (the service says it in the same words: SIGN_IN_AGAIN). */
const WHY = "Wizard keeps your portal sign-in going while you use a portal and renews it by itself where the portal's single sign-on allows. It asks you to sign in only when a read needed a portal and could not get in: after a long break, or where the portal wants a code or an approval only you can give.";

/** Let Wizard sign in by itself (owner, 14 Dec 2026): the person's own choice. The account is saved in this PC's secret
 * store (Windows protects it for this Windows user), typed by Wizard's code into the portal's sign-in form when single
 * sign-on cannot renew the session, never shown to the model and never returned to this page. After a portal refused
 * it, Wizard does not type it again until it is saved anew, so a wrong password cannot lock the account. */
function AutoSignIn({account, onChange}: {account: PortalAccount; onChange: (next: PortalAccount) => void}) {
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [open, setOpen] = useState(false);

  async function act(call: () => Promise<{account: PortalAccount}>) {
    setBusy(true); setError(null);
    try { onChange((await call()).account); setPassword(''); setOpen(false); }
    catch (e) { setError(e instanceof Error ? e.message : 'That did not work.'); }
    finally { setBusy(false); }
  }
  const set = !!account.username;
  return (
    <div className="space-y-2 rounded-lg border border-line px-3 py-2.5" data-testid="portal-account">
      <p className="flex items-center gap-1.5 text-[13px] font-medium"><KeyRound className="size-3.5" />Let Wizard sign in by itself</p>
      <p className="text-xs text-ink-3">Optional. Save the user name and password you sign in to the portals with, and Wizard signs in
        again by itself when a portal ends your sign-in, instead of asking you. They are kept {account.protected === false
          ? "in a file on this computer that only your account can read (this computer has no Windows protected store)"
          : "in this PC's protected store"}, typed by
        Wizard's own code into the portal's sign-in page, and never shown to the model. Where a portal also wants a code or an approval
        on your phone, Wizard still asks you. After a portal refuses the account once, Wizard stops using it until you save it again.</p>
      {set && (
        <p className={cn('flex flex-wrap items-center gap-1.5 text-xs', account.paused ? 'text-danger' : 'text-emerald-800')} role="status" data-testid="portal-account-state">
          {account.paused ? <XCircle className="size-3.5" /> : <CheckCircle2 className="size-3.5" />}
          {account.paused
            ? `Not used: ${account.paused.why ?? 'a portal refused it'}${account.paused.at ? ` (${formatDate(account.paused.at, true)})` : ''}. Save it again to use it.`
            : `Wizard signs in as ${account.username}${account.source === 'environment' ? ` (from this PC's environment variables ${account.environment.join(' and ')})` : ''}.`}
        </p>
      )}
      {!account.can_save ? <p className="text-xs text-ink-3">This Wizard has no protected store to save an account in.</p> : open ? (
        <form className="flex flex-wrap items-end gap-2" onSubmit={e => { e.preventDefault(); void act(() => api.portalAccount(username, password)); }}>
          <label className="text-xs text-ink-2">User name
            <input className="mt-0.5 block w-44 rounded-md border border-line bg-canvas px-2 py-1 text-[13px]" value={username} autoComplete="off"
              onChange={e => setUsername(e.target.value)} data-testid="portal-account-user" /></label>
          <label className="text-xs text-ink-2">Password
            <input type="password" className="mt-0.5 block w-44 rounded-md border border-line bg-canvas px-2 py-1 text-[13px]" value={password} autoComplete="new-password"
              onChange={e => setPassword(e.target.value)} data-testid="portal-account-password" /></label>
          <Button size="xs" variant="accent" type="submit" disabled={busy || !username.trim() || !password} data-testid="portal-account-save">
            {busy ? <Loader2 className="animate-spin" /> : <CheckCircle2 />}Save</Button>
          <Button size="xs" variant="ghost" type="button" onClick={() => { setOpen(false); setPassword(''); }} disabled={busy}>Cancel</Button>
        </form>
      ) : (
        <div className="flex flex-wrap items-center gap-2">
          <Button size="xs" variant="outline" onClick={() => { setUsername(account.source === 'settings' ? account.username ?? '' : ''); setOpen(true); }}
            disabled={busy} data-testid="portal-account-open"><KeyRound />{account.source === 'settings' ? 'Change the account' : 'Save an account'}</Button>
          {account.source === 'settings' && (
            <Button size="xs" variant="ghost" onClick={() => void act(() => api.forgetPortalAccount())} disabled={busy} data-testid="portal-account-forget">
              {busy ? <Loader2 className="animate-spin" /> : <Trash2 />}Remove it</Button>
          )}
        </div>
      )}
      {error && <p className="text-xs text-danger" role="alert">{error}</p>}
    </div>
  );
}

/** Where a check that found no sign-in ended up: the page's title and host say whether it is the sign-in page. */
function landed(p: PortalCheck['portals'][number]): string {
  const where = [p.title, p.host].filter(Boolean).join(' · ');
  return where ? ` (${where})` : '';
}

/** Signing in to the company portals in Wizard's own browser: a visible window opens on this PC with one tab per
 * portal; the person signs in and closes it, and Gemini then reads the portals in the background with that sign-in.
 * `developer`: the portal maps too (Settings in developer mode); without it, only the sign-in. */
export function PortalSignIn({compact = false, developer = true}: {compact?: boolean; developer?: boolean}) {
  const [status, setStatus] = useState<PortalStatus | null | 'none'>(null);
  const [busy, setBusy] = useState<'sign-in' | 'done' | 'check' | null>(null);
  const [check, setCheck] = useState<PortalCheck | null>(null);
  const [error, setError] = useState<string | null>(null);

  // What this pane reads is what the yellow bar at the top and the stage show too.
  const show = useCallback((next: PortalStatus) => { setStatus(next); setSignIn(next.sign_in, true); }, []);
  const load = useCallback(() => {
    api.portals().then(show).catch(e => setStatus(e instanceof ApiError && e.status === 404 ? 'none' : null));
  }, [show]);
  useEffect(load, [load]);

  async function act(kind: 'sign-in' | 'done' | 'check') {
    setBusy(kind); setError(null);
    try {
      if (kind === 'check') { setCheck(await api.portalCheck()); load(); }
      else show(kind === 'sign-in' ? await api.portalSignIn() : await api.portalSignedIn());
    } catch (e) {
      setError(e instanceof Error ? e.message : 'That did not work.');
    } finally {
      setBusy(null);
    }
  }

  if (status === null) return null;
  if (status === 'none') {
    return compact ? null : <p className="mt-3 text-xs text-ink-3" data-testid="portals-none">{developer
      ? "Fill in a portal's address and save: Wizard restarts and the sign-in button appears here."
      : 'No portals are set up on this PC yet. They come with the company settings file (Quick setup).'}</p>;
  }
  return (<>
    <div className={cn('space-y-2', compact ? '' : 'mt-3 rounded-lg bg-surface px-3 py-3')} data-testid="portal-sign-in">
      {!compact && (<>
        <p className="flex items-center gap-1.5 text-xs text-ink-2"><Globe className="size-3.5" />
          {status.browser} · {status.portals.map(portalLabel).join(', ')}
          {status.last_sign_in ? ` · last signed in ${formatDate(status.last_sign_in, true)}` : ' · not signed in yet'}</p>
        <p className="text-xs text-ink-3" data-testid="portal-sign-in-why">{status.sign_in?.why ?? WHY} Then the bar at the top of
          Wizard (and the button at the top of the screen) turns yellow and names that portal; a portal your question did not
          need never asks.</p>
      </>)}
      {status.signing_in ? (
        <div className="flex flex-wrap items-center gap-2">
          <p className="flex-1 text-xs text-ink-2" role="status">A Wizard browser window is open on this PC. Sign in to each portal there, then close the window or press Done.</p>
          <Button size="xs" variant="accent" onClick={() => void act('done')} disabled={busy !== null} data-testid="portal-done">
            {busy === 'done' ? <Loader2 className="animate-spin" /> : <CheckCircle2 />}Done</Button>
        </div>
      ) : (
        <div className="flex flex-wrap items-center gap-2">
          <Button size="xs" variant={compact ? 'accent' : 'outline'} onClick={() => void act('sign-in')} disabled={busy !== null} data-testid="portal-sign-in-open">
            {busy === 'sign-in' ? <Loader2 className="animate-spin" /> : <LogIn />}Sign in to the portals</Button>
          {!compact && (
            <Button size="xs" variant="ghost" onClick={() => void act('check')} disabled={busy !== null} data-testid="portal-check">
              {busy === 'check' ? <Loader2 className="animate-spin" /> : <CheckCircle2 />}Check sign-in</Button>
          )}
        </div>
      )}
      {check && (
        <ul className="space-y-1 text-xs" data-testid="portal-check-result">
          {check.portals.map(p => (
            <li key={p.id} className={cn('flex items-center gap-1.5', p.signed_in ? 'text-emerald-800' : 'text-danger')}>
              {p.signed_in ? <CheckCircle2 className="size-3.5" /> : <XCircle className="size-3.5" />}
              {p.name}: {p.signed_in ? 'signed in' : p.state === 'unreachable' ? `could not be loaded: ${p.error ?? 'no answer'}` : p.error ?? `asks for a sign-in${landed(p)}`}
            </li>
          ))}
        </ul>
      )}
      {error && <p className="text-xs text-danger" role="alert">{error}</p>}
      {!compact && status.account && <AutoSignIn account={status.account} onChange={account => setStatus({...status, account})} />}
      {!compact && !!status.history?.length && (
        <details className="text-xs text-ink-3" data-testid="portal-sign-in-history">
          <summary className="cursor-pointer">What happened to your sign-ins lately</summary>
          <ul className="mt-1 space-y-0.5">
            {status.history.slice(0, 12).map((h, i) => <li key={`${h.at}-${i}`}>{formatDate(h.at, true)} · {h.portal}: {h.what}</li>)}
          </ul>
        </details>
      )}
    </div>
    {!compact && developer && <PortalMaps status={status} onChange={setStatus} />}
  </>);
}
