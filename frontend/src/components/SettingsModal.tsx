// ui-craft-detect-ignore-file: keep the existing animated glass modal style;
// a native dialog migration is a visual change outside M6.
import { useEffect, useState } from 'react';
import { motion, AnimatePresence } from 'framer-motion';
import {
  BookOpen, Bot, Check, CheckCircle2, Cpu, HardDrive, KeyRound, Loader2,
  Save, Settings, ShieldCheck, X,
} from 'lucide-react';
import { api } from '../lib/api';
import { cn } from '../lib/utils';
import type { SetupCheck } from '../types';

interface SettingsModalProps {
  isOpen: boolean;
  onClose: () => void;
  apiBase: string;
  onRunSetup?: () => void;
  onSaved?: (settings: SettingsShape) => void;
}

interface ModelEntry {
  provider: string;
  provider_name: string;
  model: string;
  display: string;
  location: 'local' | 'cloud';
  local: boolean;
  vendor?: string;
}

interface ModelsSummary {
  transcription: ModelEntry;
  vision: ModelEntry;
  notes: ModelEntry;
}

interface SettingsShape {
  agent_name?: string;
  user_name?: string;
  storage_path?: string;
  frames_per_hour?: number;
  min_frames?: number;
  max_frames?: number;
  retention_days?: number;
  vision_model?: string;
  notes_model?: string;
  vocabulary?: string[];
  onboarded?: number;
  models?: ModelsSummary;
}

type CloudProvider = 'minimax' | 'deepseek';
type KeyState = 'missing' | 'present' | 'tested';

const DETAIL_PRESETS = [
  { key: 'light', label: 'Light', frames_per_hour: 20, min_frames: 6, max_frames: 30 },
  { key: 'normal', label: 'Normal', frames_per_hour: 40, min_frames: 12, max_frames: 60 },
  { key: 'detailed', label: 'Detailed', frames_per_hour: 80, min_frames: 20, max_frames: 120 },
] as const;

type DetailPresetKey = (typeof DETAIL_PRESETS)[number]['key'];
type DetailSelection = DetailPresetKey | 'custom';

const RETENTION_OPTIONS = [
  { value: 3, label: '3 days' },
  { value: 7, label: '7 days' },
  { value: 14, label: '14 days' },
  { value: 30, label: '30 days' },
  { value: 0, label: 'Never' },
] as const;

function keyStates(checks: SetupCheck[]): Partial<Record<CloudProvider, KeyState>> {
  const states: Partial<Record<CloudProvider, KeyState>> = {};
  for (const check of checks) {
    if (!check.id.endsWith('_key')) continue;
    const provider = check.id.slice(0, -4);
    if (provider !== 'minimax' && provider !== 'deepseek') continue;
    states[provider] = check.status === 'fail'
      ? 'missing'
      : check.status === 'ok' ? 'tested' : 'present';
  }
  return states;
}

function providerLabel(entry: ModelEntry): string {
  return entry.vendor
    ? `${entry.provider_name} (through ${entry.vendor})`
    : entry.provider_name;
}

function privacySentence(models?: ModelsSummary): string {
  const clauses = ['Only localhost can reach this app.', 'Audio never leaves this Mac.'];
  const vision = models?.vision;
  const notes = models?.notes;
  const visionCloud = vision && !vision.local;
  const notesCloud = notes && !notes.local;
  if (visionCloud && notesCloud) {
    clauses.push(
      `Selected screenshots go to ${providerLabel(vision)}, and the transcript text goes to ${providerLabel(notes)} to write the notes.`,
    );
  } else {
    if (vision) {
      clauses.push(vision.local
        ? 'Selected screenshots stay on this Mac.'
        : `Selected screenshots go to ${providerLabel(vision)}.`);
    }
    if (notes) {
      clauses.push(notes.local
        ? 'Notes are written on this Mac.'
        : `The transcript text goes to ${providerLabel(notes)} to write the notes.`);
    }
  }
  return clauses.join(' ');
}

function parseVocabulary(value: string): string[] {
  const seen = new Set<string>();
  const terms: string[] = [];
  for (const part of value.split(/[,\n]/)) {
    const term = part.trim();
    if (!term) continue;
    const key = term.toLowerCase();
    if (seen.has(key)) continue;
    seen.add(key);
    terms.push(term);
  }
  return terms;
}

function hasControlChars(value: string): boolean {
  for (const char of value) {
    const code = char.codePointAt(0) ?? 0;
    if (code < 32 || (code >= 127 && code <= 159)) return true;
  }
  return false;
}

function agentNameError(value: string): string | null {
  const name = value.trim();
  if (!name) return 'Enter a name.';
  if (name.length > 40) return 'Keep the bot name to 40 characters.';
  if (hasControlChars(name)) return 'Remove control characters from the name.';
  return null;
}

function detailSelection(settings: SettingsShape): DetailSelection {
  for (const preset of DETAIL_PRESETS) {
    if (settings.frames_per_hour === preset.frames_per_hour
      && settings.min_frames === preset.min_frames
      && settings.max_frames === preset.max_frames) {
      return preset.key;
    }
  }
  return 'custom';
}

function shortVersion(version: string): string {
  return (version || '').split('-')[0];
}

export function SettingsModal({ isOpen, onClose, apiBase, onRunSetup, onSaved }: SettingsModalProps) {
  const [health, setHealth] = useState<'checking' | 'active' | 'error'>('checking');
  const [pipelineVersion, setPipelineVersion] = useState('');
  const [settings, setSettings] = useState<SettingsShape>({});
  const [vocabularyText, setVocabularyText] = useState('');
  const [saving, setSaving] = useState(false);
  const [saved, setSaved] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);
  const [providerKeyStates, setProviderKeyStates] = useState<
    Partial<Record<CloudProvider, KeyState>>
  >({});
  const [keyEditor, setKeyEditor] = useState<CloudProvider | null>(null);
  const [keyDraft, setKeyDraft] = useState('');
  const [keySaving, setKeySaving] = useState(false);
  const [testingProvider, setTestingProvider] = useState<CloudProvider | null>(null);
  const [keyMessages, setKeyMessages] = useState<
    Partial<Record<CloudProvider, { ok: boolean; text: string }>>
  >({});

  async function refreshChecks(): Promise<void> {
    try {
      const data = await api.setupChecks(true);
      setProviderKeyStates(keyStates(data.checks || []));
    } catch {
      // The Models card still renders the configured models without key state.
    }
  }

  useEffect(() => {
    if (!isOpen) return;
    setHealth('checking');
    setSaved(false);
    setSaveError(null);
    setKeyEditor(null);
    setKeyDraft('');
    setKeyMessages({});
    void refreshChecks();
    fetch(`${apiBase}/health`)
      .then((response) => response.json())
      .then((data) => {
        setHealth('active');
        setPipelineVersion(data.pipeline_version || '');
      })
      .catch(() => setHealth('error'));
    fetch(`${apiBase}/api/settings`)
      .then((response) => response.json())
      .then((data) => {
        setSettings(data);
        setVocabularyText(Array.isArray(data.vocabulary) ? data.vocabulary.join(', ') : '');
      })
      .catch(() => {
        setSettings({});
        setVocabularyText('');
      });
  }, [isOpen, apiBase]);

  async function save() {
    setSaveError(null);
    const name = settings.agent_name;
    if (name !== undefined) {
      const error = agentNameError(name);
      if (error) {
        setSaveError(error);
        return;
      }
    }
    setSaving(true);
    try {
      const payload: Record<string, unknown> = {};
      for (const key of ['storage_path', 'frames_per_hour', 'min_frames', 'max_frames', 'retention_days'] as const) {
        if (settings[key] !== undefined && settings[key] !== null) payload[key] = settings[key];
      }
      if (name !== undefined) payload.agent_name = name.trim();
      if (settings.user_name !== undefined && settings.user_name.trim()) {
        payload.user_name = settings.user_name.trim();
      }
      payload.vocabulary = parseVocabulary(vocabularyText);
      const response = await fetch(`${apiBase}/api/settings`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      const body = await response.json().catch(() => ({}));
      if (!response.ok) {
        throw new Error(body?.error?.message || 'Could not save settings');
      }
      setSettings(body);
      onSaved?.(body);
      setSaved(true);
      window.setTimeout(() => setSaved(false), 2000);
    } catch (error) {
      setSaveError(error instanceof Error ? error.message : 'Could not save settings');
    } finally {
      setSaving(false);
    }
  }

  function update<K extends keyof SettingsShape>(key: K, value: SettingsShape[K]) {
    setSettings((current) => ({ ...current, [key]: value }));
  }

  function applyDetailPreset(key: DetailPresetKey) {
    const preset = DETAIL_PRESETS.find((entry) => entry.key === key);
    if (!preset) return;
    setSettings((current) => ({
      ...current,
      frames_per_hour: preset.frames_per_hour,
      min_frames: preset.min_frames,
      max_frames: preset.max_frames,
    }));
  }

  function setKeyMessage(provider: CloudProvider, ok: boolean, text: string) {
    setKeyMessages((current) => ({ ...current, [provider]: { ok, text } }));
  }

  async function saveKey(provider: CloudProvider): Promise<void> {
    const value = keyDraft.trim();
    if (!value) {
      setKeyMessage(provider, false, 'Paste a key first.');
      return;
    }
    setKeySaving(true);
    try {
      await api.setupKeys(provider === 'minimax' ? { minimax: value } : { deepseek: value });
      setKeyDraft('');
      setKeyEditor(null);
      setKeyMessage(provider, true, 'Key saved.');
      await refreshChecks();
    } catch (error) {
      setKeyMessage(provider, false,
        error instanceof Error ? error.message : 'Could not save the key.');
    } finally {
      setKeySaving(false);
    }
  }

  async function testProvider(provider: CloudProvider): Promise<void> {
    setTestingProvider(provider);
    setKeyMessage(provider, true, '');
    try {
      const typed = keyEditor === provider ? keyDraft.trim() : '';
      if (typed) {
        await api.setupKeys(provider === 'minimax' ? { minimax: typed } : { deepseek: typed });
        setKeyDraft('');
        setKeyEditor(null);
      }
      const result = await api.setupTest(provider);
      setKeyMessage(provider, result.ok,
        result.ok
          ? `Connected${result.model ? ` (${result.model})` : ''}.`
          : result.error || 'The provider rejected this key.');
      if (result.ok || typed) await refreshChecks();
    } catch (error) {
      setKeyMessage(provider, false,
        error instanceof Error ? error.message : 'The test could not run.');
    } finally {
      setTestingProvider(null);
    }
  }

  function renderKeyControls(provider: CloudProvider) {
    const state = providerKeyStates[provider];
    const missing = state === 'missing';
    return (
      <div className="flex shrink-0 items-center gap-2">
        {missing ? (
          <button
            type="button"
            onClick={() => {
              setKeyEditor(provider);
              setKeyDraft('');
              setKeyMessage(provider, true, '');
            }}
            data-testid={`settings-add-key-${provider}`}
            className="flex items-center gap-1 rounded-full border border-accent-purple/30 bg-accent-purple/10 px-2 py-1 text-[10px] font-medium text-accent-purple transition-colors hover:bg-accent-purple/20 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-accent-purple/60"
          >
            <KeyRound className="h-3 w-3" aria-hidden="true" />
            Add key
          </button>
        ) : state ? (
          <span
            data-testid={`settings-key-${provider}`}
            className="flex items-center gap-1 rounded-full bg-green-500/10 px-2 py-1 text-[10px] font-medium text-green-400"
          >
            <Check className="h-3 w-3" aria-hidden="true" />
            Key set
          </span>
        ) : null}
        <button
          type="button"
          onClick={() => { void testProvider(provider); }}
          disabled={testingProvider === provider}
          data-testid={`settings-test-${provider}`}
          className="flex items-center gap-1 rounded-full border border-white/10 bg-white/5 px-2 py-1 text-[10px] font-medium text-gray-300 transition-colors hover:bg-white/10 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-accent-cyan/60 disabled:opacity-50"
        >
          {testingProvider === provider
            ? <Loader2 className="h-3 w-3 animate-spin" aria-hidden="true" />
            : null}
          Test
        </button>
      </div>
    );
  }

  const models = settings.models;
  const modelRows: { key: 'transcription' | 'vision' | 'notes'; label: string; entry: ModelEntry }[] =
    models ? [
      { key: 'transcription', label: 'Transcription', entry: models.transcription },
      { key: 'vision', label: 'Screen reading', entry: models.vision },
      { key: 'notes', label: 'Notes', entry: models.notes },
    ] : [];

  const selectedDetail = detailSelection(settings);
  const retentionDays = settings.retention_days ?? 7;
  const retentionKnown = RETENTION_OPTIONS.some((option) => option.value === retentionDays);

  return (
    <AnimatePresence>
      {isOpen && (
        <>
          <motion.div
            initial={{ opacity: 0 }}
            animate={{ opacity: 1 }}
            exit={{ opacity: 0 }}
            onClick={onClose}
            className="fixed inset-0 z-40 bg-black/60 backdrop-blur-sm"
          />
          <motion.div
            initial={{ opacity: 0, scale: 0.96, y: 16 }}
            animate={{ opacity: 1, scale: 1, y: 0 }}
            exit={{ opacity: 0, scale: 0.96, y: 16 }}
            data-testid="settings-modal"
            className="fixed left-1/2 top-1/2 z-50 max-h-[85vh] w-[calc(100%-1.5rem)] max-w-2xl -translate-x-1/2 -translate-y-1/2 overflow-y-auto glass-panel p-5 shadow-2xl shadow-accent-purple/20 sm:p-6 xl:max-w-3xl"
          >
            <div className="mb-6 flex items-center justify-between">
              <h2 className="flex items-center gap-2 text-xl font-bold text-white">
                <Settings className="h-5 w-5 text-accent-cyan" />
                Settings
              </h2>
              <button
                onClick={onClose}
                className="rounded-lg bg-white/5 p-1.5 text-gray-400 transition-colors hover:bg-white/10 hover:text-white focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-accent-cyan/60"
              >
                <X className="h-5 w-5" />
              </button>
            </div>

            <div className="space-y-4">
              <div className="grid gap-4 xl:grid-cols-2">
              <div className="space-y-3 rounded-xl border border-white/5 bg-black/20 p-4">
                <div className="flex items-center gap-3">
                  <Bot className="h-4 w-4 text-accent-purple" />
                  <h3 className="text-sm font-medium text-gray-200">You and the bot</h3>
                </div>
                <label className="block space-y-1.5">
                  <span className="text-xs text-gray-400">Your name</span>
                  <input
                    value={settings.user_name || ''}
                    onChange={(event) => update('user_name', event.target.value)}
                    maxLength={40}
                    data-testid="settings-user-name"
                    className="w-full rounded-lg border border-white/10 bg-black/40 px-3 py-2 text-sm text-white focus:border-accent-purple/50 focus:outline-none focus-visible:ring-1 focus-visible:ring-accent-purple/50"
                  />
                </label>
                <p className="text-xs text-gray-500">
                  Shown when you share a meeting with someone.
                </p>
                <label className="block space-y-1.5">
                  <span className="text-xs text-gray-400">Bot name</span>
                  <input
                    value={settings.agent_name || ''}
                    onChange={(event) => update('agent_name', event.target.value)}
                    maxLength={40}
                    placeholder="Notetaker"
                    data-testid="settings-agent-name"
                    className="w-full rounded-lg border border-white/10 bg-black/40 px-3 py-2 text-sm text-white focus:border-accent-purple/50 focus:outline-none focus-visible:ring-1 focus-visible:ring-accent-purple/50"
                  />
                </label>
                <p className="text-xs text-gray-500">
                  What the bot is called in Google Meet.
                </p>
              </div>

              <div className="rounded-xl border border-white/5 bg-black/20 p-4">
                <div className="mb-2 flex items-center gap-3">
                  <BookOpen className="h-4 w-4 text-accent-purple" />
                  <h3 className="text-sm font-medium text-gray-200">Vocabulary</h3>
                </div>
                <label className="block space-y-1.5">
                  <span className="text-xs text-gray-400">Names and terms</span>
                  <textarea
                    value={vocabularyText}
                    onChange={(event) => setVocabularyText(event.target.value)}
                    rows={3}
                    placeholder="Hinglish"
                    data-testid="settings-vocabulary"
                    className="w-full resize-y rounded-lg border border-white/10 bg-black/40 px-3 py-2 text-sm text-white focus:border-accent-purple/50 focus:outline-none focus-visible:ring-1 focus-visible:ring-accent-purple/50"
                  />
                </label>
                <p className="mt-2 text-xs text-gray-500">
                  Names and terms used in your meetings, one per line. Helps spell them correctly.
                </p>
              </div>
              </div>

              <div
                className="rounded-xl border border-white/5 bg-black/20 p-4"
                data-testid="settings-models"
              >
                <div className="mb-2 flex items-center gap-3">
                  <Cpu className="h-4 w-4 text-accent-purple" />
                  <h3 className="text-sm font-medium text-gray-200">Models and keys</h3>
                </div>
                {models ? (
                  <div className="space-y-2.5">
                    {modelRows.map((row) => {
                      const provider = row.entry.provider as CloudProvider;
                      const cloud = !row.entry.local
                        && (provider === 'minimax' || provider === 'deepseek');
                      const message = keyMessages[provider];
                      return (
                        <div key={row.key} data-testid={`settings-model-${row.key}`}>
                          <div className="flex items-center gap-2">
                            <span className="w-[92px] shrink-0 text-xs text-gray-500">
                              {row.label}
                            </span>
                            <span
                              className="min-w-0 flex-1 truncate text-xs text-gray-200"
                              title={row.entry.vendor
                                ? `${row.entry.display} via ${row.entry.vendor}`
                                : row.entry.display}
                            >
                              {row.entry.display}
                              <span className="text-gray-500">
                                {' · '}
                                {row.entry.location === 'local'
                                  ? 'on this Mac'
                                  : row.entry.vendor
                                    ? `via ${row.entry.vendor}`
                                    : 'cloud'}
                              </span>
                            </span>
                            {cloud && (
                              <div className="shrink-0">{renderKeyControls(provider)}</div>
                            )}
                          </div>
                          {cloud && keyEditor === provider && (
                            <div className="mt-1.5 flex flex-wrap items-center gap-2 pl-0 sm:pl-[100px]">
                              <input
                                type="password"
                                autoComplete="off"
                                value={keyDraft}
                                onChange={(event) => setKeyDraft(event.target.value)}
                                placeholder={`Paste the ${row.entry.provider_name} key`}
                                data-testid={`settings-key-input-${provider}`}
                                className="min-w-0 flex-1 rounded-lg border border-white/10 bg-black/40 px-2.5 py-1.5 text-xs text-white focus:border-accent-purple/50 focus:outline-none focus-visible:ring-1 focus-visible:ring-accent-purple/50"
                              />
                              <button
                                type="button"
                                onClick={() => { void saveKey(provider); }}
                                disabled={keySaving}
                                data-testid={`settings-save-key-${provider}`}
                                className="rounded-lg bg-accent-purple px-2.5 py-1.5 text-[11px] font-medium text-white transition-colors hover:bg-accent-purple/80 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-accent-purple/60 disabled:opacity-50"
                              >
                                Save key
                              </button>
                              <button
                                type="button"
                                onClick={() => {
                                  setKeyEditor(null);
                                  setKeyDraft('');
                                }}
                                className="rounded-lg px-2 py-1.5 text-[11px] text-gray-400 transition-colors hover:text-white focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-accent-cyan/60"
                              >
                                Cancel
                              </button>
                            </div>
                          )}
                          {cloud && message?.text && (
                            <p
                              role="status"
                              className={cn(
                                'mt-1 text-[11px] sm:pl-[100px]',
                                message.ok ? 'text-green-400' : 'text-red-400',
                              )}
                            >
                              {message.text}
                            </p>
                          )}
                        </div>
                      );
                    })}
                  </div>
                ) : (
                  <p className="text-xs text-gray-500">Model details are not available yet.</p>
                )}
                <div className="mt-3 flex items-start gap-2 rounded-lg border border-accent-purple/20 bg-accent-purple/5 p-2.5">
                  <ShieldCheck className="mt-0.5 h-3.5 w-3.5 shrink-0 text-accent-purple" />
                  <p className="text-[11px] leading-relaxed text-gray-400">
                    {privacySentence(models)}
                  </p>
                </div>
              </div>

              <div className="space-y-4 rounded-xl border border-white/5 bg-black/20 p-4">
                <div className="flex items-center gap-3">
                  <HardDrive className="h-4 w-4 text-accent-purple" />
                  <h3 className="text-sm font-medium text-gray-200">Storage</h3>
                </div>
                <label className="block space-y-1.5">
                  <span className="text-xs text-gray-400">Storage folder</span>
                  <input
                    value={settings.storage_path || ''}
                    onChange={(event) => update('storage_path', event.target.value)}
                    data-testid="settings-storage"
                    className="w-full rounded-lg border border-white/10 bg-black/40 px-3 py-2 text-sm text-white focus:border-accent-purple/50 focus:outline-none focus-visible:ring-1 focus-visible:ring-accent-purple/50"
                  />
                </label>
                <p className="text-xs text-gray-500">
                  Where meetings are saved. Changing it does not move existing meetings.
                </p>

                <div className="space-y-1.5">
                  <div className="flex items-center justify-between gap-2">
                    <span className="text-xs text-gray-400">Screenshot detail</span>
                    {selectedDetail === 'custom' && (
                      <span
                        className="text-[10px] uppercase tracking-wider text-gray-500"
                        data-testid="settings-detail-custom"
                      >
                        Custom
                      </span>
                    )}
                  </div>
                  <div
                    role="group"
                    aria-label="Screenshot detail"
                    className="grid grid-cols-3 gap-1 rounded-lg border border-white/10 bg-black/40 p-1"
                  >
                    {DETAIL_PRESETS.map((preset) => (
                      <button
                        key={preset.key}
                        type="button"
                        onClick={() => applyDetailPreset(preset.key)}
                        aria-pressed={selectedDetail === preset.key}
                        data-testid={`settings-detail-${preset.key}`}
                        className={cn(
                          'rounded-md px-2 py-1.5 text-xs font-medium transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-accent-purple/60',
                          selectedDetail === preset.key
                            ? 'bg-accent-purple/20 text-white ring-1 ring-accent-purple/40'
                            : 'text-gray-400 hover:bg-white/5 hover:text-white',
                        )}
                      >
                        {preset.label}
                      </button>
                    ))}
                  </div>
                  <p className="text-xs text-gray-500">
                    How many screen moments are read per hour of meeting. More detail is slower.
                  </p>
                </div>

                <label className="block space-y-1.5">
                  <span className="text-xs text-gray-400">
                    Delete raw audio and screenshots after
                  </span>
                  <select
                    value={retentionDays}
                    onChange={(event) => update('retention_days', Number(event.target.value))}
                    data-testid="settings-retention"
                    className="w-full rounded-lg border border-white/10 bg-black/40 px-3 py-2 text-sm text-white focus:border-accent-purple/50 focus:outline-none focus-visible:ring-1 focus-visible:ring-accent-purple/50"
                  >
                    {!retentionKnown && (
                      <option value={retentionDays}>{retentionDays} days</option>
                    )}
                    {RETENTION_OPTIONS.map((option) => (
                      <option key={option.value} value={option.value}>
                        {option.label}
                      </option>
                    ))}
                  </select>
                </label>
                <p className="text-xs text-gray-500">
                  Notes, transcripts and the selected screenshots are kept.
                </p>
              </div>
            </div>

            {saveError && (
              <p className="mt-4 text-right text-xs text-red-400" data-testid="settings-error">
                {saveError}
              </p>
            )}

            <div className="mt-6 space-y-3 border-t border-white/5 pt-4">
              <div
                className="flex items-center gap-2 text-xs"
                data-testid="settings-health"
              >
                {health === 'active' ? (
                  <>
                    <span className="h-2 w-2 shrink-0 rounded-full bg-green-400" aria-hidden="true" />
                    <span className="text-gray-400">
                      Running{shortVersion(pipelineVersion)
                        ? ` · v${shortVersion(pipelineVersion)}`
                        : ''}
                    </span>
                  </>
                ) : health === 'error' ? (
                  <>
                    <span className="h-2 w-2 shrink-0 rounded-full bg-red-400" aria-hidden="true" />
                    <span className="text-red-300">
                      Can't reach the app. Is ./run.sh running?
                    </span>
                  </>
                ) : (
                  <>
                    <span
                      className="h-2 w-2 shrink-0 animate-pulse rounded-full bg-gray-400"
                      aria-hidden="true"
                    />
                    <span className="text-gray-500">Checking</span>
                  </>
                )}
              </div>
              <div className="flex flex-wrap items-center justify-end gap-2">
                {onRunSetup && (
                  <button
                    type="button"
                    onClick={onRunSetup}
                    data-testid="settings-run-setup"
                    className="mr-auto rounded-lg border border-white/10 bg-white/5 px-3 py-2 text-xs font-medium text-gray-300 transition-colors hover:bg-white/10 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-accent-cyan/60"
                  >
                    Run setup again
                  </button>
                )}
                <button
                  onClick={onClose}
                  className="rounded-lg px-4 py-2 text-sm font-medium text-gray-400 transition-colors hover:text-white focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-accent-cyan/60"
                >
                  Cancel
                </button>
                <button
                  onClick={save}
                  disabled={saving}
                  data-testid="settings-save"
                  className="flex items-center gap-2 rounded-lg bg-accent-purple px-4 py-2 text-sm font-medium text-white transition-colors hover:bg-accent-purple/80 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent-purple/60 disabled:opacity-50"
                >
                  {saved ? <CheckCircle2 className="h-4 w-4" /> : <Save className="h-4 w-4" />}
                  {saving ? 'Saving' : saved ? 'Saved' : 'Save changes'}
                </button>
              </div>
            </div>
          </motion.div>
        </>
      )}
    </AnimatePresence>
  );
}
