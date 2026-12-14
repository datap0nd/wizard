import {useEffect, useRef, useState} from 'react';
import {ArrowUp, CornerDownRight, FolderOpen, Paperclip, Upload} from 'lucide-react';
import {cn} from '@/lib/utils';
import {PendingChip, type PendingFile} from './Attachments';
import {ModelPicker} from './ModelPicker';
import {OutputPicker} from './OutputPicker';
import {SystemsPicker} from './SystemsPicker';
import {DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger, Hint} from './ui/menu';
import type {ModelAccounts, Output, SystemInfo} from '@/types';

/** What the box holds, a question or a note while an answer runs (the API's MAX_QUESTION_CHARS). */
export const MAX_QUESTION_CHARS = 100_000;
const ACCEPT = '.pptx,.pptm,.ppsx,.ppt,.xlsx,.xlsm,.xls,.xlsb,.docx,.docm,.doc,.rtf,.csv,.tsv,.txt,.md,.json,.eml,.msg';

interface Props {
  onSubmit: (text: string) => Promise<void> | void;
  busy: boolean;
  draft: string;
  onDraftChange: (text: string) => void;
  placeholder?: string;
  disabledReason?: string | null;
  files?: PendingFile[];
  onFiles?: (files: File[]) => void;
  /** Set when "From this PC" is available (local installs). */
  onLocal?: () => void;
  onRemoveFile?: (key: string) => void;
  /** Focus the box again whenever this number changes (the desktop panel was shown). */
  focusSignal?: number;
  /** The systems picker: what this person can use, and the conversation's choice (null: Auto). */
  systems?: SystemInfo[];
  chosen?: string[] | null;
  onChoose?: (next: string[] | null) => void;
  /** Set while an answer runs: what is typed goes to Wizard as a note. live: it reaches Gemini before its next step;
   * otherwise the note stops the run and asks again. */
  steer?: {live: boolean; onSteer: (text: string) => Promise<void> | void} | null;
  /** The Output picker: an analysis or a PowerPoint presentation. */
  output?: Output;
  onOutput?: (next: Output) => void;
  /** The model picker: the sign-ins and models this person may use, what they chose, and Your account for the rest. */
  models?: ModelAccounts;
  onModels?: (models: ModelAccounts) => void;
  onAccount?: () => void;
}

/** B2B composer: one rounded surface growing to six lines; Enter submits, Shift+Enter adds a line, IME-safe. Files
 * attached here are read by Wizard before the question is sent. */
export function Composer({onSubmit, busy, draft, onDraftChange, placeholder, disabledReason, files = [], onFiles, onLocal, onRemoveFile, focusSignal,
  systems = [], chosen = null, onChoose, steer, output = 'analysis', onOutput, models, onModels, onAccount}: Props) {
  const ref = useRef<HTMLTextAreaElement>(null);
  const picker = useRef<HTMLInputElement>(null);
  const [composing, setComposing] = useState(false);
  const submitting = useRef(false);
  const reading = files.some(f => f.state === 'reading');
  // Sized again when the hint changes too (a long hint while an answer runs wraps; the resting one does not).
  const hint = `${busy && !!steer}|${steer?.live}|${disabledReason ?? ''}|${output}|${models?.model}|${models?.eco?.on}`;
  useEffect(() => {
    const el = ref.current; if (!el) return;
    el.style.height = 'auto';
    el.style.height = Math.min(24 * 6 + 20, Math.max(44, el.scrollHeight)) + 'px';
  }, [draft, hint]);
  useEffect(() => { ref.current?.focus({preventScroll: true}); }, [focusSignal]);

  const steering = busy && !!steer;
  const full = draft.length >= MAX_QUESTION_CHARS;  // a paste past the limit is cut there: say so
  async function submit() {
    const text = draft.trim();
    if (!text || (busy && !steer) || reading || submitting.current || disabledReason) return;
    submitting.current = true;
    try { await (steering ? steer!.onSteer(text) : onSubmit(text)); } finally { submitting.current = false; }
  }

  const attachButton = (
    <button type="button" aria-label="Attach a file" disabled={!!disabledReason || files.length >= 5 || steering}
      onClick={onLocal ? undefined : () => picker.current?.click()} data-testid="attach"
      className="mb-1 grid size-9 shrink-0 place-items-center rounded-full text-ink-2 transition-colors hover:bg-surface hover:text-ink disabled:text-ink-3 disabled:hover:bg-transparent">
      <Paperclip className="size-4" />
    </button>
  );

  return (
    <form className="mx-auto w-full max-w-[820px]" onSubmit={e => { e.preventDefault(); void submit(); }}>
      <div className={cn('rounded-2xl border border-line bg-canvas px-2 py-2 shadow-card transition-colors focus-within:border-line-2', disabledReason && 'opacity-70')}>
        {files.length > 0 && (
          <div className="flex flex-wrap gap-1.5 px-2 pb-1.5 pt-0.5" aria-label="Attached files">
            {files.map(file => <PendingChip key={file.key} file={file} onRemove={() => onRemoveFile?.(file.key)} />)}
          </div>
        )}
        <div className="flex items-end gap-1">
          {onFiles && (onLocal ? (
            <DropdownMenu>
              <Hint text="Attach PowerPoint, Excel, Word, email or CSV files"><DropdownMenuTrigger asChild>{attachButton}</DropdownMenuTrigger></Hint>
              <DropdownMenuContent align="start">
                <DropdownMenuItem onSelect={() => picker.current?.click()}><Upload className="size-4" />Upload a file…</DropdownMenuItem>
                <DropdownMenuItem onSelect={() => onLocal()}><FolderOpen className="size-4" />From this PC (protected files)…</DropdownMenuItem>
              </DropdownMenuContent>
            </DropdownMenu>
          ) : <Hint text="Attach PowerPoint, Excel, Word, email or CSV files">{attachButton}</Hint>)}
          <input ref={picker} type="file" multiple accept={ACCEPT} className="hidden" data-testid="file-input"
            onChange={e => { const picked = Array.from(e.target.files ?? []); e.target.value = ''; if (picked.length) onFiles?.(picked); }} />
          {onChoose && <SystemsPicker systems={systems} chosen={chosen} onChange={onChoose} disabled={!!disabledReason} running={busy} />}
          {onOutput && <OutputPicker output={output} onChange={onOutput} disabled={!!disabledReason || steering} />}
          {/* Never disabled by a missing sign-in: choosing another model is one way out of it. */}
          {models?.enabled && onModels && onAccount && <ModelPicker models={models} onModels={onModels} onAccount={onAccount} />}
          <textarea ref={ref} value={draft} rows={1} maxLength={MAX_QUESTION_CHARS} data-steering={steering || undefined}
            placeholder={disabledReason ?? (steering ? (steer!.live ? 'Tell Wizard while it works, e.g. use the weekly sell-out view'
              : 'Stop and ask again with a note, e.g. use the weekly sell-out view') : output === 'presentation' ? 'What should the presentation be about? Wizard asks which story to tell'
              : placeholder ?? 'Ask about markets, models, spend, share or switching')}
            aria-label={steering ? 'A note to Wizard while it works' : 'Your question'} disabled={!!disabledReason} onChange={e => onDraftChange(e.target.value)}
            onCompositionStart={() => setComposing(true)} onCompositionEnd={() => setComposing(false)}
            onKeyDown={e => { if (e.key === 'Enter' && !e.shiftKey && !composing && !e.nativeEvent.isComposing) { e.preventDefault(); void submit(); } }}
            className={cn('max-h-[164px] min-h-[44px] flex-1 resize-none bg-transparent py-2.5 text-[15px] leading-6 outline-none placeholder:text-ink-3', !onFiles && 'pl-2',
              // The resting hint stays on one line beside the pickers; a reason or a note's hint is read whole.
              !disabledReason && !steering && 'placeholder:overflow-hidden placeholder:text-ellipsis placeholder:whitespace-nowrap')} />
          <button type="submit" aria-label={reading ? 'Wait until the files are read' : steering ? 'Send the note to Wizard' : 'Send'}
            disabled={(busy && !steer) || reading || !draft.trim() || !!disabledReason} data-testid="send"
            className={cn('mb-1 mr-1 grid size-9 shrink-0 place-items-center rounded-full text-white transition-colors disabled:bg-surface-2 disabled:text-ink-3',
              steering ? 'bg-accent hover:bg-accent/85' : 'bg-ink hover:bg-ink/85')}>
            {steering ? <CornerDownRight className="size-4" /> : <ArrowUp className="size-4" />}
          </button>
        </div>
      </div>
      <p className="mt-1.5 text-center text-[11.5px] text-ink-3" data-testid="composer-hint">{reading ? 'Reading your files…'
        : full ? `The box holds ${MAX_QUESTION_CHARS.toLocaleString('en-US')} characters. Attach longer text as a file.` : steering
        ? (steer!.live ? 'Wizard reads your note before its next step, without starting over.' : 'Your note stops this answer and asks again with it.')
        : 'Check the evidence before acting on a number.'}</p>
    </form>
  );
}
