import { useEffect, useState } from 'react';
import { AlertCircle, Eye, EyeOff, KeyRound, Loader2, Plus, Trash2 } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Card, CardContent } from '@/components/ui/card';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';

interface SecretRow {
  variable_name: string;
  masked_value: string;
  created_at: string;
  updated_at: string;
}

export default function SecretsPage() {
  const [secrets, setSecrets] = useState<SecretRow[]>([]);
  const [loading, setLoading] = useState(true);
  const [name, setName] = useState('');
  const [value, setValue] = useState('');
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [revealed, setRevealed] = useState<Record<string, string>>({});
  const [revealing, setRevealing] = useState<string | null>(null);

  const fetchSecrets = async () => {
    try {
      const res = await fetch('/api/secrets');
      if (res.ok) setSecrets(await res.json());
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    fetchSecrets();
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
      const res = await fetch('/api/secrets', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ variable_name: name, value }),
      });
      if (!res.ok) {
        const body = await res.json().catch(() => ({ detail: 'Request failed' }));
        throw new Error(body.detail || 'Request failed');
      }
      setName('');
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
    const res = await fetch(`/api/secrets/${encodeURIComponent(varName)}`, {
      method: 'DELETE',
    });
    if (res.ok || res.status === 204) {
      setRevealed((r) => {
        const next = { ...r };
        delete next[varName];
        return next;
      });
      fetchSecrets();
    }
  };

  const handleToggleReveal = async (varName: string) => {
    if (revealed[varName]) {
      setRevealed((r) => {
        const next = { ...r };
        delete next[varName];
        return next;
      });
      return;
    }
    setRevealing(varName);
    try {
      const res = await fetch(`/api/secrets/${encodeURIComponent(varName)}/value`);
      if (!res.ok) throw new Error('Could not decrypt secret.');
      const body = await res.json();
      setRevealed((r) => ({ ...r, [varName]: body.value }));
    } catch {
      setError('Could not reveal that secret — is VAULT_SEED set?');
    } finally {
      setRevealing(null);
    }
  };

  return (
    <div className="space-y-6 animate-fade-in">
      <div>
        <h2 className="text-2xl font-semibold tracking-tight">Secrets</h2>
        <p className="text-sm text-muted-foreground mt-0.5">
          Encrypted key-value store. Values are Fernet-encrypted at rest using VAULT_SEED.
        </p>
      </div>

      <Card>
        <CardContent className="pt-5 pb-5 space-y-4">
          <form onSubmit={handleUpsert} className="space-y-3">
            <div className="grid gap-3 sm:grid-cols-[1fr_1fr_auto] sm:items-end">
              <div className="space-y-1.5">
                <Label htmlFor="s-name">Variable name</Label>
                <Input
                  id="s-name"
                  placeholder="APIFY_TOKEN"
                  value={name}
                  onChange={(e) => setName(e.target.value)}
                />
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
            {error && (
              <p className="text-sm text-destructive flex items-center gap-1.5">
                <AlertCircle className="h-3.5 w-3.5" />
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
                    <div className="font-medium text-sm">{s.variable_name}</div>
                    <div className="text-xs text-muted-foreground font-mono mt-0.5 truncate">
                      {revealed[s.variable_name] ?? s.masked_value}
                    </div>
                    <div className="text-xs text-muted-foreground/70 mt-0.5">
                      Updated {new Date(s.updated_at).toLocaleString()}
                    </div>
                  </div>
                  <div className="flex items-center gap-1.5 shrink-0">
                    <Button
                      variant="outline"
                      size="icon"
                      className="h-7 w-7"
                      title={revealed[s.variable_name] ? 'Hide value' : 'Reveal value'}
                      onClick={() => handleToggleReveal(s.variable_name)}
                      disabled={revealing === s.variable_name}
                    >
                      {revealing === s.variable_name ? (
                        <Loader2 className="h-3.5 w-3.5 animate-spin" />
                      ) : revealed[s.variable_name] ? (
                        <EyeOff className="h-3.5 w-3.5" />
                      ) : (
                        <Eye className="h-3.5 w-3.5" />
                      )}
                    </Button>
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
