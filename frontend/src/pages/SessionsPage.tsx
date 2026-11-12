import { useEffect, useState } from 'react';
import {
  Activity,
  AlertCircle,
  AlertTriangle,
  Bot,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Clock,
  Loader2,
  RefreshCw,
  Target,
  Trash2,
  Zap,
} from 'lucide-react';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Card, CardContent } from '@/components/ui/card';
import { cn, httpUrl } from '@/lib/utils';
import { apiFetch } from '@/lib/api';

interface Session {
  id: string;
  target_id: string;
  target_name: string;
  target_url: string;
  started_at: string;
  completed_at: string | null;
  status: 'running' | 'completed' | 'partial' | 'error';
  prompt_used: string;
  domain_focus: string[];
  target_goal: string;
  jobs_found: number;
  new_jobs: number;
  error: string | null;
  triggered_by: 'manual' | 'cron';
  // Present on runs recorded by the Apify pipeline.
  apify_run_url?: string | null;
  apify_run_status?: string | null;
  pages_loaded?: number;
  pages_failed?: number;
  jobs_rejected?: number;
  rejections?: { reason: string; record: string }[];
  // Why a partial run is not the whole board, and things worth knowing.
  partial_reasons?: { code: string; message: string }[];
  notices?: string[];
  pages?: { url: string; kind: 'listing' | 'detail'; chars: number }[];
  extraction_chunks?: number;
  extraction_chunks_read?: number;
  extraction_calls?: number;
  input_tokens?: number;
  output_tokens?: number;
  links_unresolved?: number;
  // What the run meant for the stored records.
  jobs_updated?: number;
  jobs_reactivated?: number;
  jobs_missed?: number;
  jobs_deactivated?: number;
  inactive_check?: 'done' | 'skipped_partial' | 'skipped_board_continues';
  job_changes?: { title: string; field: string; old: string; new: string }[];
}

const INACTIVE_CHECK_NOTE: Record<string, string> = {
  skipped_partial:
    'This run was partial, so postings it did not see were not counted as missing.',
  skipped_board_continues:
    'The board continues beyond this page, so postings this run did not see were not counted as missing.',
};

interface Stats {
  total: number;
  completed: number;
  partial: number;
  errors: number;
  cron_runs: number;
  manual_runs: number;
  total_new_jobs: number;
  success_rate: number;
}

function StatusChip({ status }: { status: Session['status'] }) {
  const map = {
    running: { label: 'Running', icon: Loader2, cls: 'bg-blue-100 text-blue-700 dark:bg-blue-900/30 dark:text-blue-400' },
    completed: { label: 'Completed', icon: CheckCircle2, cls: 'bg-green-100 text-green-700 dark:bg-green-900/30 dark:text-green-400' },
    partial: { label: 'Partial', icon: AlertTriangle, cls: 'bg-amber-100 text-amber-800 dark:bg-amber-900/30 dark:text-amber-400' },
    error: { label: 'Error', icon: AlertCircle, cls: 'bg-destructive/10 text-destructive' },
  } as const;
  const { label, icon: Icon, cls } = map[status] ?? map.running;
  return (
    <span className={cn('inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-xs font-medium', cls)}>
      <Icon className={cn('h-3 w-3', status === 'running' && 'animate-spin')} />
      {label}
    </span>
  );
}

function TriggerChip({ by }: { by: string }) {
  return (
    <span className={cn(
      'inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-xs font-medium',
      by === 'cron'
        ? 'bg-purple-100 text-purple-700 dark:bg-purple-900/30 dark:text-purple-400'
        : 'bg-muted text-muted-foreground'
    )}>
      {by === 'cron' ? <Clock className="h-3 w-3" /> : <Zap className="h-3 w-3" />}
      {by === 'cron' ? 'Scheduled' : 'Manual'}
    </span>
  );
}

function duration(start: string, end: string | null): string {
  if (!end) return '…';
  const ms = new Date(end).getTime() - new Date(start).getTime();
  const s = Math.floor(ms / 1000);
  if (s < 60) return `${s}s`;
  return `${Math.floor(s / 60)}m ${s % 60}s`;
}

function timeAgo(iso: string): string {
  const diff = Date.now() - new Date(iso).getTime();
  const mins = Math.floor(diff / 60_000);
  if (mins < 1) return 'just now';
  if (mins < 60) return `${mins}m ago`;
  const hrs = Math.floor(mins / 60);
  if (hrs < 24) return `${hrs}h ago`;
  return `${Math.floor(hrs / 24)}d ago`;
}

function SessionRow({ session, onDelete }: { session: Session; onDelete: (id: string) => void }) {
  const [expanded, setExpanded] = useState(false);

  return (
    <Card className={cn(
      'transition-shadow',
      session.status === 'error' && 'border-destructive/30',
      session.status === 'partial' && 'border-amber-400/50',
    )}>
      <CardContent className="p-0">
        {/* Summary row */}
        <button
          className="w-full text-left p-4 flex items-start gap-3 hover:bg-muted/40 transition-colors rounded-xl"
          onClick={() => setExpanded((v) => !v)}
        >
          <div className={cn(
            'mt-0.5 flex h-8 w-8 shrink-0 items-center justify-center rounded-lg',
            session.status === 'error' ? 'bg-destructive/10' : 'bg-primary/10'
          )}>
            <Bot className={cn('h-4 w-4', session.status === 'error' ? 'text-destructive' : 'text-primary')} />
          </div>

          <div className="flex-1 min-w-0">
            <div className="flex items-center gap-2 flex-wrap">
              <span className="font-medium text-sm">{session.target_name || 'Unknown target'}</span>
              <StatusChip status={session.status} />
              <TriggerChip by={session.triggered_by} />
            </div>
            <div className="flex flex-wrap items-center gap-x-4 gap-y-1 mt-1.5">
              <span className="text-xs text-muted-foreground">{timeAgo(session.started_at)}</span>
              <span className="text-xs text-muted-foreground">
                Duration: {duration(session.started_at, session.completed_at)}
              </span>
              {(session.status === 'completed' || session.status === 'partial') && (
                <>
                  <span className="text-xs text-muted-foreground">
                    <span className="font-medium text-foreground">{session.jobs_found}</span> jobs found
                  </span>
                  <span className="text-xs text-green-600 dark:text-green-400 font-medium">
                    +{session.new_jobs} new
                  </span>
                  {!!session.jobs_updated && (
                    <span className="text-xs text-muted-foreground">{session.jobs_updated} updated</span>
                  )}
                  {!!session.jobs_deactivated && (
                    <span className="text-xs text-muted-foreground">
                      {session.jobs_deactivated} no longer listed
                    </span>
                  )}
                </>
              )}
              {session.status === 'partial' && session.partial_reasons?.[0] && (
                <span className="text-xs text-amber-700 dark:text-amber-400 truncate max-w-md">
                  {session.partial_reasons[0].message.split('\n')[0]}
                  {session.partial_reasons.length > 1 ? ` (+${session.partial_reasons.length - 1} more)` : ''}
                </span>
              )}
              {session.status === 'error' && session.error && (
                <span className="text-xs text-destructive truncate max-w-xs">
                  {session.error.split('\n')[0]}
                </span>
              )}
            </div>
          </div>

          <div className="flex items-center gap-2 shrink-0 ml-2">
            <button
              onClick={(e) => { e.stopPropagation(); onDelete(session.id); }}
              className="text-muted-foreground hover:text-destructive transition-colors p-1 rounded"
              title="Delete session"
            >
              <Trash2 className="h-3.5 w-3.5" />
            </button>
            {expanded
              ? <ChevronDown className="h-4 w-4 text-muted-foreground" />
              : <ChevronRight className="h-4 w-4 text-muted-foreground" />
            }
          </div>
        </button>

        {/* Expanded detail — prompt used */}
        {expanded && (
          <div className="border-t border-border/60 px-4 pb-4 pt-3 space-y-3 animate-fade-in">
            {!!session.partial_reasons?.length && (
              <div>
                <p className="text-xs font-medium text-amber-700 dark:text-amber-400 mb-1">
                  Incomplete — what was left out
                </p>
                <ul className="text-xs bg-amber-50 dark:bg-amber-900/20 text-amber-900 dark:text-amber-200 rounded-md px-3 py-2 space-y-1 list-disc list-inside">
                  {session.partial_reasons.map((r, i) => (
                    <li key={i} className="whitespace-pre-wrap break-words">{r.message}</li>
                  ))}
                </ul>
              </div>
            )}
            {!!session.notices?.length && (
              <ul className="text-xs text-muted-foreground list-disc list-inside">
                {session.notices.map((n, i) => <li key={i}>{n}</li>)}
              </ul>
            )}
            {session.domain_focus?.length > 0 && (
              <div>
                <p className="text-xs font-medium text-muted-foreground mb-1.5">Domain focus</p>
                <div className="flex flex-wrap gap-1.5">
                  {session.domain_focus.map((d) => (
                    <Badge key={d} variant="secondary" className="text-xs">{d}</Badge>
                  ))}
                </div>
              </div>
            )}
            {session.target_goal && (
              <div>
                <p className="text-xs font-medium text-muted-foreground mb-1">Target goal</p>
                <p className="text-xs text-foreground bg-muted rounded-md px-3 py-2">{session.target_goal}</p>
              </div>
            )}
            <div>
              <p className="text-xs font-medium text-muted-foreground mb-1.5">System prompt used</p>
              <pre className="text-xs bg-muted text-muted-foreground rounded-md p-3 whitespace-pre-wrap font-mono leading-relaxed max-h-48 overflow-y-auto">
                {session.prompt_used}
              </pre>
            </div>
            {(session.apify_run_url || session.pages_loaded !== undefined) && (
              <div>
                <p className="text-xs font-medium text-muted-foreground mb-1">Apify run</p>
                <p className="text-xs text-foreground flex flex-wrap items-center gap-x-3 gap-y-1">
                  {session.apify_run_status && <span>{session.apify_run_status}</span>}
                  {session.pages_loaded !== undefined && (
                    <span>
                      {session.pages_loaded} page{session.pages_loaded !== 1 ? 's' : ''} loaded
                      {session.pages_failed ? `, ${session.pages_failed} failed` : ''}
                    </span>
                  )}
                  {httpUrl(session.apify_run_url) && (
                    <a
                      href={httpUrl(session.apify_run_url)}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="text-primary hover:underline"
                    >
                      Open in Apify console
                    </a>
                  )}
                </p>
              </div>
            )}
            {session.inactive_check !== undefined && (
              <div>
                <p className="text-xs font-medium text-muted-foreground mb-1">Records</p>
                <p className="text-xs text-foreground flex flex-wrap items-center gap-x-3 gap-y-1">
                  <span>{session.new_jobs} new</span>
                  <span>{session.jobs_updated ?? 0} updated</span>
                  {!!session.jobs_reactivated && <span>{session.jobs_reactivated} listed again</span>}
                  {session.inactive_check === 'done' && (
                    <span>
                      {session.jobs_missed ?? 0} not on the board this time
                      {session.jobs_deactivated ? `, ${session.jobs_deactivated} now marked inactive` : ''}
                    </span>
                  )}
                </p>
                {session.inactive_check !== 'done' && (
                  <p className="text-xs text-muted-foreground mt-1">
                    {INACTIVE_CHECK_NOTE[session.inactive_check]}
                  </p>
                )}
                {!!session.job_changes?.length && (
                  <ul className="mt-1 text-xs text-muted-foreground list-disc list-inside">
                    {session.job_changes.map((change, i) => (
                      <li key={i} className="break-words">
                        <span className="text-foreground">{change.title}</span> — {change.field.replace('_', ' ')}:{' '}
                        {change.old} → {change.new}
                      </li>
                    ))}
                  </ul>
                )}
              </div>
            )}
            {session.extraction_calls !== undefined && (
              <div>
                <p className="text-xs font-medium text-muted-foreground mb-1">Reading</p>
                <p className="text-xs text-foreground flex flex-wrap items-center gap-x-3 gap-y-1">
                  <span>
                    {session.extraction_calls} Claude request{session.extraction_calls !== 1 ? 's' : ''}
                  </span>
                  {session.extraction_chunks !== undefined && (
                    <span>
                      {session.extraction_chunks_read ?? 0} of {session.extraction_chunks} text part
                      {session.extraction_chunks !== 1 ? 's' : ''} read
                    </span>
                  )}
                  {session.input_tokens !== undefined && (
                    <span>
                      {(session.input_tokens + (session.output_tokens ?? 0)).toLocaleString()} tokens
                    </span>
                  )}
                  {!!session.links_unresolved && (
                    <span>{session.links_unresolved} posting(s) without a link of their own</span>
                  )}
                </p>
              </div>
            )}
            {!!session.pages?.length && (
              <details>
                <summary className="text-xs font-medium text-muted-foreground cursor-pointer">
                  Pages read ({session.pages.length})
                </summary>
                <ul className="mt-1 text-xs text-muted-foreground space-y-0.5">
                  {session.pages.map((page) => (
                    <li key={page.url} className="truncate">
                      <span className="text-foreground">{page.kind === 'detail' ? 'posting' : 'listing'}</span>{' '}
                      <a href={httpUrl(page.url)} target="_blank" rel="noopener noreferrer" className="hover:text-primary">
                        {page.url}
                      </a>{' '}
                      ({page.chars.toLocaleString()} characters)
                    </li>
                  ))}
                </ul>
              </details>
            )}
            {!!session.jobs_rejected && (
              <div>
                <p className="text-xs font-medium text-muted-foreground mb-1">
                  {session.jobs_rejected} extracted record{session.jobs_rejected !== 1 ? 's' : ''} rejected
                  by validation (not stored)
                </p>
                <ul className="text-xs text-muted-foreground list-disc list-inside">
                  {(session.rejections ?? []).map((r, i) => (
                    <li key={i}>{r.reason}</li>
                  ))}
                </ul>
              </div>
            )}
            {session.error && (
              <div>
                <p className="text-xs font-medium text-destructive mb-1">Error</p>
                <p className="text-xs bg-destructive/10 text-destructive rounded-md px-3 py-2 font-mono whitespace-pre-wrap break-words">
                  {session.error}
                </p>
              </div>
            )}
          </div>
        )}
      </CardContent>
    </Card>
  );
}

export default function SessionsPage() {
  const [sessions, setSessions] = useState<Session[]>([]);
  const [stats, setStats] = useState<Stats | null>(null);
  const [loading, setLoading] = useState(true);
  const [total, setTotal] = useState(0);
  const [refreshing, setRefreshing] = useState(false);

  const fetchAll = async (showLoader = false) => {
    if (showLoader) setLoading(true);
    try {
      const [sessRes, statsRes] = await Promise.all([
        apiFetch('/api/sessions?limit=50'),
        apiFetch('/api/sessions/stats'),
      ]);
      if (sessRes.ok) {
        const d = await sessRes.json();
        setSessions(d.sessions);
        setTotal(d.total);
      }
      if (statsRes.ok) setStats(await statsRes.json());
    } finally {
      setLoading(false);
      setRefreshing(false);
    }
  };

  useEffect(() => {
    fetchAll(true);
    // Auto-refresh while any session is running
    const id = setInterval(() => fetchAll(), 4000);
    return () => clearInterval(id);
  }, []);

  const handleDelete = async (id: string) => {
    await apiFetch(`/api/sessions/${id}`, { method: 'DELETE' });
    setSessions((prev) => prev.filter((s) => s.id !== id));
    setTotal((t) => t - 1);
  };

  const handleClearAll = async () => {
    if (!confirm('Delete all session logs? This cannot be undone.')) return;
    await apiFetch('/api/sessions', { method: 'DELETE' });
    setSessions([]);
    setTotal(0);
    fetchAll();
  };

  const handleRefresh = () => { setRefreshing(true); fetchAll(); };

  const statCards = stats
    ? [
        { label: 'Total runs', value: stats.total, icon: Activity },
        {
          label: stats.partial > 0 ? `Complete runs (${stats.partial} partial)` : 'Complete runs',
          value: `${stats.success_rate}%`,
          icon: CheckCircle2,
        },
        { label: 'New jobs found', value: stats.total_new_jobs, icon: Target },
        { label: 'Scheduled runs', value: stats.cron_runs, icon: Clock },
      ]
    : [];

  return (
    <div className="space-y-6 animate-fade-in">
      {/* Header */}
      <div className="flex items-center justify-between">
        <div>
          <h2 className="text-2xl font-semibold tracking-tight">Session Monitor</h2>
          <p className="text-sm text-muted-foreground mt-0.5">
            Live log of every agent scrape run — prompts used, results, and errors.
          </p>
        </div>
        <div className="flex gap-2">
          {sessions.length > 0 && (
            <Button variant="outline" size="sm" onClick={handleClearAll} className="text-destructive hover:bg-destructive/10">
              <Trash2 className="h-3.5 w-3.5 mr-1.5" />
              Clear all
            </Button>
          )}
          <Button variant="outline" size="sm" onClick={handleRefresh} disabled={refreshing}>
            <RefreshCw className={cn('h-3.5 w-3.5 mr-1.5', refreshing && 'animate-spin')} />
            Refresh
          </Button>
        </div>
      </div>

      {/* Stats strip */}
      {stats && stats.total > 0 && (
        <div className="grid grid-cols-2 sm:grid-cols-4 gap-3">
          {statCards.map(({ label, value, icon: Icon }) => (
            <Card key={label}>
              <CardContent className="p-3 flex items-center gap-2.5">
                <div className="flex h-8 w-8 items-center justify-center rounded-lg bg-primary/10 shrink-0">
                  <Icon className="h-3.5 w-3.5 text-primary" />
                </div>
                <div>
                  <p className="text-lg font-semibold leading-none">{value}</p>
                  <p className="text-xs text-muted-foreground mt-0.5">{label}</p>
                </div>
              </CardContent>
            </Card>
          ))}
        </div>
      )}

      {/* Session list */}
      {loading ? (
        <div className="flex items-center justify-center py-16">
          <Loader2 className="h-6 w-6 animate-spin text-muted-foreground" />
        </div>
      ) : sessions.length === 0 ? (
        <Card className="border-dashed">
          <CardContent className="flex flex-col items-center justify-center py-16 gap-3">
            <Bot className="h-10 w-10 text-muted-foreground/40" />
            <p className="font-medium text-sm">No sessions yet</p>
            <p className="text-xs text-muted-foreground text-center max-w-xs">
              Trigger a scan from the URL Manager or enable a cron schedule. Each run will appear here.
            </p>
          </CardContent>
        </Card>
      ) : (
        <>
          <p className="text-xs text-muted-foreground">
            Showing {sessions.length} of {total} session{total !== 1 ? 's' : ''} — click a row to see the prompt used
          </p>
          <div className="space-y-2">
            {sessions.map((s) => (
              <SessionRow key={s.id} session={s} onDelete={handleDelete} />
            ))}
          </div>
        </>
      )}
    </div>
  );
}
