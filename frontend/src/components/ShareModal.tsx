import { useEffect, useState } from 'react';
import { CheckCircle2, Loader2, Lock, Share2, X } from 'lucide-react';
import { api } from '../lib/api';
import { cn } from '../lib/utils';
import type { Meeting } from '../types';

interface ShareModalProps {
  isOpen: boolean;
  meeting: Meeting | null;
  defaultName: string;
  onClose: () => void;
  onShared: (name: string) => void;
}

function download(blob: Blob, filename: string) {
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement('a');
  anchor.href = url;
  anchor.download = filename;
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 1500);
}

export function ShareModal({ isOpen, meeting, defaultName, onClose, onShared }: ShareModalProps) {
  const [password, setPassword] = useState('');
  const [confirm, setConfirm] = useState('');
  const [name, setName] = useState(defaultName);
  const [busy, setBusy] = useState(false);
  const [done, setDone] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!isOpen) return;
    setName(defaultName);
    setPassword('');
    setConfirm('');
    setBusy(false);
    setDone(false);
    setError(null);
  }, [isOpen, defaultName, meeting?.id]);

  if (!isOpen || !meeting) return null;

  const trimmedName = name.trim();
  const canSubmit = Boolean(password && password === confirm && trimmedName && !busy);

  async function submit(event: React.FormEvent) {
    event.preventDefault();
    setError(null);
    if (!password) {
      setError('Enter a password.');
      return;
    }
    if (password !== confirm) {
      setError('The passwords do not match.');
      return;
    }
    if (!trimmedName) {
      setError('Enter your name so the recipient knows who shared the meeting.');
      return;
    }
    setBusy(true);
    try {
      if (trimmedName !== defaultName) {
        await api.updateSettings({ user_name: trimmedName });
        onShared(trimmedName);
      }
      const { blob, filename } = await api.exportMeeting(meeting!.id, password);
      download(blob, filename);
      setDone(true);
      window.setTimeout(() => onClose(), 900);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not build the shared file.');
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/55 px-4 backdrop-blur-sm">
      <div
        className="relative w-full max-w-md glass-panel p-5 shadow-2xl shadow-accent-purple/20"
        data-testid="share-modal"
      >
        <button
          type="button"
          onClick={onClose}
          aria-label="Close share dialog"
          className="absolute right-3 top-3 rounded-full bg-white/5 p-1.5 text-gray-400 transition-colors hover:bg-white/10 hover:text-white focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-accent-cyan/60"
        >
          <X className="h-4 w-4" />
        </button>

        <div className="mb-4 flex items-center gap-2.5">
          <span className="grid h-9 w-9 place-items-center rounded-[10px] bg-gradient-to-br from-accent-purple to-accent-cyan">
            <Share2 className="h-4 w-4 text-white" aria-hidden="true" />
          </span>
          <div>
            <h2 className="text-base font-semibold text-white">Share meeting</h2>
            <p className="text-[10px] text-gray-500">
              A single .mtg file with notes, transcript, frames and audio.
            </p>
          </div>
        </div>

        <form onSubmit={submit} className="space-y-3">
          <label className="block space-y-1">
            <span className="text-[11px] text-gray-400">Your name</span>
            <input
              value={name}
              onChange={(event) => setName(event.target.value)}
              maxLength={40}
              data-testid="share-user-name"
              placeholder="Who is sharing this meeting"
              className="h-9 w-full rounded-lg border border-white/10 bg-black/40 px-3 text-xs text-white placeholder-gray-600 focus:border-accent-purple/50 focus:outline-none focus-visible:ring-1 focus-visible:ring-accent-purple/50"
            />
          </label>

          <div className="grid gap-3 sm:grid-cols-2">
            <label className="block space-y-1">
              <span className="text-[11px] text-gray-400">Password</span>
              <input
                type="password"
                value={password}
                onChange={(event) => setPassword(event.target.value)}
                autoComplete="new-password"
                data-testid="share-password"
                className="h-9 w-full rounded-lg border border-white/10 bg-black/40 px-3 text-xs text-white focus:border-accent-purple/50 focus:outline-none focus-visible:ring-1 focus-visible:ring-accent-purple/50"
              />
            </label>
            <label className="block space-y-1">
              <span className="text-[11px] text-gray-400">Confirm password</span>
              <input
                type="password"
                value={confirm}
                onChange={(event) => setConfirm(event.target.value)}
                autoComplete="new-password"
                data-testid="share-confirm"
                className={cn(
                  'h-9 w-full rounded-lg border bg-black/40 px-3 text-xs text-white focus:outline-none focus-visible:ring-1',
                  confirm && confirm !== password
                    ? 'border-red-500/50 focus:border-red-500/60 focus-visible:ring-red-500/40'
                    : 'border-white/10 focus:border-accent-purple/50 focus-visible:ring-accent-purple/50',
                )}
              />
            </label>
          </div>

          <div className="flex items-start gap-2 rounded-md border border-accent-purple/20 bg-accent-purple/[0.06] px-3 py-2">
            <Lock className="mt-0.5 h-3.5 w-3.5 shrink-0 text-accent-purple" aria-hidden="true" />
            <p className="text-[10px] leading-relaxed text-gray-400">
              Send the password separately from the file, for example over a different channel.
              Anyone with both the file and the password can read this meeting.
            </p>
          </div>

          {error && (
            <p className="text-[11px] text-red-400" data-testid="share-error">{error}</p>
          )}

          <div className="flex items-center justify-end gap-2 pt-1">
            <button
              type="button"
              onClick={onClose}
              className="rounded-lg px-3 py-2 text-[11px] font-medium text-gray-400 transition-colors hover:text-white"
            >
              Cancel
            </button>
            <button
              type="submit"
              disabled={!canSubmit}
              data-testid="share-export"
              className="flex items-center gap-1.5 rounded-lg bg-accent-purple px-3.5 py-2 text-[11px] font-semibold text-white transition-colors hover:bg-accent-purple/80 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent-purple/60 disabled:opacity-40"
            >
              {busy && <Loader2 className="h-3.5 w-3.5 animate-spin" />}
              {done && <CheckCircle2 className="h-3.5 w-3.5" />}
              {busy ? 'Building file' : done ? 'Downloaded' : 'Create .mtg file'}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}
