import { useState } from 'react';
import { AlertCircle, KeyRound, Loader2, Radar } from 'lucide-react';

import { Button } from '@/components/ui/button';
import { Card, CardContent } from '@/components/ui/card';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { checkToken, setToken } from '@/lib/api';

interface Props {
  /** Shown when a previously stored token stopped working. */
  notice?: string | null;
  onUnlocked: () => void;
}

export default function TokenGate({ notice, onUnlocked }: Props) {
  const [value, setValue] = useState('');
  const [remember, setRemember] = useState(false);
  const [checking, setChecking] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    const token = value.trim();
    if (!token) {
      setError('Enter the API token.');
      return;
    }
    setChecking(true);
    setError(null);
    const result = await checkToken(token);
    setChecking(false);
    if (result.ok) {
      setToken(token, remember);
      onUnlocked();
    } else {
      setError(result.detail);
    }
  };

  return (
    <div className="flex min-h-screen items-center justify-center bg-background px-6">
      <Card className="w-full max-w-md">
        <CardContent className="space-y-5 pt-6 pb-6">
          <div className="flex items-center gap-2.5">
            <div className="flex h-8 w-8 items-center justify-center rounded-lg bg-primary">
              <Radar className="h-4 w-4 text-primary-foreground" />
            </div>
            <div>
              <div className="text-sm font-semibold tracking-tight">HR Scout</div>
              <div className="text-xs text-muted-foreground">API token required</div>
            </div>
          </div>

          <p className="text-sm text-muted-foreground">
            Enter the <code className="font-mono">API_TOKEN</code> configured in the
            backend&apos;s <code className="font-mono">.env</code> file. It is sent only to
            this app&apos;s own API.
          </p>

          {notice && !error && (
            <p className="flex items-center gap-1.5 text-sm text-muted-foreground">
              <AlertCircle className="h-3.5 w-3.5 shrink-0" />
              {notice}
            </p>
          )}

          <form onSubmit={handleSubmit} className="space-y-4">
            <div className="space-y-1.5">
              <Label htmlFor="api-token" className="flex items-center gap-1.5">
                <KeyRound className="h-3.5 w-3.5 text-muted-foreground" />
                API token
              </Label>
              <Input
                id="api-token"
                type="password"
                autoComplete="off"
                autoFocus
                value={value}
                onChange={(e) => setValue(e.target.value)}
              />
            </div>

            <label className="flex items-center gap-2 text-sm text-muted-foreground">
              <input
                type="checkbox"
                checked={remember}
                onChange={(e) => setRemember(e.target.checked)}
              />
              Remember on this device
            </label>

            {error && (
              <p className="flex items-start gap-1.5 text-sm text-destructive">
                <AlertCircle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                <span>{error}</span>
              </p>
            )}

            <Button type="submit" size="sm" className="w-full" disabled={checking}>
              {checking && <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" />}
              Unlock
            </Button>
          </form>
        </CardContent>
      </Card>
    </div>
  );
}
