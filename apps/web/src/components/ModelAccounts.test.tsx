import {afterEach, describe, expect, it, vi} from 'vitest';
import {cleanup, fireEvent, render, screen, waitFor} from '@testing-library/react';
import {api, ApiError} from '@/api';
import {answering, needsSignIn, signInWords} from '@/models';
import {ModelChooser, ProviderSignIn} from './ModelAccounts';
import type {Bootstrap, ModelAccounts, ModelProvider} from '@/types';

const provider = (id: ModelProvider['id'], name: string, signedIn: boolean, models: string[]): ModelProvider => ({
  id, name, signed_in: signedIn, account: signedIn ? 'person@example.test' : null, detail: null, method: signedIn ? 'oauth' : null,
  models, model: models[0]});
const accounts = (chosen: ModelProvider['id'], signedIn: Partial<Record<ModelProvider['id'], boolean>> = {}): ModelAccounts => {
  const providers = [
    provider('gemini', 'Gemini', signedIn.gemini ?? true, ['gemini-3.8-flash', 'gemini-3.8-pro']),
    provider('chatgpt', 'ChatGPT', signedIn.chatgpt ?? false, ['gpt-5.5', 'gpt-5.5-mini']),
    provider('claude', 'Claude', signedIn.claude ?? false, ['claude-opus-5-5', 'claude-sonnet-5-5']),
  ];
  return {enabled: true, provider: chosen, model: providers.find(p => p.id === chosen)!.model, providers};
};
const boot = (models: ModelAccounts | undefined, linked: boolean): Bootstrap => ({
  version: '0.1.0', auth: {mode: 'fixture', login_required: false}, suggestions: [], settings_editable: true,
  identity: {id: 'local-owner', name: 'Owner', email: 'person@example.test', role: 'Owner'},
  runtime: {kind: 'code-assist', label: 'Gemini Code Assist', model: 'gemini', ready: linked, reason: null},
  gemini_account: {linked, google_email: null, linked_at: null, method: null, cli_credentials_present: false, secret_store: 'DPAPI', needs_link: true},
  models,
});
const claude = (a: ModelAccounts) => a.providers[2] as ModelProvider & {id: 'claude'};
const chatgpt = (a: ModelAccounts) => a.providers[1] as ModelProvider & {id: 'chatgpt'};

afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.useRealTimers(); });

describe('which sign-in is missing', () => {
  it('is Gemini by default, and the chosen provider once the person chose another', () => {
    expect(needsSignIn(boot(accounts('gemini', {gemini: false}), false))).toBe(true);
    expect(signInWords(boot(accounts('gemini', {gemini: false}), false))).toBe('Link your Gemini account');
    // Signed in with ChatGPT and answering with it: no Gemini link is asked for.
    const chosen = boot(accounts('chatgpt', {gemini: false, chatgpt: true}), false);
    expect(needsSignIn(chosen)).toBe(false);
    expect(answering(chosen)?.name).toBe('ChatGPT');
    // An older server sends no model accounts: the Gemini link alone decides.
    expect(needsSignIn(boot(undefined, false))).toBe(true);
    expect(needsSignIn(boot(undefined, true))).toBe(false);
  });
});

describe('the model chooser', () => {
  it('saves the provider and the model the person picks, and offers no provider they have not signed in to', async () => {
    const start = accounts('gemini', {chatgpt: true});
    const choose = vi.spyOn(api, 'chooseModel').mockResolvedValue(accounts('chatgpt', {chatgpt: true}));
    const onChanged = vi.fn();
    render(<ModelChooser models={start} onChanged={onChanged} />);
    const options = Array.from(screen.getByTestId('model-provider').querySelectorAll('option'));
    expect(options.map(o => [o.value, o.disabled])).toEqual([['gemini', false], ['chatgpt', false], ['claude', true]]);
    fireEvent.change(screen.getByTestId('model-provider'), {target: {value: 'chatgpt'}});
    await waitFor(() => expect(onChanged).toHaveBeenCalledTimes(1));
    expect(choose).toHaveBeenCalledWith('chatgpt', undefined);
    fireEvent.change(screen.getByTestId('model-select'), {target: {value: 'gemini-3.8-pro'}});
    await waitFor(() => expect(choose).toHaveBeenCalledWith('gemini', 'gemini-3.8-pro'));
  });

  it('says why a choice was refused', async () => {
    vi.spyOn(api, 'chooseModel').mockRejectedValue(new ApiError('Sign in with ChatGPT first.', 409));
    render(<ModelChooser models={accounts('gemini', {chatgpt: true})} onChanged={vi.fn()} />);
    fireEvent.change(screen.getByTestId('model-provider'), {target: {value: 'chatgpt'}});
    expect((await screen.findByRole('alert')).textContent).toContain('Sign in with ChatGPT first.');
  });
});

describe('signing in with ChatGPT or Claude', () => {
  it('opens the Claude Console and signs in with the pasted code', async () => {
    const open = vi.spyOn(window, 'open').mockReturnValue(null);
    vi.spyOn(api, 'providerLinkStart').mockResolvedValue({authorize_url: 'https://platform.claude.com/oauth/authorize?x=1', state: 'st', listening: false, instructions: ''});
    const done = accounts('claude', {claude: true});
    const complete = vi.spyOn(api, 'providerLinkComplete').mockResolvedValue(done);
    const onChanged = vi.fn();
    render(<ProviderSignIn provider={claude(accounts('gemini'))} onChanged={onChanged} />);
    // Says plainly that this is the Console sign-in, not a claude.ai plan.
    expect(document.body.textContent).toContain('not to a claude.ai plan');
    const field = screen.getByLabelText('Code from the Claude Console') as HTMLInputElement;
    expect(field.disabled).toBe(true);
    fireEvent.click(screen.getByTestId('claude-start'));
    await waitFor(() => expect(field.disabled).toBe(false));
    expect(open).toHaveBeenCalledWith('https://platform.claude.com/oauth/authorize?x=1', '_blank', 'noopener');
    fireEvent.change(field, {target: {value: ' abc123#st '}});
    fireEvent.submit(field.closest('form')!);
    await waitFor(() => expect(onChanged).toHaveBeenCalledWith(done));
    expect(complete).toHaveBeenCalledWith('claude', 'st', 'abc123#st');
  });

  it('keeps an Anthropic API key instead, and shows a refusal', async () => {
    const key = vi.spyOn(api, 'claudeKey').mockRejectedValueOnce(new ApiError('Anthropic did not accept that key.', 400));
    const onChanged = vi.fn();
    render(<ProviderSignIn provider={claude(accounts('gemini'))} onChanged={onChanged} />);
    const field = screen.getByTestId('claude-key') as HTMLInputElement;
    expect(field.type).toBe('password');
    fireEvent.change(field, {target: {value: 'sk-ant-api03-not-a-real-key-000000'}});
    fireEvent.submit(field.closest('form')!);
    expect((await screen.findByRole('alert')).textContent).toContain('did not accept');
    expect(onChanged).not.toHaveBeenCalled();
    const done = accounts('claude', {claude: true});
    key.mockResolvedValueOnce(done);
    fireEvent.submit(field.closest('form')!);
    await waitFor(() => expect(onChanged).toHaveBeenCalledWith(done));
  });

  it('notices by itself when the ChatGPT sign-in came back to this PC', async () => {
    vi.useFakeTimers();
    vi.spyOn(window, 'open').mockReturnValue(null);
    vi.spyOn(api, 'providerLinkStart').mockResolvedValue({authorize_url: 'https://auth.openai.com/oauth/authorize?x=1', state: 'st', listening: true, instructions: ''});
    const done = accounts('chatgpt', {chatgpt: true});
    const poll = vi.spyOn(api, 'models').mockResolvedValue(done);
    const onChanged = vi.fn();
    render(<ProviderSignIn provider={chatgpt(accounts('gemini'))} onChanged={onChanged} />);
    fireEvent.click(screen.getByTestId('chatgpt-start'));
    await vi.waitFor(() => expect(screen.getByTestId('chatgpt-waiting')).toBeTruthy());
    await vi.advanceTimersByTimeAsync(2100);
    expect(poll).toHaveBeenCalled();
    expect(onChanged).toHaveBeenCalledWith(done);
  });

  it('shows the signed-in account and signs out', async () => {
    const signedIn = accounts('chatgpt', {chatgpt: true});
    const out = accounts('gemini');
    const unlink = vi.spyOn(api, 'providerUnlink').mockResolvedValue(out);
    const onChanged = vi.fn();
    render(<ProviderSignIn provider={chatgpt(signedIn)} onChanged={onChanged} />);
    expect(screen.getByTestId('chatgpt-signed-in').textContent).toContain('person@example.test');
    fireEvent.click(screen.getByTestId('chatgpt-sign-out'));
    await waitFor(() => expect(onChanged).toHaveBeenCalledWith(out));
    expect(unlink).toHaveBeenCalledWith('chatgpt');
  });
});
