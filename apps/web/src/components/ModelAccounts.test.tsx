import {afterEach, describe, expect, it, vi} from 'vitest';
import {cleanup, fireEvent, render, screen, waitFor} from '@testing-library/react';
import {api, ApiError} from '@/api';
import {answering, needsSignIn, signInWords} from '@/models';
import {ModelChooser, ProviderSignIn} from './ModelAccounts';
import type {Bootstrap, ModelAccounts, ModelProvider} from '@/types';

const provider = (id: ModelProvider['id'], name: string, signedIn: boolean, models: string[], more: Partial<ModelProvider> = {}): ModelProvider => ({
  id, name, signed_in: signedIn, account: signedIn ? 'person@example.test' : null, detail: null, method: signedIn ? 'oauth' : null,
  models: models.map(m => ({id: m, name: m})), model: models[0], custom: id !== 'gemini', ...more});
type SignedIn = Partial<Record<ModelProvider['id'], boolean>>;
const accounts = (chosen: ModelProvider['id'], signedIn: SignedIn = {}, more: Partial<Record<ModelProvider['id'], Partial<ModelProvider>>> = {}): ModelAccounts => {
  const providers = [
    provider('gemini', 'Gemini', signedIn.gemini ?? true, ['gemini-3.8-flash', 'gemini-3.8-pro']),
    provider('chatgpt', 'ChatGPT', signedIn.chatgpt ?? false, ['gpt-6.2-sol', 'gpt-6.1-terra'], {models_source: 'account', ...more.chatgpt}),
    provider('claude-code', 'Claude Code', signedIn['claude-code'] ?? false, ['default', 'opus'], {installed: true, ...more['claude-code']}),
    provider('claude', 'Claude API', signedIn.claude ?? false, ['claude-opus-5-5', 'claude-sonnet-5-5']),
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
const of = (a: ModelAccounts, id: ModelProvider['id']) => a.providers.find(p => p.id === id)!;
const claude = (a: ModelAccounts) => of(a, 'claude');
const chatgpt = (a: ModelAccounts) => of(a, 'chatgpt');
const claudeCode = (a: ModelAccounts) => of(a, 'claude-code');

afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.useRealTimers(); });

describe('which sign-in is missing', () => {
  it('is Gemini by default, and the chosen provider once the person chose another', () => {
    expect(needsSignIn(boot(accounts('gemini', {gemini: false}), false))).toBe(true);
    expect(signInWords(boot(accounts('gemini', {gemini: false}), false))).toBe('Link your Gemini account');
    // Signed in with ChatGPT and answering with it: no Gemini link is asked for.
    const chosen = boot(accounts('chatgpt', {gemini: false, chatgpt: true}), false);
    expect(needsSignIn(chosen)).toBe(false);
    expect(answering(chosen)?.name).toBe('ChatGPT');
    // Claude Code and an API key are not "signed in with": the words say what to do.
    expect(signInWords(boot(accounts('claude-code'), false))).toBe('Sign in to Claude Code');
    expect(signInWords(boot(accounts('claude'), false))).toBe('Add your Anthropic API key');
    expect(signInWords(boot(accounts('chatgpt'), false))).toBe('Sign in with ChatGPT');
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
    expect(options.map(o => [o.value, o.disabled])).toEqual([['gemini', false], ['chatgpt', false], ['claude-code', true], ['claude', true]]);
    fireEvent.change(screen.getByTestId('model-provider'), {target: {value: 'chatgpt'}});
    await waitFor(() => expect(onChanged).toHaveBeenCalledTimes(1));
    expect(choose).toHaveBeenCalledWith('chatgpt', undefined);
    fireEvent.change(screen.getByTestId('model-select'), {target: {value: 'gemini-3.8-pro'}});
    await waitFor(() => expect(choose).toHaveBeenCalledWith('gemini', 'gemini-3.8-pro'));
  });

  it('lists the provider’s own models by name, and takes a typed id for one the list does not have', async () => {
    const start = accounts('chatgpt', {chatgpt: true}, {chatgpt: {models: [{id: 'gpt-6.2-sol', name: 'GPT-6.2 Sol'}, {id: 'gpt-6.1-luna', name: 'GPT-6.1 Luna'}]}});
    const typed = accounts('chatgpt', {chatgpt: true});
    const choose = vi.spyOn(api, 'chooseModel').mockResolvedValue(typed);
    const onChanged = vi.fn();
    render(<ModelChooser models={start} onChanged={onChanged} />);
    const select = screen.getByTestId('model-select') as HTMLSelectElement;
    expect(Array.from(select.options).map(o => o.textContent)).toEqual(['GPT-6.2 Sol (gpt-6.2-sol)', 'GPT-6.1 Luna (gpt-6.1-luna)', 'Other model…']);
    expect(screen.queryByTestId('chatgpt-built-in')).toBeNull();
    expect(screen.queryByTestId('model-typed')).toBeNull();
    fireEvent.change(select, {target: {value: select.options[2].value}});
    expect(choose).not.toHaveBeenCalled();
    const field = screen.getByTestId('model-typed') as HTMLInputElement;
    fireEvent.change(field, {target: {value: ' gpt-6.1-terra '}});
    fireEvent.submit(field.closest('form')!);
    await waitFor(() => expect(onChanged).toHaveBeenCalledWith(typed));
    expect(choose).toHaveBeenCalledWith('chatgpt', 'gpt-6.1-terra');
    await waitFor(() => expect(screen.queryByTestId('model-typed')).toBeNull());
  });

  it('says when the ChatGPT list is the built-in one, and offers no typed id for Gemini', () => {
    render(<ModelChooser models={accounts('chatgpt', {chatgpt: true}, {chatgpt: {models_source: 'built-in'}})} onChanged={vi.fn()} />);
    expect(screen.getByTestId('chatgpt-built-in').textContent).toContain('Other model…');
    cleanup();
    render(<ModelChooser models={accounts('gemini')} onChanged={vi.fn()} />);
    expect(Array.from((screen.getByTestId('model-select') as HTMLSelectElement).options).map(o => o.textContent)).toEqual(['gemini-3.8-flash', 'gemini-3.8-pro']);
  });

  it('says why a choice was refused', async () => {
    vi.spyOn(api, 'chooseModel').mockRejectedValue(new ApiError('Sign in with ChatGPT first.', 409));
    render(<ModelChooser models={accounts('gemini', {chatgpt: true})} onChanged={vi.fn()} />);
    fireEvent.change(screen.getByTestId('model-provider'), {target: {value: 'chatgpt'}});
    expect((await screen.findByRole('alert')).textContent).toContain('Sign in with ChatGPT first.');
  });
});

describe('Claude Code, the way a Claude plan answers', () => {
  it('has no sign-in of Wizard’s own: it says to sign in in Claude Code, and checks again', async () => {
    const signedIn = accounts('gemini', {'claude-code': true});
    const check = vi.spyOn(api, 'models').mockResolvedValueOnce(accounts('gemini')).mockResolvedValueOnce(signedIn);
    const onChanged = vi.fn();
    const view = render(<ProviderSignIn provider={claudeCode(accounts('gemini'))} onChanged={onChanged} />);
    expect(screen.getByTestId('claude-code-setup').textContent).toContain('claude auth login');
    expect(screen.getByTestId('claude-code-setup').textContent).toContain('installed on this PC, but not signed in');
    expect(document.querySelector('input')).toBeNull();
    fireEvent.click(screen.getByTestId('claude-code-check'));
    await waitFor(() => expect(onChanged).toHaveBeenCalledTimes(1));
    expect(check).toHaveBeenCalledWith(true);
    expect(screen.getByTestId('claude-code-still').textContent).toBe('Still not signed in.');
    view.rerender(<ProviderSignIn provider={claudeCode(signedIn)} onChanged={onChanged} />);
    expect(screen.getByTestId('claude-code-signed-in').textContent).toContain('person@example.test');
  });

  it('says how to install it when it is not on this PC', () => {
    render(<ProviderSignIn provider={claudeCode(accounts('gemini', {}, {'claude-code': {installed: false}}))} onChanged={vi.fn()} />);
    expect(screen.getByTestId('claude-code-setup').textContent).toContain('not installed on this PC');
  });

  it('is chosen with one button once it is signed in, and says so when it answers', async () => {
    const signedIn = accounts('gemini', {'claude-code': true});
    const chosen = accounts('claude-code', {'claude-code': true});
    const choose = vi.spyOn(api, 'chooseModel').mockResolvedValue(chosen);
    const onChanged = vi.fn();
    const view = render(<ProviderSignIn provider={claudeCode(signedIn)} onChanged={onChanged} />);
    expect(screen.getByTestId('claude-code-signed-in').textContent).toContain('count against that plan’s usage');
    fireEvent.click(screen.getByTestId('claude-code-use'));
    await waitFor(() => expect(onChanged).toHaveBeenCalledWith(chosen));
    expect(choose).toHaveBeenCalledWith('claude-code');
    view.rerender(<ProviderSignIn provider={claudeCode(chosen)} chosen onChanged={onChanged} />);
    expect(screen.getByTestId('claude-code-chosen')).toBeTruthy();
    expect(screen.queryByTestId('claude-code-use')).toBeNull();
  });
});

describe('signing in with ChatGPT, or keeping an Anthropic API key', () => {
  it('keeps an Anthropic API key, and shows a refusal', async () => {
    const key = vi.spyOn(api, 'claudeKey').mockRejectedValueOnce(new ApiError('Anthropic did not accept that key.', 400));
    const onChanged = vi.fn();
    render(<ProviderSignIn provider={claude(accounts('gemini'))} onChanged={onChanged} />);
    const field = screen.getByTestId('claude-key') as HTMLInputElement;
    expect(field.type).toBe('password');
    expect(screen.queryByText('Sign in with Claude')).toBeNull();
    expect(document.body.textContent).toContain('not to a Claude plan');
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
