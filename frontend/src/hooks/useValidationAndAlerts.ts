import { useState, useCallback, useEffect } from 'react';
import { authFetch } from '../lib/authFetch';

const API_BASE = import.meta.env.VITE_SCHEDULER_API_URL || 'http://localhost:8000';

export interface ValidationDecisionEntry {
  decision: string;
  confidence: string;
  buyer_commitment: string;
  rationale: string;
  at: string;
}

export interface ValidationTestItem {
  id: string;
  workspace_id: string;
  project_id: string;
  cluster_id: string | null;
  hypothesis: string;
  test_type: string;
  interview_notes: string;
  buyer_commitment: string;
  next_test: string | null;
  confidence: string;
  decision: string;
  decision_history: ValidationDecisionEntry[];
  consent_confirmed: boolean;
  updated_at: string;
}

export interface NotificationPrefsItem {
  user_id: string;
  workspace_id: string;
  enabled: boolean;
  paused: boolean;
  opt_in_categories: string[];
  min_relevance: number;
  min_purchase_intent: number;
  frequency: 'instant' | 'daily' | 'weekly';
  timezone: string;
  quiet_hours_start: number | null;
  quiet_hours_end: number | null;
  telegram_linked: boolean;
  linked_at: string | null;
}

export interface OutboxItem {
  id: string;
  signal_key: string;
  target_type: string;
  target_id: string;
  summary_text: string;
  status: string;
  attempt_count: number;
  last_error: string | null;
  delivered_at: string | null;
  created_at: string;
}

export function useValidationAndAlerts(workspaceId = 'synthetic-demo', projectId = 'design-approvals', userId?: string) {
  const [tests, setTests] = useState<ValidationTestItem[]>([]);
  const [prefs, setPrefs] = useState<NotificationPrefsItem | null>(null);
  const [outbox, setOutbox] = useState<OutboxItem[]>([]);
  const [botStatus, setBotStatus] = useState<{
    running: boolean;
    mode: string;
    bot_username: string | null;
    updates_processed: number;
    last_error: string | null;
  } | null>(null);
  const [linkCommand, setLinkCommand] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const fetchAll = useCallback(async () => {
    if (!userId) {
      setLoading(false);
      return;
    }
    setLoading(true);
    setError(null);
    try {
      const [testsRes, prefsRes, outboxRes, botRes] = await Promise.all([
        authFetch(`${API_BASE}/api/validation/tests?workspace_id=${encodeURIComponent(workspaceId)}&project_id=${encodeURIComponent(projectId)}`),
        authFetch(`${API_BASE}/api/notifications/preferences?user_id=${encodeURIComponent(userId)}`),
        authFetch(`${API_BASE}/api/notifications/outbox?user_id=${encodeURIComponent(userId)}`),
        authFetch(`${API_BASE}/api/notifications/telegram/status`),
      ]);
      if (!testsRes.ok || !prefsRes.ok || !outboxRes.ok) {
        throw new Error('Could not load validation or alert settings.');
      }
      const [tData, pData, oData] = await Promise.all([
        testsRes.json(),
        prefsRes.json(),
        outboxRes.json(),
      ]);
      setTests(tData.items || []);
      setPrefs(pData);
      setOutbox(oData.items || []);
      if (botRes.ok) {
        setBotStatus(await botRes.json());
      }
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to load Phase 4 data.');
    } finally {
      setLoading(false);
    }
  }, [workspaceId, projectId, userId]);

  useEffect(() => {
    fetchAll();
  }, [fetchAll]);

  const createTest = useCallback(async (input: {
    hypothesis: string;
    test_type: string;
    interview_notes: string;
    buyer_commitment: string;
    next_test?: string;
    cluster_id?: string | null;
    consent_confirmed: boolean;
  }) => {
    setError(null);
    const res = await authFetch(`${API_BASE}/api/validation/tests`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        workspace_id: workspaceId,
        project_id: projectId,
        ...input,
      }),
    });
    if (!res.ok) {
      const data = await res.json().catch(() => ({}));
      throw new Error(data.detail || 'Could not create validation test.');
    }
    await fetchAll();
  }, [workspaceId, projectId, fetchAll]);

  const updateDecision = useCallback(async (testId: string, decision: string, rationale: string) => {
    setError(null);
    const res = await authFetch(`${API_BASE}/api/validation/tests/${testId}/decision`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ decision, rationale }),
    });
    if (!res.ok) throw new Error('Could not record decision.');
    await fetchAll();
  }, [fetchAll]);

  const savePrefs = useCallback(async (next: Partial<NotificationPrefsItem>) => {
    if (!prefs || !userId) return;
    setError(null);
    const res = await authFetch(`${API_BASE}/api/notifications/preferences`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ...prefs, ...next, user_id: userId, workspace_id: workspaceId }),
    });
    if (!res.ok) throw new Error('Could not save notification preferences.');
    const updated = await res.json();
    setPrefs(updated);
  }, [prefs, userId, workspaceId]);

  const generateLinkCode = useCallback(async () => {
    if (!userId) {
      throw new Error('Sign in required to link Telegram alerts.');
    }
    setError(null);
    const res = await authFetch(`${API_BASE}/api/notifications/telegram/link-code`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ user_id: userId, workspace_id: workspaceId }),
    });
    if (!res.ok) throw new Error('Could not generate Telegram link code.');
    const data = await res.json();
    setLinkCommand(data.command);
  }, [userId, workspaceId]);

  const sendTestAlert = useCallback(async () => {
    if (!userId) {
      throw new Error('Sign in required to send a test alert.');
    }
    setError(null);
    const res = await authFetch(`${API_BASE}/api/notifications/test-alert`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        user_id: userId,
        workspace_id: workspaceId,
        project_id: projectId,
      }),
    });
    if (!res.ok) {
      const data = await res.json().catch(() => ({}));
      throw new Error(data.detail || 'Could not send test alert.');
    }
    return await res.json();
  }, [userId, workspaceId, projectId]);

  return {
    tests,
    prefs,
    outbox,
    botStatus,
    linkCommand,
    loading,
    error,
    refresh: fetchAll,
    createTest,
    updateDecision,
    savePrefs,
    generateLinkCode,
    sendTestAlert,
  };
}
