import {afterEach, describe, expect, it, vi} from 'vitest';
import {act, cleanup, fireEvent, render, screen, waitFor} from '@testing-library/react';
import {api} from '@/api';
import {merge, names, neededPortals, needsSignIn, resetSignIn, setSignIn, standing} from '@/portalSignIn';
import {applyEvent, emptyRun} from '@/runState';
import type {PortalSignInState, PortalStatus, RunEvent} from '@/types';
import {RunCard} from './RunCard';
import {SignInBar, useSignInWatch} from './SignInBar';
import {SystemsContext} from './SystemsStage';
import {TooltipProvider} from './ui/menu';

afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.useRealTimers(); act(() => resetSignIn()); delete (window as {chrome?: unknown}).chrome; });

const WHY = "Wizard keeps your portal sign-in going while you use a portal and renews it by itself where the portal's single sign-on allows.";
/** A read needed the portal and Wizard could not sign in by itself: the only thing that asks the person. */
const NEEDED = {needs_sign_in: true, why: 'no account is saved for Wizard to sign in with'};
type Result = PortalSignInState['portals'][number];
const result = (id: string, name: string, state: Result['state'], extra: Partial<Result> = {}): Result =>
  ({id, portal: id.split('-')[0], name, state, signed_in: state === 'signed_in', ...extra});
const reading = (portals: Result[], extra: Partial<PortalSignInState> = {}): PortalSignInState =>
  ({portals, checking: portals.some(p => p.checking), signing_in: false, checked_at: '2026-11-13T09:00:00', why: WHY, ...extra});
const status = (sign_in: PortalSignInState): PortalStatus =>
  ({browser: 'Google Chrome', signing_in: sign_in.signing_in, running: false, last_sign_in: null, portals: [], sign_in});

describe('what Wizard knows of the sign-in', () => {
  it('asks only for the portals a read needed, and shows how each stands on the stage', () => {
    const state = reading([result('gscm', 'GSCM', 'signed_out', NEEDED), result('asap', 'ASAP', 'signed_in'),
      result('bdp-superset', 'Big Data Portal: Superset', 'signed_in'), result('bdp-catalog', 'Big Data Portal: information catalog', 'signed_out')]);
    expect(names(needsSignIn(state))).toBe('GSCM');  // the catalog is signed out too, and no read asked for it
    expect(neededPortals(state)).toEqual(['gscm']);
    expect(standing(state, 'gscm')).toBe('signed_out');
    expect(standing(state, 'bdp')).toBeNull();  // signed out without a read having needed it: nothing to say
    expect(standing(state, 'asap')).toBe('signed_in');
    expect(standing(state, 'postgresql')).toBeNull();
    expect(standing(reading([result('asap', 'ASAP', 'signed_in', {checking: true})]), 'asap')).toBe('checking');
    expect(standing(reading([result('asap', 'ASAP', 'unreachable')]), 'asap')).toBe('unreachable');
  });

  it('folds a newer reading into what is known about the others', () => {
    const known = reading([result('gscm', 'GSCM', 'signed_in'), result('asap', 'ASAP', 'signed_out')]);
    const merged = merge(known, reading([result('gscm', 'GSCM', 'signed_out', {...NEEDED, checked_at: '2026-11-13T10:00:00'})]));
    expect(merged.portals.map(p => [p.id, p.state])).toEqual([['gscm', 'signed_out'], ['asap', 'signed_out']]);
    expect(merged.checked_at).toBe('2026-11-13T10:00:00');
    expect(names(needsSignIn(merged))).toBe('GSCM');
  });

  it("applies what a read found to the run's view", () => {
    const event: RunEvent = {seq: 2, type: 'portal_sign_in', ts: 't', payload: reading([result('gscm', 'GSCM', 'signed_out', NEEDED)])};
    expect(applyEvent(emptyRun('run_1', 'cnv_1', 'q'), event).signIn?.portals[0].needs_sign_in).toBe(true);
  });
});

describe('the yellow bar at the top', () => {
  it('names the portal a read needed and why, opens the sign-in window for it alone, then says it worked', async () => {
    act(() => setSignIn(reading([result('gscm', 'GSCM', 'signed_out', NEEDED), result('asap', 'ASAP', 'signed_out')]), true));
    const open = vi.spyOn(api, 'portalSignIn').mockResolvedValue(status(reading([result('gscm', 'GSCM', 'signed_out', NEEDED)], {signing_in: true})));
    const done = vi.spyOn(api, 'portalSignedIn').mockResolvedValue(status(reading([result('gscm', 'GSCM', 'signed_out', {...NEEDED, checking: true})])));
    render(<SignInBar />);
    expect(screen.getByTestId('sign-in-bar').textContent).toContain('Wizard needs you to sign in to GSCM');
    expect(screen.getByTestId('sign-in-bar').textContent).not.toContain('ASAP');
    expect(screen.getByTestId('sign-in-why').textContent).toContain('could not sign in by itself (no account is saved for Wizard to sign in with)');
    fireEvent.click(screen.getByTestId('sign-in-bar-open'));
    await waitFor(() => expect(screen.getByTestId('sign-in-bar').textContent).toContain('Sign in to GSCM in the Wizard window'));
    expect(open).toHaveBeenCalledExactlyOnceWith(['gscm']);
    fireEvent.click(screen.getByTestId('sign-in-bar-done'));
    await waitFor(() => expect(screen.getByTestId('sign-in-bar').textContent).toContain('Checking your sign-in'));
    expect(done).toHaveBeenCalledOnce();
    act(() => setSignIn(reading([result('gscm', 'GSCM', 'signed_in'), result('asap', 'ASAP', 'signed_out')]), true));
    expect(screen.queryByTestId('sign-in-bar')).toBeNull();
    expect(screen.getByTestId('sign-in-bar-back').textContent).toContain('Signed in again to GSCM');
  });

  it('stays away for a portal that is signed out when no read needed it', () => {
    // The owner, 14 Dec 2026: "I dont want that to popup when im only not signed in to asap if asap was never envolved".
    act(() => setSignIn(reading([result('gscm', 'GSCM', 'signed_in'), result('asap', 'ASAP', 'signed_out'),
      result('bdp-superset', 'Big Data Portal: Superset', 'unreachable')]), true));
    render(<SignInBar />);
    expect(screen.queryByTestId('sign-in-bar')).toBeNull();
  });

  it('reads the sign-in when Wizard opens, while a check runs, and tells WizardBar to turn its button yellow', async () => {
    vi.useFakeTimers();
    const posted: unknown[] = [];
    (window as {chrome?: unknown}).chrome = {webview: {postMessage: (m: unknown) => posted.push(m), addEventListener: () => undefined, removeEventListener: () => undefined}};
    const portals = vi.spyOn(api, 'portals')
      .mockResolvedValueOnce(status(reading([result('gscm', 'GSCM', 'signed_in', {checking: true}), result('asap', 'ASAP', 'signed_out')])))
      .mockResolvedValue(status(reading([result('gscm', 'GSCM', 'signed_out', NEEDED), result('asap', 'ASAP', 'signed_out')])));
    function Watch() { useSignInWatch(true, 0); return null; }
    render(<Watch />);
    await act(async () => { await Promise.resolve(); });
    expect(portals).toHaveBeenCalledTimes(1);
    await act(async () => { vi.advanceTimersByTime(3100); await Promise.resolve(); });
    expect(portals).toHaveBeenCalledTimes(2);
    expect(posted).toContainEqual({type: 'sign-in', portals: []});
    expect(posted[posted.length - 1]).toEqual({type: 'sign-in', portals: ['GSCM']});  // not ASAP: no read needed it
    await act(async () => { vi.advanceTimersByTime(10_000); await Promise.resolve(); });
    expect(portals).toHaveBeenCalledTimes(2);  // nothing is being checked: no more reads
  });
});

describe('the stage while Gemini decides the next step', () => {
  it('shows Sign in on the portal a read needed, and leaves one that is only signed out as it was', async () => {
    let seq = 0;
    const ev = (type: string, payload: Record<string, unknown>): RunEvent => ({seq: ++seq, type, ts: '2026-11-13T09:00:00Z', payload});
    let run = applyEvent(emptyRun('run_1', 'cnv_1', 'Weekly sell-out'), ev('run_started', {runtime: 'code-assist', runtime_label: 'x', model: 'm'}));
    run = applyEvent(run, ev('portal_sign_in', {...reading([result('gscm', 'GSCM', 'signed_out', NEEDED), result('asap', 'ASAP', 'signed_out')])}));
    const open = vi.spyOn(api, 'portalSignIn').mockResolvedValue(status(reading([result('gscm', 'GSCM', 'signed_out', NEEDED)], {signing_in: true})));
    render(
      <SystemsContext.Provider value={[{id: 'gscm', name: 'GSCM', kind: 'portal'}, {id: 'asap', name: 'ASAP', kind: 'portal'},
        {id: 'postgresql', name: 'AI Team Database', kind: 'database'}]}>
        <TooltipProvider><RunCard run={run} onEvidence={() => {}} onCheck={() => {}} onCancel={() => {}} onRetry={() => {}} onFeedback={() => {}} onEmail={() => {}} busy={false} /></TooltipProvider>
      </SystemsContext.Provider>,
    );
    const nodes = Object.fromEntries(screen.getAllByTestId('stage-node').map(n => [n.dataset.system, n]));
    expect(nodes.gscm.dataset.state).toBe('sign-in');
    expect(nodes.gscm.textContent).not.toContain('ready');
    expect(nodes.asap.textContent).toContain('ready');
    expect(nodes.postgresql.textContent).toContain('ready');
    expect(screen.getAllByTestId('stage-sign-in')).toHaveLength(1);
    fireEvent.click(screen.getByTestId('stage-sign-in'));
    await waitFor(() => expect(open).toHaveBeenCalledExactlyOnceWith(['gscm']));
    await waitFor(() => expect(screen.getByTestId('stage-sign-in').textContent).toContain('Signing in'));
  });
});

describe('whether what was asked was read', () => {
  const finished = (outcome: Record<string, unknown> | undefined) => {
    let seq = 0;
    const ev = (type: string, payload: Record<string, unknown>): RunEvent => ({seq: ++seq, type, ts: '2026-12-14T09:00:00Z', payload});
    const run = applyEvent(emptyRun('run_1', 'cnv_1', 'Sell-out'), ev('run_started', {runtime: 'code-assist', runtime_label: 'x', model: 'm'}));
    return applyEvent(run, ev('run_finished', {answer: 'Partly: ASAP only.', report_id: 'rpt_1', data_mode: 'LIVE', outcome}));
  };
  const card = (run: ReturnType<typeof finished>) => render(
    <SystemsContext.Provider value={[{id: 'gscm', name: 'GSCM', kind: 'portal'}]}>
      <TooltipProvider><RunCard run={run} onEvidence={() => {}} onCheck={() => {}} onCancel={() => {}} onRetry={() => {}} onFeedback={() => {}} onEmail={() => {}} busy={false} /></TooltipProvider>
    </SystemsContext.Provider>);

  it('says partly completed or blocked above the answer, with the source and why', () => {
    card(finished({state: 'partial', said: 'Partly completed', why: ['GSCM: the sign-in ended'], sources: []}));
    const note = screen.getByTestId('run-outcome');
    expect(note.dataset.state).toBe('partial');
    expect(note.textContent).toContain('Partly completed. Some of what this answer tried to read did not come back: GSCM: the sign-in ended.');
    cleanup();
    card(finished({state: 'blocked', said: 'Blocked', why: ['AI Team Database: no access'], sources: []}));
    expect(screen.getByTestId('run-outcome').textContent).toContain('Blocked. None of the sources this answer tried returned data: AI Team Database: no access.');
  });

  it('says nothing for a completed answer, or a run from before Wizard kept the outcome', () => {
    card(finished({state: 'completed', said: 'Completed', why: [], sources: []}));
    expect(screen.queryByTestId('run-outcome')).toBeNull();
    cleanup();
    card(finished(undefined));
    expect(screen.queryByTestId('run-outcome')).toBeNull();
  });
});
