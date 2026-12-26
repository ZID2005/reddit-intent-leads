import { useState, useEffect, useCallback } from 'react';
import { AlternativeItem, OpportunityCard, SignalItem } from '../types/intelligence';
import { authFetch } from '../lib/authFetch';

const API_BASE = import.meta.env.VITE_SCHEDULER_API_URL || 'http://localhost:8000';

export interface IntelligenceFilters {
  workspaceId: string;
  projectId: string;
  sourceType: string;
  category: string;
  status: string;
  includeDuplicates: boolean;
  savedOnly: boolean;
}

export function useIntelligence(initialWorkspace = 'synthetic-demo', initialProject = 'design-approvals') {
  const [filters, setFilters] = useState<IntelligenceFilters>({
    workspaceId: initialWorkspace,
    projectId: initialProject,
    sourceType: '',
    category: '',
    status: '',
    includeDuplicates: true,
    savedOnly: false,
  });
  const [signals, setSignals] = useState<SignalItem[]>([]);
  const [opportunities, setOpportunities] = useState<OpportunityCard[]>([]);
  const [alternatives, setAlternatives] = useState<AlternativeItem[]>([]);
  const [health, setHealth] = useState<{
    observations_total: number;
    duplicate_copies: number;
    status_counts: Record<string, number>;
    source_counts: Record<string, number>;
    recent_tokens_used: number;
    source_connections: {
      source_type: string;
      connection_name: string;
      enabled: boolean;
      permission_status: string;
      cursor: string | null;
      last_successful_run_at: string | null;
      last_status: string;
      last_error: string | null;
    }[];
    analysis_runs: {
      id: string;
      model_name: string;
      prompt_version: string;
      status: string;
      scored_count: number;
      failed_retryable_count: number;
      failed_terminal_count: number;
      ungrounded_spans_dropped: number;
      prompt_tokens: number;
      completion_tokens: number;
    }[];
  } | null>(null);
  const [workspaces, setWorkspaces] = useState<{ id: string; name: string; role?: string }[]>([]);
  const [projects, setProjects] = useState<{ project_id: string; observations: number; clusters: number }[]>([]);
  const [topics, setTopics] = useState<{
    id: string;
    workspace_id: string;
    project_id: string;
    query: string;
    se_site: string;
    hn_tags: string;
    exact_phrase: boolean;
    target_segment: string | null;
    target_question: string | null;
    fetch_limit: number;
    score_limit: number;
    enabled: boolean;
    last_scanned_at: string | null;
    last_status: string;
    last_error: string | null;
  }[]>([]);
  const [intelScheduler, setIntelScheduler] = useState<{
    enabled: boolean;
    status: string;
    interval_hours: number;
    workspace_id: string;
    project_id: string;
    query: string;
    se_site: string;
    last_run_at: string | null;
    next_run_at: string | null;
    last_status: string | null;
    last_hn_inserted: number;
    last_se_inserted: number;
    last_scored: number;
    last_failed_retryable: number;
    last_clusters_rebuilt: number;
    last_error: string | null;
  } | null>(null);
  const [loading, setLoading] = useState(false);
  const [rebuilding, setRebuilding] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const fetchAll = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const sigParams = new URLSearchParams({
        workspace_id: filters.workspaceId,
        project_id: filters.projectId,
        include_duplicates: String(filters.includeDuplicates),
      });
      if (filters.sourceType) sigParams.set('source_type', filters.sourceType);
      if (filters.category) sigParams.set('category', filters.category);
      if (filters.status) sigParams.set('status', filters.status);

      const oppParams = new URLSearchParams({
        workspace_id: filters.workspaceId,
        project_id: filters.projectId,
        saved_only: String(filters.savedOnly),
      });

      const altParams = new URLSearchParams({
        workspace_id: filters.workspaceId,
        project_id: filters.projectId,
      });

      const [sigRes, oppRes, altRes, healthRes, wsRes, projRes, schedRes, topicRes] = await Promise.all([
        authFetch(`${API_BASE}/api/intelligence/signals?${sigParams.toString()}`),
        authFetch(`${API_BASE}/api/intelligence/opportunities?${oppParams.toString()}`),
        authFetch(`${API_BASE}/api/intelligence/alternatives?${altParams.toString()}`),
        authFetch(`${API_BASE}/api/intelligence/health?workspace_id=${encodeURIComponent(filters.workspaceId)}`),
        authFetch(`${API_BASE}/api/intelligence/workspaces`),
        authFetch(`${API_BASE}/api/intelligence/projects?workspace_id=${encodeURIComponent(filters.workspaceId)}`),
        authFetch(`${API_BASE}/api/scheduler/intelligence/status`),
        authFetch(`${API_BASE}/api/intelligence/topics?workspace_id=${encodeURIComponent(filters.workspaceId)}`),
      ]);

      if (wsRes.ok) {
        const wsData = await wsRes.json();
        setWorkspaces(wsData.items || []);
      }
      if (projRes.ok) {
        const projData = await projRes.json();
        setProjects(projData.items || []);
      } else {
        setProjects([]);
      }
      if (schedRes.ok) {
        setIntelScheduler(await schedRes.json());
      }
      if (topicRes.ok) {
        const tData = await topicRes.json();
        setTopics(tData.items || []);
      } else {
        setTopics([]);
      }

      if (!sigRes.ok || !oppRes.ok || !altRes.ok) {
        throw new Error('Could not load intelligence data from backend (check workspace access).');
      }

      const [sigData, oppData, altData] = await Promise.all([
        sigRes.json(),
        oppRes.json(),
        altRes.json(),
      ]);

      setSignals(sigData.items || []);
      setOpportunities(oppData.items || []);
      setAlternatives(altData.items || []);
      if (healthRes.ok) {
        setHealth(await healthRes.json());
      } else {
        setHealth(null);
      }
    } catch (err: unknown) {
      const message = err instanceof Error ? err.message : 'Failed to load intelligence views.';
      setError(message);
    } finally {
      setLoading(false);
    }
  }, [filters]);

  useEffect(() => {
    fetchAll();
  }, [fetchAll]);

  const rebuildClusters = useCallback(async () => {
    setRebuilding(true);
    setError(null);
    try {
      const res = await authFetch(`${API_BASE}/api/intelligence/clusters/rebuild`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          workspace_id: filters.workspaceId,
          project_id: filters.projectId,
        }),
      });
      if (!res.ok) throw new Error('Cluster rebuild failed.');
      await fetchAll();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Cluster rebuild failed.');
    } finally {
      setRebuilding(false);
    }
  }, [filters.workspaceId, filters.projectId, fetchAll]);

  const toggleSaveCluster = useCallback(async (clusterId: string, nextSaved: boolean) => {
    try {
      const res = await authFetch(`${API_BASE}/api/intelligence/clusters/${clusterId}/save`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ is_saved: nextSaved }),
      });
      if (!res.ok) throw new Error('Could not update saved state.');
      setOpportunities(prev =>
        prev.map(c => (c.id === clusterId ? { ...c, is_saved: nextSaved } : c))
      );
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Could not save opportunity.');
    }
  }, []);

  const createWorkspace = useCallback(async (id: string, name: string) => {
    setError(null);
    const res = await authFetch(`${API_BASE}/api/intelligence/workspaces`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ id, name }),
    });
    if (!res.ok) {
      const data = await res.json().catch(() => ({}));
      throw new Error(data.detail || 'Could not create workspace.');
    }
    setFilters(prev => ({ ...prev, workspaceId: id }));
  }, []);

  const purgeExpired = useCallback(async () => {
    setError(null);
    const res = await authFetch(
      `${API_BASE}/api/intelligence/retention/purge?workspace_id=${encodeURIComponent(filters.workspaceId)}`,
      { method: 'POST' }
    );
    if (!res.ok) throw new Error('Could not purge expired observations.');
    const data = await res.json();
    await fetchAll();
    return Number(data.deleted_expired || 0);
  }, [filters.workspaceId, fetchAll]);

  const triggerIntelRefresh = useCallback(async () => {
    setError(null);
    const res = await authFetch(`${API_BASE}/api/scheduler/intelligence/run`, {
      method: 'POST',
    });
    if (!res.ok) {
      const data = await res.json().catch(() => ({}));
      throw new Error(data.detail || 'Could not trigger multi-source refresh.');
    }
    await fetchAll();
  }, [fetchAll]);

  const updateIntelSchedule = useCallback(async (intervalHours: number, enabled: boolean) => {
    setError(null);
    const res = await authFetch(`${API_BASE}/api/scheduler/intelligence/config`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ interval_hours: intervalHours, enabled }),
    });
    if (!res.ok) {
      const data = await res.json().catch(() => ({}));
      throw new Error(data.detail || 'Could not update intelligence schedule.');
    }
    setIntelScheduler(await res.json());
  }, []);

  const saveTopic = useCallback(async (input: {
    query: string;
    se_site: string;
    project_id?: string;
    target_segment?: string;
  }) => {
    setError(null);
    const res = await authFetch(`${API_BASE}/api/intelligence/topics`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        workspace_id: filters.workspaceId,
        query: input.query,
        se_site: input.se_site,
        project_id: input.project_id || undefined,
        target_segment: input.target_segment || undefined,
      }),
    });
    if (!res.ok) {
      const data = await res.json().catch(() => ({}));
      throw new Error(data.detail || 'Could not save topic.');
    }
    const created = await res.json();
    await fetchAll();
    return created;
  }, [filters.workspaceId, fetchAll]);

  const toggleTopicEnabled = useCallback(async (topicId: string, enabled: boolean) => {
    setError(null);
    const res = await authFetch(`${API_BASE}/api/intelligence/topics/${topicId}`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ enabled }),
    });
    if (!res.ok) {
      const data = await res.json().catch(() => ({}));
      throw new Error(data.detail || 'Could not update topic.');
    }
    await fetchAll();
  }, [fetchAll]);

  const deleteTopic = useCallback(async (topicId: string) => {
    setError(null);
    const res = await authFetch(`${API_BASE}/api/intelligence/topics/${topicId}`, {
      method: 'DELETE',
    });
    if (!res.ok) {
      const data = await res.json().catch(() => ({}));
      throw new Error(data.detail || 'Could not delete topic.');
    }
    await fetchAll();
  }, [fetchAll]);

  const scanTopicNow = useCallback(async (topicId: string) => {
    setError(null);
    const res = await authFetch(`${API_BASE}/api/intelligence/topics/${topicId}/scan`, {
      method: 'POST',
    });
    if (!res.ok) {
      const data = await res.json().catch(() => ({}));
      throw new Error(data.detail || 'Could not start topic scan.');
    }
    return await res.json();
  }, []);

  return {
    filters,
    setFilters,
    signals,
    opportunities,
    alternatives,
    health,
    workspaces,
    projects,
    topics,
    intelScheduler,
    loading,
    rebuilding,
    error,
    refresh: fetchAll,
    rebuildClusters,
    toggleSaveCluster,
    createWorkspace,
    purgeExpired,
    triggerIntelRefresh,
    updateIntelSchedule,
    saveTopic,
    toggleTopicEnabled,
    deleteTopic,
    scanTopicNow,
  };
}
