import { useEffect, useState } from 'react';
import { AlertCircle, KeyRound, Loader2, Plus, Trash2 } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Card, CardContent } from '@/components/ui/card';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { apiFetch } from '@/lib/api';

interface SecretRow {
  variable_name: string;
  masked_value: string;
  created_at: string;
  updated_at: string;
  // False for a name saved by an older version that the app does not read.
  used: boolean;
}

interface UsableName {
  variable_name: string;
  purpose: string;
}

export default function SecretsPage() {
  const [secrets, setSecrets] = useState<SecretRow[]>([]);
  const [loading, setLoading] = useState(true);
  const [name, setName] = useState('APIFY_TOKEN');
  const [usable, setUsable] = useState<UsableName[]>([]);
  const [value, setValue] = useState('');
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const fetchSecrets = async () => {
    try {
      const res = await apiFetch('/api/secrets');
      if (res.ok) setSecrets(await res.json());
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    fetchSecrets();
    apiFetch('/api/secrets/names')
      .then((r) => (r.ok ? r.json() : []))
      .then((names: UsableName[]) => {
        setUsable(names);
        if (names.length > 0) setName(names[0].variable_name);
      });
  }, []);

  const handleUpsert = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!name.trim() || !value.trim()) {
      setError('Both the variable name and value are required.');
      return;
    }
    setSaving(true);
    setError(null);
    try {
      const res = await apiFetch('/api/secrets', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ variable_name: name, value }),
      });
      if (!res.ok) {
        const body = await res.json().catch(() => ({ detail: 'Request failed' }));
        throw new Error(body.detail || 'Request failed');
      }
      setValue('');
      fetchSecrets();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Could not save secret.');
    } finally {
      setSaving(false);
    }
  };

  const handleDelete = async (varName: string) => {
    if (!confirm(`Delete secret '${varName}'? This cannot be undone.`)) return;
    const res = await apiFetch(`/api/secrets/${encodeURIComponent(varName)}`, {
      method: 'DELETE',
    });
    if (res.ok || res.status === 204) fetchSecrets();
  };

  return (
    <div className="space-y-6 animate-fade-in">
      <div>
        <h2 className="text-2xl font-semibold tracking-tight">Secrets</h2>
        <p className="text-sm text-muted-foreground mt-0.5">
          Encrypted, write-only store for the credentials the backend can read from here
          instead of from <code className="font-mono">.env</code>. Values are encrypted at
          rest with <code className="font-mono">VAULT_SEED</code> and used only by the
          backend — once saved they cannot be displayed again, only replaced or deleted.
        </p>
      </div>

      <Card>
        <CardContent className="pt-5 pb-5 space-y-4">
          <form onSubmit={handleUpsert} className="space-y-3">
            <div className="grid gap-3 sm:grid-cols-[1fr_1fr_auto] sm:items-end">
              <div className="space-y-1.5">
                <Label htmlFor="s-name">Secret</Label>
                <select
                  id="s-name"
                  className="flex h-9 w-full rounded-md border border-input bg-background px-3 text-sm"
                  value={name}
                  onChange={(e) => setName(e.target.value)}
                >
                  {(usable.length > 0 ? usable : [{ variable_name: 'APIFY_TOKEN', purpose: '' }]).map((u) => (
                    <option key={u.variable_name} value={u.variable_name}>{u.variable_name}</option>
                  ))}
                </select>
              </div>
              <div className="space-y-1.5">
                <Label htmlFor="s-value">Value</Label>
                <Input
                  id="s-value"
                  type="password"
                  placeholder="paste secret value"
                  value={value}
                  onChange={(e) => setValue(e.target.value)}
                />
              </div>
              <Button type="submit" size="sm" disabled={saving}>
                {saving ? (
                  <Loader2 className="h-3.5 w-3.5 mr-1.5 animate-spin" />
                ) : (
                  <Plus className="h-3.5 w-3.5 mr-1.5" />
                )}
                Save
              </Button>
            </div>
            <p className="text-xs text-muted-foreground">
              {usable.find((u) => u.variable_name === name)?.purpose}
            </p>
            {error && (
              <p className="text-sm text-destructive flex items-start gap-1.5">
                <AlertCircle className="h-3.5 w-3.5 mt-0.5 shrink-0" />
                {error}
              </p>
            )}
          </form>
        </CardContent>
      </Card>

      {loading ? (
        <div className="flex items-center justify-center py-12">
          <Loader2 className="h-6 w-6 animate-spin text-muted-foreground" />
        </div>
      ) : secrets.length === 0 ? (
        <Card className="border-dashed">
          <CardContent className="flex flex-col items-center justify-center py-16 gap-3">
            <KeyRound className="h-10 w-10 text-muted-foreground/40" />
            <p className="text-muted-foreground text-sm">No secrets stored.</p>
          </CardContent>
        </Card>
      ) : (
        <div className="space-y-2">
          {secrets.map((s) => (
            <Card key={s.variable_name}>
              <CardContent className="p-4">
                <div className="flex items-center gap-4">
                  <div className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-primary/10">
                    <KeyRound className="h-4 w-4 text-primary" />
                  </div>
                  <div className="flex-1 min-w-0">
                    <div className="font-medium text-sm">
                      {s.variable_name}
                      {s.used === false && (
                        <span className="ml-2 rounded-full bg-muted px-2 py-0.5 text-[11px] font-normal text-muted-foreground">
                          not used by the app — safe to delete
                        </span>
                      )}
                    </div>
                    <div className="text-xs text-muted-foreground font-mono mt-0.5 truncate">
                      {s.masked_value}
                    </div>
                    <div className="text-xs text-muted-foreground/70 mt-0.5">
                      Updated {new Date(s.updated_at).toLocaleString()}
                    </div>
                  </div>
                  <div className="flex items-center gap-1.5 shrink-0">
                    <Button
                      variant="outline"
                      size="icon"
                      className="h-7 w-7 text-destructive hover:bg-destructive/10"
                      title="Delete"
                      onClick={() => handleDelete(s.variable_name)}
                    >
                      <Trash2 className="h-3.5 w-3.5" />
                    </Button>
                  </div>
                </div>
              </CardContent>
            </Card>
          ))}
        </div>
      )}
    </div>
  );
}
