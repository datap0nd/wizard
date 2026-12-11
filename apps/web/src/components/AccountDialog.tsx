import {Dialog, DialogContent} from './ui/dialog';
import {GeminiLink} from './GeminiLink';
import {ModelChooser, ProviderSignIn} from './ModelAccounts';
import {RememberedNotes} from './RememberedNotes';
import type {Bootstrap, GeminiAccount, ModelAccounts, ModelProvider} from '@/types';

/** The person's own sign-ins for the model that answers (Gemini, ChatGPT, Claude) and which one they use. Wizard never
 *  sees a password: each provider's own pages handle the sign-in. */
export function AccountDialog({open, boot, onClose, onChanged, onModels}: {open: boolean; boot: Bootstrap; onClose: () => void;
  onChanged: (a: GeminiAccount) => void; onModels: (m: ModelAccounts) => void}) {
  const runtime = boot.runtime;
  const models = boot.models;
  const others = (models?.enabled ? models.providers : []).filter((p): p is ModelProvider & {id: 'chatgpt' | 'claude'} => p.id !== 'gemini');
  return (
    <Dialog open={open} onOpenChange={value => { if (!value) onClose(); }}>
      <DialogContent title="Your account" description={[boot.identity?.name, boot.identity?.email, boot.identity?.role].filter(Boolean).join(' · ')}>
        <div className="space-y-4 text-sm" data-testid="account-dialog">
          {models?.enabled && (
            <section className="rounded-xl border border-line p-4">
              <h3 className="font-semibold">Model</h3>
              <p className="mt-1 text-ink-2">Answers come from: {runtime?.label}. {runtime?.reason}</p>
              <ModelChooser models={models} onChanged={onModels} />
            </section>)}
          <section className="rounded-xl border border-line p-4">
            <h3 className="font-semibold">Gemini</h3>
            {!models?.enabled && <p className="mt-1 text-ink-2">Runtime: {runtime?.label}. {runtime?.reason}</p>}
            <GeminiLink boot={boot} onChanged={onChanged} />
          </section>
          {others.map(provider => (
            <section key={provider.id} className="rounded-xl border border-line p-4" data-testid={`account-${provider.id}`}>
              <h3 className="font-semibold">{provider.name}</h3>
              <ProviderSignIn provider={provider} onChanged={onModels} />
            </section>))}
          <RememberedNotes open={open} />
          <p className="text-xs text-ink-3">Source access comes from each system's own entitlements. Wizard shows only reports and markets you may see.</p>
        </div>
      </DialogContent>
    </Dialog>
  );
}
