import {afterEach, describe, expect, it, vi} from 'vitest';
import {act, cleanup, fireEvent, render, screen, waitFor} from '@testing-library/react';
import {api} from '@/api';
import {resetSignIn} from '@/portalSignIn';
import type {PortalAccount, PortalStatus} from '@/types';
import {MappingHealthPanel} from './MappingHealth';
import {PortalSignIn} from './PortalSignIn';

afterEach(() => { cleanup(); vi.restoreAllMocks(); act(() => resetSignIn()); });

const account = (extra: Partial<PortalAccount> = {}): PortalAccount => ({can_save: true, on: false, username: null, source: null, paused: null,
  environment: ['WIZARD_PORTAL_SIGN_IN_USER', 'WIZARD_PORTAL_SIGN_IN_PASSWORD'], ...extra});
const status = (extra: Partial<PortalStatus> = {}): PortalStatus => ({browser: 'Google Chrome', signing_in: false, running: false, last_sign_in: null,
  portals: [{id: 'gscm', name: 'GSCM', host: 'gscm.corp.example.com'}], account: account(), keep_signed_in_h: 8, history: [], ...extra});

describe('Settings → Portals: let Wizard sign in by itself', () => {
  it('saves the account the person types and never shows the password again', async () => {
    vi.spyOn(api, 'portals').mockResolvedValue(status());
    const save = vi.spyOn(api, 'portalAccount').mockResolvedValue({account: account({on: true, username: 'owner.name', source: 'settings'})});
    render(<PortalSignIn developer={false} />);
    fireEvent.click(await screen.findByTestId('portal-account-open'));
    fireEvent.change(screen.getByTestId('portal-account-user'), {target: {value: 'owner.name'}});
    fireEvent.change(screen.getByTestId('portal-account-password'), {target: {value: 'a-secret-word'}});
    fireEvent.click(screen.getByTestId('portal-account-save'));
    await waitFor(() => expect(screen.getByTestId('portal-account-state').textContent).toContain('Wizard signs in as owner.name'));
    expect(save).toHaveBeenCalledExactlyOnceWith('owner.name', 'a-secret-word');
    expect(screen.queryByTestId('portal-account-password')).toBeNull();
    expect(document.body.textContent).not.toContain('a-secret-word');
  });

  it('calls the store protected only where Windows protects it', async () => {
    vi.spyOn(api, 'portals').mockResolvedValue(status({account: account({protected: false})}));
    render(<PortalSignIn developer={false} />);
    expect((await screen.findByTestId('portal-account')).textContent).toContain('this computer has no Windows protected store');
    expect(screen.getByTestId('portal-account').textContent).not.toContain("this PC's protected store");
  });

  it('says when a portal refused the account, where it comes from, and what happened lately', async () => {
    vi.spyOn(api, 'portals').mockResolvedValue(status({
      account: account({username: 'owner.name', source: 'settings', paused: {at: '2026-12-14T08:00:00', why: 'GSCM: the portal did not let the saved account in'}}),
      history: [{at: '2026-12-14T08:00:00', portal: 'GSCM', what: 'a read needed it and its sign-in had ended'}]}));
    const forget = vi.spyOn(api, 'forgetPortalAccount').mockResolvedValue({account: account()});
    render(<PortalSignIn developer={false} />);
    expect((await screen.findByTestId('portal-account-state')).textContent).toContain('Not used: GSCM: the portal did not let the saved account in');
    expect(screen.getByTestId('portal-sign-in-history').textContent).toContain('GSCM: a read needed it and its sign-in had ended');
    expect(screen.getByTestId('portal-sign-in-why').textContent).toContain('a portal your question did not need never asks');
    fireEvent.click(screen.getByTestId('portal-account-forget'));
    await waitFor(() => expect(screen.queryByTestId('portal-account-state')).toBeNull());
    expect(forget).toHaveBeenCalledOnce();
  });

  it('names the environment variables when the account comes from the PC', async () => {
    vi.spyOn(api, 'portals').mockResolvedValue(status({account: account({on: true, username: 'owner.name', source: 'environment'})}));
    render(<PortalSignIn developer={false} />);
    expect((await screen.findByTestId('portal-account-state')).textContent).toContain('WIZARD_PORTAL_SIGN_IN_USER and WIZARD_PORTAL_SIGN_IN_PASSWORD');
    expect(screen.queryByTestId('portal-account-forget')).toBeNull();
  });
});

describe('Settings → Mapping health', () => {
  it('shows each platform by maturity, its last verification and the failures still open', async () => {
    vi.spyOn(api, 'mappingHealth').mockResolvedValue({states: {verified: 'Wizard proved the read itself'}, platforms: [
      {platform: 'gscm', name: 'GSCM', kind: 'portal', accessibility: {sign_in: 'signed_in', blocked_reports: 0},
        coverage: {reports: 4, verified: 1, executable: 1, discovered: 2, readable: 2, readable_share: 0.5, verified_share: 0.25},
        last_verification: '2026-12-10T08:00:00', completeness: {reports_worked_on: 2, with_filters: 1, with_columns: 0.5},
        execution: {reads: 5, returned_rows: 4, did_not: 1, success_rate: 0.8, last_good_read: '2026-12-13T09:00:00', open_failures_total: 1,
          open_failures: [{target: 'report:as470', at: '2026-12-13T10:00:00', outcome: 'failed', kind: 'schema_change', times_failed: 2, tried: ['script actual-sales']}]},
        scripts: {in_sync: 1, conflict: 1}},
      {platform: 'postgresql', name: 'AI Team Database', kind: 'database', coverage: {dataset_notes: 12, note: 'Not reconciled'},
        execution: {reads: 0, returned_rows: 0, did_not: 0, success_rate: null, last_good_read: null, open_failures: [], open_failures_total: 0}},
      {platform: 'knowledge', name: 'Knowledge base', kind: 'knowledge', coverage: {notes: 40, reviewed_share: 0.4},
        outstanding: {links_to_missing_notes: ['a → b'], links_to_missing_notes_total: 1}}]});
    render(<MappingHealthPanel active />);
    const platforms = await screen.findAllByTestId('health-platform');
    expect(platforms.map(p => p.dataset.platform)).toEqual(['gscm', 'postgresql', 'knowledge']);
    expect(platforms[0].textContent).toContain('4 reports · 50% readable · 25% verified');
    expect(platforms[0].textContent).toContain('1 verified');
    expect(platforms[0].textContent).toContain('reads: 4 returned rows, 1 did not (80%)');
    expect(platforms[0].textContent).toContain('1 conflict');
    expect(screen.getByTestId('health-failures').textContent).toContain('report as470: schema change');
    expect(screen.getByTestId('health-failures').textContent).toContain('tried: script actual-sales');
    expect(platforms[1].textContent).toContain('12 dataset notes · not reconciled on this PC yet');
    expect(platforms[2].textContent).toContain('1 link(s) to notes that do not exist: a → b');
  });
});
