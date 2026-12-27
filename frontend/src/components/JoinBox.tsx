import { useState } from 'react';
import { FolderInput, Loader2, LogOut, Video } from 'lucide-react';
import { cn } from '../lib/utils';
import { describeStatus } from '../lib/status';
import { StatusBadge } from './StatusBadge';
import type { Meeting } from '../types';

const MEET_URL = /^https:\/\/meet\.google\.com\/[a-z]{3}-[a-z]{4}-[a-z]{3}(?:[/?#].*)?$/i;

interface JoinBoxProps {
  activeMeeting: Meeting | null;
  agentName: string;
  joining: boolean;
  joinError: string | null;
  onJoin: (url: string) => Promise<void> | void;
  leaving: boolean;
  onLeave: () => Promise<void> | void;
  importing: boolean;
  importError: string | null;
  importNotice: string | null;
  onImport: (path: string) => Promise<void> | void;
  onImportMtg: (file: File, password: string, replace: boolean) => Promise<void> | void;
}

export function JoinBox({
  activeMeeting,
  agentName,
  joining,
  joinError,
  onJoin,
  leaving,
  onLeave,
  importing,
  importError,
  importNotice,
  onImport,
  onImportMtg,
}: JoinBoxProps) {
  const [url, setUrl] = useState('');
  const [importOpen, setImportOpen] = useState(false);
  const [importPath, setImportPath] = useState('');
  const [mtgFile, setMtgFile] = useState<File | null>(null);
  const [mtgPassword, setMtgPassword] = useState('');
  const [mtgReplace, setMtgReplace] = useState(false);
  const [touched, setTouched] = useState(false);

  const valid = MEET_URL.test(url.trim());
  const showUrlError = touched && url.trim().length > 0 && !valid;
  const status = activeMeeting ? describeStatus(activeMeeting) : null;
  const isRecording = activeMeeting?.status === 'recording';

  async function submit(event: React.FormEvent) {
    event.preventDefault();
    setTouched(true);
    if (!valid || joining) return;
    await onJoin(url.trim());
  }

  async function submitImport(event: React.FormEvent) {
    event.preventDefault();
    if (!importPath.trim() || importing) return;
    await onImport(importPath.trim());
  }

  async function submitMtg(event: React.FormEvent) {
    event.preventDefault();
    if (!mtgFile || !mtgPassword || importing) return;
    await onImportMtg(mtgFile, mtgPassword, mtgReplace);
  }

  return (
    <div className="mb-2.5" data-testid="joinbar">
      <form
        onSubmit={submit}
        className="flex flex-wrap items-center gap-2 rounded-[10px] border border-white/[0.08] bg-white/[0.024] px-2.5 py-1.5"
      >
        <div className="flex h-7 w-7 shrink-0 items-center justify-center rounded-[7px] bg-gradient-to-br from-accent-purple to-accent-cyan shadow-[0_0_12px_rgba(176,97,255,0.3)]">
          <Video className="h-4 w-4 text-white" aria-hidden="true" />
        </div>
        <span className="whitespace-nowrap text-[12px] font-medium text-gray-200">
          Ask {agentName} to join
        </span>

        <input
          value={url}
          onChange={(event) => setUrl(event.target.value)}
          onBlur={() => setTouched(true)}
          placeholder="https://meet.google.com/abc-defg-hij"
          data-testid="join-input"
          aria-label="Google Meet link"
          className={cn(
            'h-8 min-w-[200px] flex-1 rounded-lg border bg-black/35 px-2.5 text-xs text-white placeholder-gray-500 transition-colors focus:outline-none focus-visible:ring-2',
            showUrlError
              ? 'border-red-500/40 focus:border-red-500/60 focus-visible:ring-red-500/40'
              : 'border-white/10 focus:border-accent-purple/50 focus-visible:ring-accent-purple/40',
          )}
          disabled={joining}
        />

        <button
          type="submit"
          disabled={joining || !valid}
          data-testid="join-button"
          className="flex h-8 items-center justify-center gap-1.5 rounded-full bg-gradient-to-r from-accent-purple to-accent-cyan px-3.5 text-[11px] font-semibold text-white shadow-[0_4px_16px_rgba(176,97,255,0.22)] transition-shadow hover:shadow-[0_5px_22px_rgba(176,97,255,0.4)] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent-cyan/60 disabled:opacity-40 disabled:hover:shadow-[0_4px_16px_rgba(176,97,255,0.22)]"
        >
          {joining && <Loader2 className="h-3.5 w-3.5 animate-spin" />}
          Join
        </button>

        <button
          type="button"
          onClick={() => setImportOpen((open) => !open)}
          data-testid="import-toggle"
          aria-expanded={importOpen}
          className="flex h-8 items-center gap-1.5 rounded-md border border-white/10 bg-white/[0.04] px-2.5 text-[11px] text-gray-300 transition-colors hover:bg-white/[0.085] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent-cyan/50"
        >
          <FolderInput className="h-3.5 w-3.5" aria-hidden="true" />
          Import
        </button>

        {activeMeeting && status && (
          <div className="ml-auto flex items-center gap-2">
            <StatusBadge label={status.label} tone={status.tone} pulse={status.pulse} testId="bot-status" />
            {isRecording && (
              <button
                type="button"
                onClick={onLeave}
                disabled={leaving}
                data-testid="leave-button"
                className="flex h-8 items-center gap-1.5 rounded-md border border-red-500/20 bg-red-500/10 px-2.5 text-[11px] font-medium text-red-400 transition-colors hover:bg-red-500/20 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-red-400/60 disabled:opacity-50"
              >
                {leaving ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <LogOut className="h-3.5 w-3.5" />}
                Leave
              </button>
            )}
          </div>
        )}
      </form>

      {showUrlError && (
        <p className="mt-1 px-1 text-[11px] text-red-400" data-testid="join-error">
          Use a meet.google.com link like https://meet.google.com/abc-defg-hij
        </p>
      )}
      {joinError && <p className="mt-1 px-1 text-[11px] text-red-400" data-testid="join-error">{joinError}</p>}

      {importOpen && (
        <div className="mt-1.5 space-y-1.5" data-testid="import-form">
          <form
            onSubmit={submitMtg}
            className="flex flex-col gap-2 rounded-[10px] border border-accent-cyan/20 bg-accent-cyan/[0.025] p-2 sm:flex-row sm:items-center"
            data-testid="mtg-import-form"
          >
            <input
              type="file"
              accept=".mtg,application/vnd.meeting-intelligence.mtg"
              onChange={(event) => setMtgFile(event.target.files?.[0] || null)}
              data-testid="mtg-file-input"
              aria-label="Shared .mtg file"
              className="min-w-0 flex-1 text-[10px] text-gray-400 file:mr-2 file:rounded-md file:border-0 file:bg-white/10 file:px-2 file:py-1.5 file:text-[10px] file:font-medium file:text-white hover:file:bg-white/15"
              disabled={importing}
            />
            <input
              type="password"
              value={mtgPassword}
              onChange={(event) => setMtgPassword(event.target.value)}
              placeholder="File password"
              data-testid="mtg-password"
              aria-label="Password for the .mtg file"
              autoComplete="off"
              className="h-8 rounded-lg border border-white/10 bg-black/35 px-2.5 text-xs text-white placeholder-gray-600 focus:border-accent-cyan/50 focus:outline-none focus-visible:ring-2 focus-visible:ring-accent-cyan/40 sm:w-[150px]"
              disabled={importing}
            />
            <label className="flex items-center gap-1.5 text-[10px] text-gray-400">
              <input
                type="checkbox"
                checked={mtgReplace}
                onChange={(event) => setMtgReplace(event.target.checked)}
                data-testid="mtg-replace"
                className="h-3 w-3 accent-cyan-400"
              />
              Replace
            </label>
            <button
              type="submit"
              disabled={importing || !mtgFile || !mtgPassword}
              data-testid="mtg-import-button"
              className="flex h-8 items-center justify-center gap-1.5 rounded-md border border-accent-cyan/30 bg-accent-cyan/10 px-3 text-[11px] font-medium text-accent-cyan transition-colors hover:bg-accent-cyan/20 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent-cyan/50 disabled:opacity-40"
            >
              {importing ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <FolderInput className="h-3.5 w-3.5" />}
              Import .mtg
            </button>
          </form>

          <form
            onSubmit={submitImport}
            className="flex flex-col gap-2 rounded-[10px] border border-white/[0.08] bg-white/[0.015] p-2 sm:flex-row"
          >
            <input
              value={importPath}
              onChange={(event) => setImportPath(event.target.value)}
              placeholder="/Volumes/Data/meetings/abc-defg-hij_20261030T082129Z"
              data-testid="import-input"
              aria-label="Recording folder path"
              className="h-8 flex-1 rounded-lg border border-white/10 bg-black/35 px-2.5 text-xs text-white placeholder-gray-600 focus:border-accent-cyan/50 focus:outline-none focus-visible:ring-2 focus-visible:ring-accent-cyan/40"
              disabled={importing}
            />
            <button
              type="submit"
              disabled={importing || !importPath.trim()}
              data-testid="import-button"
              className="flex h-8 items-center justify-center gap-1.5 rounded-md border border-white/10 bg-white/5 px-3 text-[11px] font-medium text-white transition-colors hover:bg-white/10 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent-cyan/50 disabled:opacity-40"
            >
              {importing ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <FolderInput className="h-3.5 w-3.5" />}
              Import recording
            </button>
          </form>
        </div>
      )}
      {importError && <p className="mt-1 px-1 text-[11px] text-red-400" data-testid="import-error">{importError}</p>}
      {importNotice && <p className="mt-1 px-1 text-[11px] text-green-400">{importNotice}</p>}
    </div>
  );
}
