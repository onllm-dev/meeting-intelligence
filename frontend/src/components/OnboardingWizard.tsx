// ui-craft-detect-ignore-file: keep the existing animated glass modal style;
// a native dialog migration would change the app's shared modal look.
// First-run setup. Keeps the existing glass modal style and is reachable
// again from Settings. Escape does not dismiss the first run.
import { useCallback, useEffect, useRef, useState } from 'react';
import { AnimatePresence, motion } from 'framer-motion';
import {
  AlertTriangle, ArrowLeft, ArrowRight, CheckCircle2, Cpu, HardDrive,
  Loader2, Lock, Server, Sparkles, UserRound, XCircle,
} from 'lucide-react';
import { api } from '../lib/api';
import { cn } from '../lib/utils';
import type { SetupCheck } from '../types';

interface SettingsShape {
  agent_name?: string;
  user_name?: string;
  storage_path?: string;
}

interface OnboardingWizardProps {
  isOpen: boolean;
  firstRun: boolean;
  onClose: () => void;
  onFinished: (settings: SettingsShape & { onboarded: number }) => void;
}

const STEPS = ['Welcome', 'You', 'Storage', 'AI providers', 'System check', 'Done'];

type TestState = 'idle' | 'testing' | 'ok' | 'error';

function statusIcon(status: SetupCheck['status']) {
  if (status === 'ok') {
    return <CheckCircle2 className="h-4 w-4 shrink-0 text-green-400" aria-hidden="true" />;
  }
  if (status === 'warn') {
    return <AlertTriangle className="h-4 w-4 shrink-0 text-amber-400" aria-hidden="true" />;
  }
  return <XCircle className="h-4 w-4 shrink-0 text-red-400" aria-hidden="true" />;
}

function statusLabel(status: SetupCheck['status']): string {
  return status === 'ok' ? 'OK' : status === 'warn' ? 'Warning' : 'Problem';
}

export function OnboardingWizard({
  isOpen, firstRun, onClose, onFinished,
}: OnboardingWizardProps) {
  const [step, setStep] = useState(0);
  const [settings, setSettings] = useState<SettingsShape>({});
  const [minimaxKey, setMinimaxKey] = useState('');
  const [deepseekKey, setDeepseekKey] = useState('');
  const [useLocal, setUseLocal] = useState(false);
  const [checks, setChecks] = useState<SetupCheck[]>([]);
  const [checksLoading, setChecksLoading] = useState(false);
  const [checksError, setChecksError] = useState<string | null>(null);
  const [testStates, setTestStates] = useState<Record<'minimax' | 'deepseek', TestState>>({
    minimax: 'idle', deepseek: 'idle',
  });
  const [testMessages, setTestMessages] = useState<Record<string, string>>({});
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const panelRef = useRef<HTMLDivElement>(null);

  const loadSettings = useCallback(async (): Promise<void> => {
    setLoadError(null);
    try {
      const data = await api.settings();
      setSettings({
        agent_name: typeof data.agent_name === 'string' ? data.agent_name : 'Notetaker',
        user_name: typeof data.user_name === 'string' ? data.user_name : '',
        storage_path: typeof data.storage_path === 'string' ? data.storage_path : '',
      });
    } catch (err) {
      setLoadError(err instanceof Error ? err.message : 'Could not load your settings');
      setSettings({ agent_name: 'Notetaker', user_name: '', storage_path: '' });
    }
  }, []);

  useEffect(() => {
    if (!isOpen) return;
    setStep(0);
    setError(null);
    setMinimaxKey('');
    setDeepseekKey('');
    setTestStates({ minimax: 'idle', deepseek: 'idle' });
    setTestMessages({});
    void loadSettings();
  }, [isOpen, loadSettings]);

  const loadChecks = useCallback(async (refresh: boolean) => {
    setChecksLoading(true);
    setChecksError(null);
    try {
      const data = await api.setupChecks(refresh);
      setChecks(data.checks || []);
    } catch (err) {
      setChecksError(err instanceof Error ? err.message : 'Could not run the system check');
    } finally {
      setChecksLoading(false);
    }
  }, []);

  useEffect(() => {
    if (!isOpen) return;
    if (step === 2) void loadChecks(false);
    if (step === 5) void loadChecks(true);
  }, [isOpen, step, loadChecks]);

  useEffect(() => {
    if (!isOpen) return;
    const timer = window.setTimeout(() => {
      panelRef.current?.querySelector<HTMLElement>('[data-autofocus]')?.focus();
    }, 30);
    return () => window.clearTimeout(timer);
  }, [isOpen, step]);

  useEffect(() => {
    if (!isOpen) return;
    function onKeyDown(event: KeyboardEvent) {
      if (event.key !== 'Escape') return;
      event.preventDefault();
      if (!firstRun) onClose();
    }
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [isOpen, firstRun, onClose]);

  async function saveProfile(): Promise<void> {
    const payload: Record<string, unknown> = {};
    if (settings.user_name?.trim()) payload.user_name = settings.user_name.trim();
    if (settings.agent_name?.trim()) payload.agent_name = settings.agent_name.trim();
    if (settings.storage_path?.trim()) payload.storage_path = settings.storage_path.trim();
    if (Object.keys(payload).length === 0) return;
    const updated = await api.updateSettings(payload);
    setSettings((current) => ({
      ...current,
      agent_name: (updated.agent_name as string) || current.agent_name,
      user_name: (updated.user_name as string) ?? current.user_name,
      storage_path: (updated.storage_path as string) || current.storage_path,
    }));
  }

  async function saveProviders(): Promise<void> {
    const payload: { minimax?: string; deepseek?: string; use_local: boolean } = {
      use_local: useLocal,
    };
    if (minimaxKey.trim()) payload.minimax = minimaxKey.trim();
    if (deepseekKey.trim()) payload.deepseek = deepseekKey.trim();
    await api.setupKeys(payload);
  }

  async function testProvider(provider: 'minimax' | 'deepseek'): Promise<void> {
    setTestStates((current) => ({ ...current, [provider]: 'testing' }));
    setTestMessages((current) => ({ ...current, [provider]: '' }));
    try {
      const typed = provider === 'minimax' ? minimaxKey.trim() : deepseekKey.trim();
      if (typed) await api.setupKeys({ [provider]: typed });
      const result = await api.setupTest(provider);
      setTestStates((current) => ({ ...current, [provider]: result.ok ? 'ok' : 'error' }));
      setTestMessages((current) => ({
        ...current,
        [provider]: result.ok
          ? `Connected${result.model ? ` (${result.model})` : ''}.`
          : result.error || 'The provider rejected this key.',
      }));
    } catch (err) {
      setTestStates((current) => ({ ...current, [provider]: 'error' }));
      setTestMessages((current) => ({
        ...current,
        [provider]: err instanceof Error ? err.message : 'The test could not run.',
      }));
    }
  }

  async function next(): Promise<void> {
    setError(null);
    setSaving(true);
    try {
      if (step === 1 || step === 2) await saveProfile();
      if (step === 3) await saveProviders();
      setStep((current) => Math.min(STEPS.length - 1, current + 1));
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not save this step');
    } finally {
      setSaving(false);
    }
  }

  function back(): void {
    setError(null);
    setStep((current) => Math.max(0, current - 1));
  }

  async function finish(): Promise<void> {
    setSaving(true);
    setError(null);
    try {
      const updated = await api.updateSettings({ onboarded: 1 });
      onFinished({
        agent_name: (updated.agent_name as string) || settings.agent_name,
        user_name: (updated.user_name as string) ?? settings.user_name,
        storage_path: (updated.storage_path as string) || settings.storage_path,
        onboarded: 1,
      });
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not finish setup');
    } finally {
      setSaving(false);
    }
  }

  const blocking = checks.some(
    (check) => (check.id === 'container_engine' || check.id === 'bot_image')
      && check.status === 'fail',
  );
  const storageCheck = checks.find((check) => check.id === 'storage');

  function renderStep() {
    if (step === 0) {
      return (
        <div className="space-y-4 text-sm leading-relaxed text-gray-300">
          <div className="flex h-12 w-12 items-center justify-center rounded-xl bg-gradient-to-br from-accent-purple to-accent-cyan shadow-[0_0_22px_rgba(176,97,255,0.3)]">
            <Sparkles className="h-6 w-6 text-white" aria-hidden="true" />
          </div>
          <h3 className="text-lg font-semibold text-white" data-autofocus tabIndex={-1}>
            Meeting Intelligence records your calls and writes the notes.
          </h3>
          <p>
            Your notetaker joins a Google Meet as a guest, records locally, and
            turns the call into grounded notes with cited transcript lines and
            shared screens. Everything stays on this Mac except the two optional
            cloud stages you choose next.
          </p>
          <p className="text-xs text-gray-500">
            This setup takes a minute. You can reopen it from Settings at any time.
          </p>
        </div>
      );
    }

    if (step === 1) {
      return (
        <div className="space-y-4">
          <div className="flex items-center gap-3">
            <UserRound className="h-4 w-4 text-accent-purple" aria-hidden="true" />
            <h3 className="text-sm font-medium text-gray-200">You and your notetaker</h3>
          </div>
          <label htmlFor="onboarding-user-name" className="block space-y-1.5">
            <span className="text-xs text-gray-400">Your name</span>
            <input
              id="onboarding-user-name"
              value={settings.user_name || ''}
              onChange={(event) => setSettings((current) => ({
                ...current, user_name: event.target.value,
              }))}
              maxLength={40}
              placeholder="Your name"
              data-autofocus
              data-testid="onboarding-user-name"
              className="w-full rounded-lg border border-white/10 bg-black/40 px-3 py-2 text-sm text-white focus:border-accent-purple/50 focus:outline-none focus-visible:ring-1 focus-visible:ring-accent-purple/50"
            />
          </label>
          <label htmlFor="onboarding-agent-name" className="block space-y-1.5">
            <span className="text-xs text-gray-400">
              Your notetaker's name in Google Meet
            </span>
            <input
              id="onboarding-agent-name"
              value={settings.agent_name || ''}
              onChange={(event) => setSettings((current) => ({
                ...current, agent_name: event.target.value,
              }))}
              maxLength={40}
              placeholder="Notetaker"
              data-testid="onboarding-agent-name"
              className="w-full rounded-lg border border-white/10 bg-black/40 px-3 py-2 text-sm text-white focus:border-accent-purple/50 focus:outline-none focus-visible:ring-1 focus-visible:ring-accent-purple/50"
            />
          </label>
          <p className="text-xs text-gray-500">
            This is the name people see when it joins. 1 to 40 characters.
          </p>
        </div>
      );
    }

    if (step === 2) {
      return (
        <div className="space-y-4">
          <div className="flex items-center gap-3">
            <HardDrive className="h-4 w-4 text-accent-purple" aria-hidden="true" />
            <h3 className="text-sm font-medium text-gray-200">Where recordings stay</h3>
          </div>
          <label htmlFor="onboarding-storage" className="block space-y-1.5">
            <span className="text-xs text-gray-400">Storage folder</span>
            <input
              id="onboarding-storage"
              value={settings.storage_path || ''}
              onChange={(event) => setSettings((current) => ({
                ...current, storage_path: event.target.value,
              }))}
              data-autofocus
              data-testid="onboarding-storage"
              className="w-full rounded-lg border border-white/10 bg-black/40 px-3 py-2 text-sm text-white focus:border-accent-purple/50 focus:outline-none focus-visible:ring-1 focus-visible:ring-accent-purple/50"
            />
          </label>
          <p className="text-xs text-gray-500">
            {storageCheck
              ? storageCheck.detail
              : 'Audio, frames and events for each call are written here.'}
          </p>
          <p className="text-xs text-gray-500" data-testid="onboarding-storage-free">
            {storageCheck?.fix || 'Raw files are kept for the retention period in Settings.'}
          </p>
        </div>
      );
    }

    if (step === 3) {
      return (
        <div className="space-y-4">
          <div className="flex items-center gap-3">
            <Cpu className="h-4 w-4 text-accent-purple" aria-hidden="true" />
            <h3 className="text-sm font-medium text-gray-200">AI providers</h3>
          </div>
          <p className="text-xs leading-relaxed text-gray-400">
            The DeepSeek key reads the shared screen and writes the notes. Those
            two stages send selected frames and the transcript to the provider.
            Audio transcription, transliteration and search stay on this Mac.
          </p>

          {(['minimax', 'deepseek'] as const).map((provider) => (
            <div key={provider} className="space-y-1.5">
              <label
                htmlFor={`onboarding-${provider}-key`}
                className="text-xs text-gray-400"
              >
                {provider === 'minimax' ? 'MiniMax key' : 'DeepSeek key'}
                <span className="ml-1 text-gray-600">
                  ({provider === 'minimax'
                    ? 'only if screen reading is set to MiniMax'
                    : 'reads shared screens and writes the notes'})
                </span>
              </label>
              <div className="flex gap-2">
                <input
                  id={`onboarding-${provider}-key`}
                  type="password"
                  autoComplete="off"
                  value={provider === 'minimax' ? minimaxKey : deepseekKey}
                  onChange={(event) => {
                    if (provider === 'minimax') setMinimaxKey(event.target.value);
                    else setDeepseekKey(event.target.value);
                  }}
                  placeholder={provider === 'minimax' ? 'Paste the MiniMax key' : 'Paste the DeepSeek key'}
                  data-autofocus={provider === 'deepseek' ? true : undefined}
                  data-testid={`onboarding-${provider}`}
                  className="min-w-0 flex-1 rounded-lg border border-white/10 bg-black/40 px-3 py-2 text-sm text-white focus:border-accent-purple/50 focus:outline-none focus-visible:ring-1 focus-visible:ring-accent-purple/50"
                />
                <button
                  type="button"
                  onClick={() => { void testProvider(provider); }}
                  disabled={testStates[provider] === 'testing'}
                  data-testid={`onboarding-test-${provider}`}
                  className="flex items-center gap-1.5 rounded-lg border border-white/10 bg-white/5 px-3 py-2 text-xs font-medium text-gray-200 transition-colors hover:bg-white/10 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent-cyan/50 disabled:opacity-50"
                >
                  {testStates[provider] === 'testing'
                    ? <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />
                    : null}
                  Test
                </button>
              </div>
              {testMessages[provider] && (
                <p
                  role="status"
                  className={cn(
                    'text-[11px]',
                    testStates[provider] === 'ok' ? 'text-green-400' : 'text-red-400',
                  )}
                >
                  {testMessages[provider]}
                </p>
              )}
            </div>
          ))}

          <label className="flex items-start gap-2 rounded-lg border border-white/5 bg-black/20 p-3 text-xs text-gray-300">
            <input
              type="checkbox"
              checked={useLocal}
              onChange={(event) => setUseLocal(event.target.checked)}
              data-testid="onboarding-local-models"
              className="mt-0.5 h-3.5 w-3.5 accent-purple-500"
            />
            <span>
              <span className="font-medium text-gray-200">Use the local models instead.</span>
              {' '}Slower, and fully private: meeting content never leaves this Mac.
            </span>
          </label>
          <p className="flex items-center gap-1.5 text-[11px] text-gray-500">
            <Lock className="h-3 w-3" aria-hidden="true" />
            Keys are written to the local .env file and are never shown again.
          </p>
        </div>
      );
    }

    if (step === 4) {
      return (
        <div className="space-y-3">
          <div className="flex items-center justify-between gap-3">
            <div className="flex items-center gap-3">
              <Server className="h-4 w-4 text-accent-purple" aria-hidden="true" />
              <h3 className="text-sm font-medium text-gray-200">System check</h3>
            </div>
            <button
              type="button"
              onClick={() => { void loadChecks(true); }}
              disabled={checksLoading}
              data-testid="onboarding-recheck"
              className="flex items-center gap-1.5 rounded-lg border border-white/10 bg-white/5 px-2.5 py-1 text-[11px] text-gray-300 transition-colors hover:bg-white/10 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent-cyan/50 disabled:opacity-50"
            >
              {checksLoading && <Loader2 className="h-3 w-3 animate-spin" aria-hidden="true" />}
              Recheck
            </button>
          </div>

          {checksError && (
            <p className="rounded-lg border border-red-500/20 bg-red-500/5 px-3 py-2 text-xs text-red-400">
              {checksError}
            </p>
          )}

          <ul className="space-y-2" data-testid="onboarding-checks">
            {checks.map((check) => (
              <li
                key={check.id}
                data-check-id={check.id}
                data-status={check.status}
                className={cn(
                  'rounded-lg border px-3 py-2',
                  check.status === 'fail'
                    ? 'border-red-500/25 bg-red-500/[0.06]'
                    : check.status === 'warn'
                      ? 'border-amber-500/25 bg-amber-500/[0.06]'
                      : 'border-white/[0.06] bg-black/20',
                  check.id === 'container_engine' && check.status === 'warn'
                    && 'border-amber-500/40 bg-amber-500/10',
                )}
              >
                <div className="flex items-start gap-2">
                  {statusIcon(check.status)}
                  <div className="min-w-0 flex-1">
                    <div className="flex items-center gap-2">
                      <span className="text-xs font-medium text-gray-200">{check.label}</span>
                      <span className="text-[9px] uppercase tracking-wider text-gray-500">
                        {statusLabel(check.status)}
                      </span>
                    </div>
                    <p className="mt-0.5 text-[11px] leading-relaxed text-gray-400">
                      {check.detail}
                    </p>
                    {check.fix && check.status !== 'ok' && (
                      <p className="mt-1 text-[11px] leading-relaxed text-amber-300">
                        {check.fix}
                      </p>
                    )}
                  </div>
                </div>
              </li>
            ))}
            {checks.length === 0 && checksLoading && (
              <li className="rounded-lg border border-white/[0.06] bg-black/20 px-3 py-4 text-xs text-gray-500">
                Checking this Mac...
              </li>
            )}
          </ul>

          {blocking && (
            <p
              className="rounded-lg border border-red-500/30 bg-red-500/10 px-3 py-2 text-xs text-red-300"
              data-testid="onboarding-blocked"
            >
              Finish is blocked until the container engine is running and the bot
              image is built. Use the fix text above, then press Recheck.
            </p>
          )}
        </div>
      );
    }

    return (
      <div className="space-y-4 text-sm text-gray-300">
        <div className="flex h-12 w-12 items-center justify-center rounded-xl bg-green-500/15">
          <CheckCircle2 className="h-6 w-6 text-green-400" aria-hidden="true" />
        </div>
        <h3 className="text-lg font-semibold text-white" data-autofocus tabIndex={-1}>
          You are ready.
        </h3>
        <p>
          Paste a Google Meet link above and press Join when the call starts.
          {' '}The notes appear after the call ends.
        </p>
        <p className="text-xs text-gray-500">
          You can change names, keys and storage later in Settings. To reopen this
          setup, use Run setup again there.
        </p>
      </div>
    );
  }

  if (!isOpen) return null;

  return (
    <AnimatePresence>
      <motion.div
        key="backdrop"
        initial={{ opacity: 0 }}
        animate={{ opacity: 1 }}
        exit={{ opacity: 0 }}
        className="fixed inset-0 z-[60] bg-black/70 backdrop-blur-sm"
      />
      <motion.div
        key="panel"
        role="dialog"
        aria-modal="true"
        aria-labelledby="onboarding-title"
        ref={panelRef}
        initial={{ opacity: 0, scale: 0.97, y: 16 }}
        animate={{ opacity: 1, scale: 1, y: 0 }}
        exit={{ opacity: 0, scale: 0.97, y: 16 }}
        data-testid="onboarding-wizard"
        className="fixed left-1/2 top-1/2 z-[61] flex max-h-[88vh] w-full max-w-xl -translate-x-1/2 -translate-y-1/2 flex-col overflow-hidden glass-panel shadow-2xl shadow-accent-purple/20"
      >
        <div className="border-b border-white/[0.06] px-6 py-4">
          <div className="flex items-center justify-between gap-3">
            <h2 id="onboarding-title" className="text-base font-semibold text-white">
              Set up Meeting Intelligence
            </h2>
            {!firstRun && (
              <button
                type="button"
                onClick={onClose}
                aria-label="Close setup"
                className="rounded-lg bg-white/5 p-1.5 text-gray-400 transition-colors hover:bg-white/10 hover:text-white focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-accent-cyan/60"
              >
                <XCircle className="h-4 w-4" aria-hidden="true" />
              </button>
            )}
          </div>
          <ol className="mt-3 flex flex-wrap gap-1.5" aria-label="Setup steps">
            {STEPS.map((label, index) => (
              <li
                key={label}
                aria-current={index === step ? 'step' : undefined}
                className={cn(
                  'rounded-full px-2 py-0.5 text-[9px] font-medium tracking-wide',
                  index === step
                    ? 'bg-accent-purple/20 text-white'
                    : index < step
                      ? 'bg-white/5 text-gray-400'
                      : 'text-gray-600',
                )}
              >
                {index + 1}. {label}
              </li>
            ))}
          </ol>
        </div>

        {loadError && (
          <div
            className="mx-6 mt-3 flex items-center justify-between gap-3 rounded-lg border border-red-500/25 bg-red-500/[0.06] px-3 py-2 text-xs text-red-300"
            role="alert"
            data-testid="onboarding-load-error"
          >
            <span>{loadError}. Using defaults for now.</span>
            <button
              type="button"
              onClick={() => { void loadSettings(); }}
              className="rounded-md border border-red-500/30 px-2 py-1 text-[11px] text-red-200 hover:bg-red-500/10 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-red-400/60"
            >
              Retry
            </button>
          </div>
        )}
        <div className="min-h-[260px] overflow-y-auto px-6 py-5">{renderStep()}</div>

        <div className="border-t border-white/[0.06] px-6 py-4">
          {error && (
            <p className="mb-2 text-right text-xs text-red-400" role="alert">{error}</p>
          )}
          <div className="flex items-center justify-between gap-3">
            <button
              type="button"
              onClick={back}
              disabled={step === 0 || saving}
              data-testid="onboarding-back"
              className="flex items-center gap-1.5 rounded-lg px-3 py-2 text-xs font-medium text-gray-400 transition-colors hover:text-white focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-accent-cyan/60 disabled:opacity-30"
            >
              <ArrowLeft className="h-3.5 w-3.5" aria-hidden="true" />
              Back
            </button>

            {step < STEPS.length - 1 ? (
              <button
                type="button"
                onClick={() => { void next(); }}
                disabled={saving || (step === 4 && (blocking || checksLoading))}
                data-testid={step === 4 ? 'onboarding-finish' : 'onboarding-next'}
                className="flex items-center gap-1.5 rounded-lg bg-accent-purple px-4 py-2 text-sm font-medium text-white transition-colors hover:bg-accent-purple/80 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent-purple/60 disabled:opacity-40"
              >
                {saving && <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />}
                {step === 4 ? 'Finish' : 'Next'}
                {!saving && <ArrowRight className="h-3.5 w-3.5" aria-hidden="true" />}
              </button>
            ) : (
              <button
                type="button"
                onClick={() => { void finish(); }}
                disabled={saving}
                data-testid="onboarding-done"
                className="flex items-center gap-1.5 rounded-lg bg-gradient-to-r from-accent-purple to-accent-cyan px-4 py-2 text-sm font-semibold text-white transition-shadow hover:shadow-[0_5px_22px_rgba(176,97,255,0.4)] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent-cyan/60 disabled:opacity-50"
              >
                {saving && <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />}
                Start using Meeting Intelligence
              </button>
            )}
          </div>
        </div>
      </motion.div>
    </AnimatePresence>
  );
}
