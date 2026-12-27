import { CheckCircle2, Circle, Loader2, XCircle } from 'lucide-react';
import { cn } from '../lib/utils';
import { stageLabel } from '../lib/status';
import type { Job } from '../types';

const STAGE_ORDER = ['p0', 'p1', 'p2', 'p3', 'p4', 'p5', 'p6', 'p7', 'p8', 'p9', 'publish'];

interface PipelineProgressProps {
  jobs: Job[];
  status: string;
  stage?: string | null;
  error?: string | null;
}

export function PipelineProgress({ jobs, status, stage, error }: PipelineProgressProps) {
  const byStage = new Map(jobs.map((job) => [job.stage, job]));
  const failedJob = jobs.find((job) => job.status === 'failed');
  return (
    <div className="glass-panel p-4" data-testid="pipeline-progress">
      <div className="flex items-center justify-between gap-3 mb-3">
        <h3 className="text-xs font-semibold text-gray-400 uppercase tracking-widest">
          Pipeline
        </h3>
        {status === 'queued' && (
          <span className="text-xs text-accent-purple">Waiting for the active run</span>
        )}
      </div>
      <div className="flex flex-wrap gap-2">
        {STAGE_ORDER.map((name) => {
          const job = byStage.get(name);
          const jobStatus = job?.status
            || (status === 'ready' && name === 'publish' ? 'done' : 'pending');
          const isCurrent = stage === name && (status === 'processing' || status === 'queued');
          const running = jobStatus === 'running' || isCurrent;
          return (
            <div
              key={name}
              data-testid={`pipeline-stage-${name}`}
              data-stage-status={running ? 'running' : jobStatus}
              className={cn(
                'flex items-center gap-1.5 rounded-lg border px-2.5 py-1.5 text-[11px]',
                jobStatus === 'done' && 'border-green-500/20 bg-green-500/5 text-green-400',
                running && 'border-accent-purple/30 bg-accent-purple/10 text-accent-purple',
                jobStatus === 'failed' && 'border-red-500/30 bg-red-500/10 text-red-400',
                !running && jobStatus !== 'done' && jobStatus !== 'failed'
                  && 'border-white/10 bg-white/[0.02] text-gray-500',
              )}
            >
              {jobStatus === 'done' ? (
                <CheckCircle2 className="h-3.5 w-3.5" />
              ) : running ? (
                <Loader2 className="h-3.5 w-3.5 animate-spin" />
              ) : jobStatus === 'failed' ? (
                <XCircle className="h-3.5 w-3.5" />
              ) : (
                <Circle className="h-3.5 w-3.5 opacity-60" />
              )}
              {stageLabel(name)}
            </div>
          );
        })}
      </div>
      {(failedJob?.error || error) && (
        <div className="mt-3 rounded-lg border border-red-500/20 bg-red-500/5 px-3 py-2 text-xs text-red-400" data-testid="pipeline-error">
          {failedJob?.error || error}
        </div>
      )}
    </div>
  );
}
