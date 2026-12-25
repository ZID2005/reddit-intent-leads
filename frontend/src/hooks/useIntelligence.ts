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

      const [sigRes, oppRes, altRes] = await Promise.all([
        authFetch(`${API_BASE}/api/intelligence/signals?${sigParams.toString()}`),
        authFetch(`${API_BASE}/api/intelligence/opportunities?${oppParams.toString()}`),
        authFetch(`${API_BASE}/api/intelligence/alternatives?${altParams.toString()}`),
      ]);

      if (!sigRes.ok || !oppRes.ok || !altRes.ok) {
        throw new Error('Could not load intelligence data from backend.');
      }

      const [sigData, oppData, altData] = await Promise.all([
        sigRes.json(),
        oppRes.json(),
        altRes.json(),
      ]);

      setSignals(sigData.items || []);
      setOpportunities(oppData.items || []);
      setAlternatives(altData.items || []);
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

  return {
    filters,
    setFilters,
    signals,
    opportunities,
    alternatives,
    loading,
    rebuilding,
    error,
    refresh: fetchAll,
    rebuildClusters,
    toggleSaveCluster,
  };
}
