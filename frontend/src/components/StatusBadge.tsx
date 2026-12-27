import { cn } from '../lib/utils';
import type { Tone } from '../lib/status';

const TONE_CLASSES: Record<Tone, string> = {
  green: 'bg-green-500/10 text-green-400 border-green-500/20',
  cyan: 'bg-accent-cyan/10 text-accent-cyan border-accent-cyan/20',
  purple: 'bg-accent-purple/10 text-accent-purple border-accent-purple/20',
  amber: 'bg-amber-500/10 text-amber-400 border-amber-500/20',
  red: 'bg-red-500/10 text-red-400 border-red-500/20',
  gray: 'bg-white/5 text-gray-400 border-white/10',
};

const DOT_CLASSES: Record<Tone, string> = {
  green: 'bg-green-400',
  cyan: 'bg-accent-cyan',
  purple: 'bg-accent-purple',
  amber: 'bg-amber-400',
  red: 'bg-red-400',
  gray: 'bg-gray-500',
};

interface StatusBadgeProps {
  label: string;
  tone: Tone;
  pulse?: boolean;
  className?: string;
  testId?: string;
}

export function StatusBadge({ label, tone, pulse, className, testId }: StatusBadgeProps) {
  return (
    <span
      data-testid={testId}
      className={cn(
        'inline-flex items-center gap-1.5 rounded-full border px-2.5 py-1 text-[10px] font-semibold uppercase tracking-wider',
        TONE_CLASSES[tone],
        className,
      )}
    >
      <span className={cn('h-1.5 w-1.5 rounded-full', DOT_CLASSES[tone], pulse && 'animate-pulse')} />
      {label}
    </span>
  );
}
