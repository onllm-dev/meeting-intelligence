import { Loader2, Search } from 'lucide-react';
import { formatTime } from '../lib/api';
import { cn } from '../lib/utils';
import type { SearchResult } from '../types';

interface SearchPaneProps {
  query: string;
  onQuery: (value: string) => void;
  scope: 'meeting' | 'all';
  onScope: (scope: 'meeting' | 'all') => void;
  results: SearchResult[];
  loading: boolean;
  error: string | null;
  hasSearched: boolean;
  onSubmit: () => void;
  onOpen: (result: SearchResult) => void;
}

export function SearchPane({
  query, onQuery, scope, onScope, results, loading, error, hasSearched, onSubmit, onOpen,
}: SearchPaneProps) {
  return (
    <div className="space-y-4" data-testid="search-pane">
      <div className="glass-panel p-5">
        <h3 className="mb-3 flex items-center gap-2 text-sm font-semibold text-white">
          <Search className="h-4 w-4 text-accent-cyan" />
          Search
        </h3>
        <form
          onSubmit={(event) => {
            event.preventDefault();
            onSubmit();
          }}
          className="flex flex-col gap-2 sm:flex-row"
        >
          <input
            value={query}
            onChange={(event) => onQuery(event.target.value)}
            placeholder="Search Latin or Devanagari, for example manager or मैनेजर"
            data-testid="search-input"
            className="flex-1 rounded-xl border border-white/10 bg-black/40 px-4 py-2.5 text-sm text-white placeholder-gray-500 transition-colors focus:border-accent-cyan/50 focus:outline-none focus-visible:ring-1 focus-visible:ring-accent-cyan/50"
          />
          <div className="flex items-center gap-1 rounded-xl border border-white/5 bg-black/40 p-1">
            {(['meeting', 'all'] as const).map((value) => (
              <button
                key={value}
                type="button"
                onClick={() => onScope(value)}
                data-testid={`search-scope-${value}`}
                className={cn(
                  'rounded-lg px-3 py-1.5 text-xs font-medium transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-accent-cyan/60',
                  scope === value ? 'bg-accent-cyan/15 text-accent-cyan' : 'text-gray-400 hover:text-white',
                )}
              >
                {value === 'meeting' ? 'This meeting' : 'All meetings'}
              </button>
            ))}
          </div>
          <button
            type="submit"
            disabled={loading || !query.trim()}
            data-testid="search-submit"
            className="flex items-center justify-center gap-2 rounded-xl bg-white/5 px-5 py-2.5 text-sm font-medium text-white transition-colors hover:bg-white/10 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent-cyan/50 disabled:opacity-40"
          >
            {loading ? <Loader2 className="h-4 w-4 animate-spin" /> : <Search className="h-4 w-4" />}
            Search
          </button>
        </form>
        {error && <p className="mt-2 text-xs text-red-400">{error}</p>}
      </div>

      <div className="glass-panel p-5">
        {loading && <p className="text-sm text-gray-500">Searching...</p>}
        {!loading && error && <p className="text-sm text-red-400">{error}</p>}
        {!loading && !error && hasSearched && results.length === 0 && (
          <p className="text-sm text-gray-500" data-testid="search-empty">
            No matches. Try a word from the conversation in Latin or Devanagari.
          </p>
        )}
        {!loading && !error && !hasSearched && (
          <p className="text-sm text-gray-500">
            Search runs over every transcript line, including the romanized copy.
          </p>
        )}
        <div className="space-y-2">
          {results.map((result) => (
            <button
              key={`${result.meeting_id}-${result.segment_id}`}
              type="button"
              onClick={() => onOpen(result)}
              data-testid="search-result"
              data-segment-id={result.segment_id}
              className="w-full rounded-xl border border-white/5 bg-white/[0.02] p-3 text-left transition-colors hover:bg-white/[0.05] focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-accent-purple/60"
            >
              <div className="flex flex-wrap items-center gap-2 text-[10px] text-gray-500">
                <span className="font-semibold text-accent-cyan">{result.speaker_name || 'Unknown'}</span>
                <span>{formatTime(result.start_ms)}</span>
                {result.meeting_title && <span className="text-gray-400">{result.meeting_title}</span>}
                <span className="ml-auto uppercase tracking-wider">
                  {result.matched_in === 'text_roman' ? 'romanized' : 'original'}
                </span>
              </div>
              <p className="mt-1 text-sm leading-relaxed text-gray-200">{result.snippet}</p>
            </button>
          ))}
        </div>
      </div>
    </div>
  );
}
