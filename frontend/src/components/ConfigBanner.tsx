import { useEffect, useState } from 'react';
import { AlertCircle } from 'lucide-react';
import { Card, CardContent } from '@/components/ui/card';
import { apiFetch } from '@/lib/api';

export interface ConfigStatus {
  ready_to_scan: boolean;
  problems: string[];
  checks: {
    name: string;
    ok: boolean;
    needed_for: string;
    required: boolean;
    source: string | null;
    problem: string | null;
  }[];
  ai_model: string;
}

/** Fetches what is configured and what is missing, and keeps it fresh. */
export function useConfigStatus(pollMs = 15000): ConfigStatus | null {
  const [status, setStatus] = useState<ConfigStatus | null>(null);
  useEffect(() => {
    let cancelled = false;
    const load = async () => {
      try {
        const res = await apiFetch('/api/config/status');
        if (res.ok && !cancelled) setStatus(await res.json());
      } catch { /* the page still works; the banner just stays as it was */ }
    };
    load();
    const id = setInterval(load, pollMs);
    return () => { cancelled = true; clearInterval(id); };
  }, [pollMs]);
  return status;
}

/**
 * Shown on every page while something required is missing: what it is, what
 * does not work without it, and exactly what to do.
 */
export default function ConfigBanner() {
  const status = useConfigStatus();
  if (!status || status.ready_to_scan) return null;
  const missing = status.checks.filter((check) => check.required && !check.ok);
  return (
    <Card className="border-destructive/50 bg-destructive/5 mb-6" role="alert">
      <CardContent className="p-4 space-y-2">
        <div className="flex items-center gap-2 text-sm font-medium">
          <AlertCircle className="h-4 w-4 text-destructive shrink-0" />
          Setup is not finished — scans cannot run yet
        </div>
        <ul className="space-y-2">
          {missing.map((check) => (
            <li key={check.name} className="text-sm">
              <code className="font-mono font-medium">{check.name}</code>
              <span className="text-muted-foreground"> — needed for {check.needed_for}.</span>
              <p className="text-xs text-muted-foreground mt-0.5 break-words">{check.problem}</p>
            </li>
          ))}
        </ul>
      </CardContent>
    </Card>
  );
}
