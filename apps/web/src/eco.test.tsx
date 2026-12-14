import {afterEach, describe, expect, it} from 'vitest';
import {cleanup, fireEvent, render, screen} from '@testing-library/react';
import {ActivityTimeline} from './components/ActivityTimeline';
import {RunCard} from './components/RunCard';
import {TooltipProvider} from './components/ui/menu';
import {ModelNameContext, modelName, usageTotal, usageWords, workingWords} from './models';
import {applyEvent, emptyRun} from './runState';
import type {RunEvent, RunView} from './types';

afterEach(cleanup);

let seq = 0;
const ev = (type: string, payload: Record<string, unknown>): RunEvent => ({seq: ++seq, type, ts: '2026-12-14T09:00:00Z', payload});
const play = (run: RunView, ...events: RunEvent[]) => events.reduce(applyEvent, run);
const noop = () => {};
const card = (run: RunView, name = 'Gemini') => render(
  <TooltipProvider><ModelNameContext.Provider value={name}>
    <RunCard run={run} onEvidence={noop} onCheck={noop} onCancel={noop} onRetry={noop} onFeedback={noop} onEmail={noop} busy={false} />
  </ModelNameContext.Provider></TooltipProvider>);

const ECO = {lead: {name: 'ChatGPT', model: 'gpt-6.2-sol'}, worker: {name: 'Gemini', model: 'gemini-3.8-flash'}};
const started = (more: Record<string, unknown> = {}) => ev('run_started', {runtime: 'chatgpt', runtime_label: 'ChatGPT sign-in · gpt-6.2-sol', model: 'gpt-6.2-sol', name: 'ChatGPT', ...more});

describe('whose model is working', () => {
  it('is said by name: the run’s own model, never "Gemini" for someone answering with ChatGPT or Claude', () => {
    const fresh = emptyRun('run_1', 'cnv_1', 'Which market led?');
    expect(modelName(fresh)).toBe('Gemini');
    expect(modelName(fresh, 'ChatGPT')).toBe('ChatGPT');  // not started yet: the person's current model
    const run = play(fresh, started());
    expect(modelName(run)).toBe('ChatGPT');
    expect(workingWords(run, modelName(run))).toBe('ChatGPT is deciding the next step');
    // A run from before Wizard recorded the name is read from its kind.
    expect(modelName({runtime: 'claude-code', modelName: null})).toBe('Claude');
    expect(modelName({runtime: 'code-assist', modelName: null}, 'ChatGPT')).toBe('Gemini');
  });

  it('shows on the stage and in the steps while the run works', () => {
    const run = play(emptyRun('run_1', 'cnv_1', 'Which market led?'), started());
    card(run, 'Claude');
    expect(screen.getByTestId('stage-thinking').textContent).toBe('ChatGPT is deciding the next step');
    cleanup();
    card(emptyRun('run_2', 'cnv_1', 'Which market led?'), 'Claude');
    expect(screen.getByTestId('stage-thinking').textContent).toBe('Claude is deciding the next step');
  });
});

describe('an Eco run on the page', () => {
  it('says who is doing what at each part, and keeps the plan and the findings as notes under each model’s name', () => {
    let run = play(emptyRun('run_1', 'cnv_1', 'Which market led?'), started({runtime: 'eco', eco: ECO}));
    expect(run.eco).toEqual(ECO);
    run = applyEvent(run, ev('model_turn', {phase: 'plan', by: 'ChatGPT', model: 'gpt-6.2-sol'}));
    expect(workingWords(run, modelName(run))).toBe('ChatGPT is planning the approach');
    run = applyEvent(run, ev('note', {text: 'Read NERP first.', role: 'plan', by: 'ChatGPT'}));
    run = applyEvent(run, ev('model_turn', {phase: 'gather', by: 'Gemini', model: 'gemini-3.8-flash'}));
    expect(modelName(run)).toBe('Gemini');
    expect(workingWords(run, modelName(run))).toBe('Gemini is deciding the next step');
    run = applyEvent(run, ev('text_delta', {text: 'EG 1.5M [E1].', delta: true}));
    expect(workingWords(run, modelName(run))).toBe('Gemini is writing up what it found');
    run = applyEvent(run, ev('note', {text: 'EG 1.5M [E1].', role: 'findings', by: 'Gemini'}));
    expect(run.streamText).toBe('');  // Gemini's findings are a note, not the start of the answer
    run = applyEvent(run, ev('model_turn', {phase: 'answer', by: 'ChatGPT', model: 'gpt-6.2-sol'}));
    expect(workingWords(run, modelName(run))).toBe('ChatGPT is reading what Gemini found');
    run = applyEvent(run, ev('text_delta', {text: 'Egypt led', delta: true}));
    expect(workingWords(run, modelName(run))).toBe('ChatGPT is writing the answer');

    render(<ActivityTimeline run={run} onEvidence={noop} />);
    fireEvent.click(screen.getByRole('button', {name: /Step by step/}));
    expect(screen.getByTestId('eco-plan').textContent).toBe('ChatGPT’s plan: ');
    expect(screen.getByTestId('eco-findings').textContent).toBe('What Gemini found: ');
    expect(screen.getByTestId('eco-plan').parentElement?.textContent).toBe('ChatGPT’s plan: Read NERP first.');
  });

  it('drops a half-written answer when the lead could not finish, so what Gemini found can stand as the answer', () => {
    let run = play(emptyRun('run_1', 'cnv_1', 'q'), started({runtime: 'eco', eco: ECO}), ev('text_delta', {text: 'Egypt l', delta: true}));
    run = applyEvent(run, ev('eco_answer_failed', {by: 'ChatGPT', code: 'model_quota'}));
    expect(run.streamText).toBe('');
  });

  it('counts what each model used, and the finished card says who answered and with how many tokens', () => {
    let run = play(emptyRun('run_1', 'cnv_1', 'q'), started({runtime: 'eco', eco: ECO}),
      ev('model_usage', {provider: 'chatgpt', model: 'gpt-6.2-sol', input: 4_000, cached: 0, output: 200, units: 5_000, budget: 1_000_000}),
      ev('model_usage', {provider: 'gemini', model: 'gemini-3.8-flash', input: 60_000, cached: 40_000, output: 900, units: 28_500, budget: null}),
      ev('model_usage', {provider: 'chatgpt', model: 'gpt-6.2-sol', input: 21_000, cached: 0, output: 600, units: 29_000, budget: 1_000_000}));
    expect(run.usage.chatgpt).toMatchObject({input: 25_000, output: 800, steps: 2, units: 29_000, budget: 1_000_000});
    expect(usageTotal(run)).toBe(25_000 + 800 + 60_000 + 900);
    expect(usageWords(run)).toEqual(['ChatGPT gpt-6.2-sol: 25k tokens read, 800 written, 2 steps',
      'Gemini gemini-3.8-flash: 60k tokens read (40k from its cache), 900 written, 1 step']);
    run = applyEvent(run, ev('run_finished', {answer: 'Egypt led [E1].', warnings: [], written_by: 'ChatGPT'}));
    expect(run.turn).toBeNull();
    expect(run.writtenBy).toBe('ChatGPT');  // or Gemini, when it asked the person or the lead could not write
    card(run);
    const chip = screen.getByTestId('run-model');
    expect(chip.dataset.eco).toBe('true');
    expect(chip.textContent).toBe('Eco · ChatGPT + Gemini· 87k tokens');
  });

  it('a run opened again later shows its totals from the finished event, and a cost-only report is not a step', () => {
    const totals = {'claude-code': {model: 'claude-opus-5-5', input: 120_000, cached: 90_000, output: 3_000, units: 54_000, steps: 6, cost_usd: 0.31}};
    const reopened = play(emptyRun('run_1', 'cnv_1', 'q'),
      started({runtime: 'claude-code', runtime_label: 'Claude Code · opus', model: 'opus', name: 'Claude'}),
      ev('run_finished', {answer: 'Done.', usage: totals}));
    expect(usageWords(reopened)).toEqual(['Claude Code claude-opus-5-5: 120k tokens read (90k from its cache), 3k written, 6 steps, $0.31 by its own count']);
    card(reopened);
    expect(screen.getByTestId('run-model').textContent).toBe('Claude · opus· 123k tokens');
    const live = play(emptyRun('run_2', 'cnv_1', 'q'), started(),
      ev('model_usage', {provider: 'claude-code', model: 'm', input: 100, cached: 0, output: 30}),
      ev('model_usage', {provider: 'claude-code', model: 'm', input: 0, cached: 0, output: 0, cost_usd: 0.02}));
    expect(live.usage['claude-code']).toMatchObject({steps: 1, cost_usd: 0.02});
  });
});
