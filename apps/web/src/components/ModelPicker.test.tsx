import {afterEach, describe, expect, it, vi} from 'vitest';
import {cleanup, fireEvent, render, screen, waitFor} from '@testing-library/react';
import {api, ApiError} from '@/api';
import {Composer} from './Composer';
import {chosenLabel, ModelPicker} from './ModelPicker';
import {UsageSettings} from './UsageSettings';
import {TooltipProvider} from './ui/menu';
import type {ModelAccounts, ModelProvider, UsageSummary} from '@/types';

const provider = (id: ModelProvider['id'], name: string, signedIn: boolean, models: [string, string][], model = models[0][0]): ModelProvider => ({
  id, name, signed_in: signedIn, account: signedIn ? 'person@example.test' : null, detail: null, method: signedIn ? 'oauth' : null,
  models: models.map(([m, n]) => ({id: m, name: n})), model, custom: id !== 'gemini'});
const usage = (more: Partial<UsageSummary> = {}): UsageSummary => ({
  guard: 'standard', default: 'standard', claude_month_usd: null, today: {}, month: {}, limits: {},
  levels: [{id: 'careful', name: 'Careful', answer: 400_000, day: 3_000_000, about: 'Short runs.'},
    {id: 'standard', name: 'Standard', answer: 1_000_000, day: 8_000_000, about: 'Room for a long question.'},
    {id: 'generous', name: 'Generous', answer: 3_000_000, day: 30_000_000, about: 'For heavy work.'},
    {id: 'off', name: 'Off', answer: null, day: null, about: 'No limit but the plan’s own.'}], ...more});
const accounts = (chosen: ModelProvider['id'], more: Partial<ModelAccounts> = {}, signedIn: Partial<Record<ModelProvider['id'], boolean>> = {}): ModelAccounts => {
  const providers = [
    provider('gemini', 'Gemini', signedIn.gemini ?? true, [['gemini-3.8-flash', 'gemini-3.8-flash'], ['gemini-3.8-pro', 'gemini-3.8-pro']]),
    provider('chatgpt', 'ChatGPT', signedIn.chatgpt ?? true, [['gpt-6.2-sol', 'GPT-6.2 Sol'], ['gpt-6.1-terra', 'GPT-6.1 Terra']]),
    provider('claude-code', 'Claude Code', signedIn['claude-code'] ?? false, [['default', 'Your plan’s default'], ['opus', 'opus']]),
  ];
  return {enabled: true, provider: chosen, model: providers.find(p => p.id === chosen)!.model, providers,
    eco: {on: false, wanted: false, available: true, reason: null, worker: {name: 'Gemini', model: 'gemini-3.8-flash'}}, usage: usage(), ...more};
};
const picker = (models: ModelAccounts, onModels = vi.fn(), onAccount = vi.fn()) => {
  vi.spyOn(api, 'models').mockResolvedValue(models);
  render(<TooltipProvider><ModelPicker models={models} onModels={onModels} onAccount={onAccount} /></TooltipProvider>);
  return {onModels, onAccount};
};
const open = async () => {
  fireEvent.keyDown(screen.getByTestId('model-picker'), {key: 'Enter'});
  await screen.findByTestId('model-menu');
};

afterEach(() => { cleanup(); vi.restoreAllMocks(); });

describe('the model picker beside the question box', () => {
  it('is in the composer once the server offers the sign-ins, and names the model that answers', () => {
    const none = render(<TooltipProvider><Composer busy={false} draft="" onDraftChange={() => {}} onSubmit={vi.fn()} /></TooltipProvider>);
    expect(screen.queryByTestId('model-picker')).toBeNull();
    none.unmount();
    render(<TooltipProvider><Composer busy={false} draft="" onDraftChange={() => {}} onSubmit={vi.fn()}
      models={accounts('chatgpt')} onModels={vi.fn()} onAccount={vi.fn()} /></TooltipProvider>);
    const button = screen.getByTestId('model-picker');
    expect(button.textContent).toBe('GPT-6.2 Sol');
    expect(button.getAttribute('aria-label')).toBe('Model: ChatGPT GPT-6.2 Sol');
    expect(button.dataset.provider).toBe('chatgpt');
  });

  it('names a Claude plan’s default model simply', () => {
    expect(chosenLabel(accounts('claude-code', {}, {'claude-code': true}))).toBe('Claude');
    expect(chosenLabel(accounts('gemini'))).toBe('gemini-3.8-flash');
  });

  it('lists every model of the sign-ins the person has, and saves the one they pick', async () => {
    const chosen = accounts('chatgpt');
    chosen.providers[1].model = 'gpt-6.1-terra'; chosen.model = 'gpt-6.1-terra';
    const choose = vi.spyOn(api, 'chooseModel').mockResolvedValue(chosen);
    const {onModels} = picker(accounts('gemini'));
    await open();
    const options = screen.getAllByTestId('model-option');
    expect(options.map(o => `${o.dataset.provider}/${o.dataset.model}`)).toEqual([
      'gemini/gemini-3.8-flash', 'gemini/gemini-3.8-pro', 'chatgpt/gpt-6.2-sol', 'chatgpt/gpt-6.1-terra']);
    expect(options.filter(o => o.dataset.current).map(o => o.dataset.model)).toEqual(['gemini-3.8-flash']);
    fireEvent.click(options[3]);
    await waitFor(() => expect(onModels).toHaveBeenCalledWith(chosen));
    expect(choose).toHaveBeenCalledWith('chatgpt', 'gpt-6.1-terra');
    await waitFor(() => expect(screen.getByTestId('model-picker').textContent).toBe('GPT-6.1 Terra'));
  });

  it('offers the sign-in, not a list, for a provider the person has not signed in to', async () => {
    const {onAccount} = picker(accounts('gemini'));
    await open();
    const missing = screen.getAllByTestId('model-sign-in');
    expect(missing.map(m => [m.dataset.provider, m.textContent])).toEqual([['claude-code', 'Use your Claude plan…']]);
    fireEvent.click(missing[0]);
    expect(onAccount).toHaveBeenCalledTimes(1);
  });

  it('switches Eco on and shows it on the button', async () => {
    const on = accounts('chatgpt', {eco: {on: true, wanted: true, available: true, reason: null, worker: {name: 'Gemini', model: 'gemini-3.8-flash'}}});
    const options = vi.spyOn(api, 'modelOptions').mockResolvedValue(on);
    const {onModels} = picker(accounts('chatgpt'));
    await open();
    const toggle = screen.getByTestId('eco-toggle');
    expect(toggle.textContent).toContain('ChatGPT plans the question and writes the answer; Gemini gathers the data in between.');
    fireEvent.click(toggle);
    await waitFor(() => expect(onModels).toHaveBeenCalledWith(on));
    expect(options).toHaveBeenCalledWith({eco: true});
    await waitFor(() => expect(screen.getByTestId('model-picker').dataset.eco).toBe('true'));
    expect(screen.getByTestId('model-picker').getAttribute('aria-label')).toBe('Model: ChatGPT GPT-6.2 Sol, Eco');
  });

  it('says why Eco cannot be used, and what the server refused', async () => {
    const reason = 'Link your Google account first: in Eco, Gemini gathers the data.';
    picker(accounts('chatgpt', {eco: {on: false, wanted: false, available: false, reason}}));
    await open();
    expect(screen.getByTestId('eco-toggle').textContent).toContain(reason);
    expect(screen.getByTestId('eco-toggle').getAttribute('aria-disabled')).toBe('true');
    vi.spyOn(api, 'modelOptions').mockRejectedValue(new ApiError('Replay mode has nothing to choose.', 400));
    fireEvent.click(screen.getAllByTestId('guard-option')[0]);
    expect((await screen.findByTestId('model-error')).textContent).toBe('Replay mode has nothing to choose.');
  });

  it('sets the usage guard and shows what today used of each plan', async () => {
    const shown = accounts('chatgpt', {usage: usage({
      today: {chatgpt: {input: 900_000, cached: 500_000, output: 30_000, units: 600_000, steps: 14, cost_usd: 0, of_day: 0.075}},
      limits: {chatgpt: {primary: {used_percent: 41.5, window_minutes: 300}, secondary: {used_percent: 12, window_minutes: 10080}}}})});
    const careful = {...shown, usage: usage({guard: 'careful'})};
    const options = vi.spyOn(api, 'modelOptions').mockResolvedValue(careful);
    picker(shown);
    await open();
    const levels = screen.getAllByTestId('guard-option');
    expect(levels.map(l => [l.dataset.level, l.getAttribute('aria-checked')])).toEqual([
      ['careful', 'false'], ['standard', 'true'], ['generous', 'false'], ['off', 'false']]);
    const line = screen.getByTestId('usage-line');
    expect(line.dataset.provider).toBe('chatgpt');
    expect(line.textContent).toContain('ChatGPT today600k of 8M');
    expect(screen.getByTestId('plan-window').textContent).toBe('Your plan, by OpenAI’s count: 42% of the 5 h · 12% of the week');
    fireEvent.click(levels[0]);
    await waitFor(() => expect(options).toHaveBeenCalledWith({guard: 'careful'}));
    await waitFor(() => expect(screen.getAllByTestId('guard-option')[0].getAttribute('aria-checked')).toBe('true'));
  });
});

describe('Usage in Your account', () => {
  it('explains the guard, switches Eco, and keeps a monthly Claude budget', async () => {
    const models = accounts('claude-code', {usage: usage({claude_month_usd: 45, month: {'claude-code': {cost_usd: 30.5, units: 2_000_000}},
      today: {'claude-code': {input: 100, cached: 0, output: 10, units: 150, steps: 1, cost_usd: 0.4, of_day: 0}}})}, {'claude-code': true});
    const options = vi.spyOn(api, 'modelOptions').mockResolvedValue(models);
    const onChanged = vi.fn();
    render(<UsageSettings models={models} onChanged={onChanged} />);
    expect(screen.getByTestId('guard-about').textContent).toContain('At about 1M weighted tokens an answer stops gathering data');
    expect(screen.getByTestId('claude-month').textContent).toBe('This month, by Claude Code’s count: $30.50 of your $45.00 budget');
    expect((screen.getByTestId('claude-month-input') as HTMLInputElement).value).toBe('45');
    fireEvent.click(screen.getByTestId('eco-setting'));
    await waitFor(() => expect(options).toHaveBeenCalledWith({eco: true}));
    fireEvent.change(screen.getByTestId('guard-setting'), {target: {value: 'off'}});
    await waitFor(() => expect(options).toHaveBeenCalledWith({guard: 'off'}));
    fireEvent.change(screen.getByTestId('claude-month-input'), {target: {value: '60'}});
    fireEvent.click(screen.getByRole('button', {name: 'Save'}));
    await waitFor(() => expect(options).toHaveBeenCalledWith({claude_month_usd: 60}));
    fireEvent.change(screen.getByTestId('claude-month-input'), {target: {value: ''}});
    fireEvent.click(screen.getByRole('button', {name: 'Save'}));
    await waitFor(() => expect(options).toHaveBeenCalledWith({claude_month_usd: 0}));
    expect(onChanged).toHaveBeenCalledTimes(4);
  });

  it('is not shown by a server that does not send usage', () => {
    const {container} = render(<UsageSettings models={{...accounts('gemini'), usage: undefined}} onChanged={vi.fn()} />);
    expect(container.textContent).toBe('');
  });
});
