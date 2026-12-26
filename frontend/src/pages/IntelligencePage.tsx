import { useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { User } from '@supabase/supabase-js';
import {
  AlertTriangle,
  ArrowLeft,
  Bookmark,
  Layers,
  RefreshCw,
  ShieldAlert,
  Sparkles,
} from 'lucide-react';
import { useIntelligence } from '../hooks/useIntelligence';
import { useValidationAndAlerts } from '../hooks/useValidationAndAlerts';

type TabKey = 'opportunities' | 'signals' | 'alternatives' | 'validation' | 'alerts' | 'settings';

function scoreBadge(label: string, value: number | null) {
  return (
    <div className="bg-black/40 border border-white/10 rounded-lg px-2.5 py-1.5 min-w-[72px]">
      <div className="text-[10px] font-mono uppercase tracking-wider text-white/40">{label}</div>
      <div className="text-sm font-mono font-semibold text-white">
        {value === null ? '—' : value}
      </div>
    </div>
  );
}

export function IntelligencePage({ user }: { user?: User | null }) {
  const navigate = useNavigate();
  const [activeTab, setActiveTab] = useState<TabKey>('opportunities');
  const {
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
    refresh,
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
  } = useIntelligence();
  const va = useValidationAndAlerts(filters.workspaceId, filters.projectId, user?.id);
  const [newWsId, setNewWsId] = useState('');
  const [newWsName, setNewWsName] = useState('');
  const [newTopicQuery, setNewTopicQuery] = useState('');
  const [newTopicSite, setNewTopicSite] = useState('pm');
  const [newTopicSegment, setNewTopicSegment] = useState('');
  const [topicMsg, setTopicMsg] = useState<string | null>(null);
  const [purgeMsg, setPurgeMsg] = useState<string | null>(null);
  const [schedMsg, setSchedMsg] = useState<string | null>(null);
  const [tgMsg, setTgMsg] = useState<string | null>(null);
  const [hypothesis, setHypothesis] = useState('');
  const [interviewNotes, setInterviewNotes] = useState('');
  const [testType, setTestType] = useState('interview');
  const [commitment, setCommitment] = useState('none');
  const [consentChecked, setConsentChecked] = useState(true);
  const [formMsg, setFormMsg] = useState<string | null>(null);

  return (
    <div className="min-h-screen bg-[#070708] text-white font-sans px-4 py-6 md:px-8 select-text">
      <div className="max-w-6xl mx-auto space-y-6">
        {/* Header */}
        <header className="flex flex-col md:flex-row md:items-center md:justify-between gap-4 border-b border-white/10 pb-5">
          <div className="space-y-1">
            <button
              onClick={() => navigate('/dashboard')}
              className="inline-flex items-center gap-1.5 text-xs font-mono text-white/50 hover:text-[#C6FF34] transition-colors cursor-pointer"
            >
              <ArrowLeft className="w-3.5 h-3.5" />
              Back to Lead Discovery
            </button>
            <h1 className="text-2xl font-bold tracking-tight flex items-center gap-2">
              <Sparkles className="w-5 h-5 text-[#C6FF34]" />
              SignalRadar 2.0 Intelligence
            </h1>
            <p className="text-sm text-white/50">
              Evidence-backed opportunities, grounded quotes, alternatives, and explicit unknowns.
            </p>
          </div>

          <div className="flex items-center gap-2 flex-wrap">
            <label className="inline-flex items-center gap-1.5 text-xs font-mono text-white/50 bg-white/[0.04] border border-white/10 rounded-lg px-2.5 py-1.5">
              <span>Project:</span>
              <select
                aria-label="Active project"
                value={filters.projectId}
                onChange={e => setFilters(prev => ({ ...prev, projectId: e.target.value }))}
                className="bg-transparent text-white font-mono focus:outline-none cursor-pointer"
              >
                {!projects.some(p => p.project_id === filters.projectId) && (
                  <option className="bg-[#0d0d10]" value={filters.projectId}>
                    {filters.projectId}
                  </option>
                )}
                {projects.map(p => (
                  <option className="bg-[#0d0d10]" key={p.project_id} value={p.project_id}>
                    {p.project_id} ({p.observations} obs · {p.clusters} cluster{p.clusters === 1 ? '' : 's'})
                  </option>
                ))}
              </select>
            </label>
            <button
              onClick={() => setActiveTab('settings')}
              className="px-3 py-2 text-xs font-mono rounded-lg bg-white/5 hover:bg-white/10 border border-white/10 text-[#C6FF34] cursor-pointer"
            >
              + Topics
            </button>
            <button
              onClick={refresh}
              disabled={loading}
              className="px-3 py-2 text-xs font-mono rounded-lg bg-white/5 hover:bg-white/10 border border-white/10 text-white/80 inline-flex items-center gap-1.5 cursor-pointer disabled:opacity-50"
            >
              <RefreshCw className={`w-3.5 h-3.5 ${loading ? 'animate-spin' : ''}`} />
              Refresh
            </button>
            <button
              onClick={rebuildClusters}
              disabled={rebuilding}
              className="px-3.5 py-2 text-xs font-mono font-semibold rounded-lg bg-[#C6FF34] text-black hover:bg-[#b8f028] inline-flex items-center gap-1.5 cursor-pointer disabled:opacity-50"
            >
              <Layers className="w-3.5 h-3.5" />
              {rebuilding ? 'Rebuilding...' : 'Rebuild Clusters'}
            </button>
          </div>
        </header>

        {/* Tab Bar */}
        <div className="flex items-center gap-2 border-b border-white/10 pb-3">
          {(
            [
              { key: 'opportunities', label: `Opportunities (${opportunities.length})` },
              { key: 'signals', label: `Signals (${signals.length})` },
              { key: 'alternatives', label: `Alternatives (${alternatives.length})` },
              { key: 'validation', label: `Validation (${va.tests.length})` },
              { key: 'alerts', label: 'Telegram Alerts' },
              { key: 'settings', label: 'Settings / Health' },
            ] as const
          ).map(tab => (
            <button
              key={tab.key}
              onClick={() => setActiveTab(tab.key)}
              className={`px-4 py-1.5 rounded-full text-xs font-mono transition-colors cursor-pointer ${
                activeTab === tab.key
                  ? 'bg-[#C6FF34] text-black font-semibold'
                  : 'bg-white/5 text-white/60 hover:text-white border border-white/10'
              }`}
            >
              {tab.label}
            </button>
          ))}
        </div>

        {/* Non-extrapolation reminder */}
        <div className="flex items-start gap-2.5 bg-white/[0.03] border border-white/10 rounded-xl px-4 py-3 text-xs text-white/60">
          <ShieldAlert className="w-4 h-4 text-[#C6FF34] shrink-0 mt-0.5" />
          <span>
            Counts reflect unique permitted sample observations only. Near-duplicate copies are excluded from independent evidence counts, and social/research counts never prove total market size.
          </span>
        </div>

        {error && (
          <div className="flex items-center gap-2 bg-red-500/10 border border-red-500/30 text-red-300 rounded-xl px-4 py-3 text-sm">
            <AlertTriangle className="w-4 h-4 shrink-0" />
            <span>{error}</span>
          </div>
        )}

        {/* OPPORTUNITIES TAB */}
        {activeTab === 'opportunities' && (
          <section className="space-y-4">
            <label className="inline-flex items-center gap-2 text-xs text-white/60 cursor-pointer">
              <input
                type="checkbox"
                checked={filters.savedOnly}
                onChange={e => setFilters(prev => ({ ...prev, savedOnly: e.target.checked }))}
                className="accent-[#C6FF34]"
              />
              Saved opportunities only
            </label>

            {opportunities.length === 0 && !loading && (
              <div className="bg-white/[0.02] border border-white/10 rounded-2xl p-8 text-center text-sm text-white/50">
                No opportunity clusters yet. Click <span className="text-[#C6FF34]">Rebuild Clusters</span> to group scored observations.
              </div>
            )}

            {opportunities.map(card => (
              <article
                key={card.id}
                className="bg-white/[0.03] border border-white/10 rounded-2xl p-5 space-y-4"
              >
                <div className="flex items-start justify-between gap-4">
                  <div className="space-y-1.5">
                    <div className="flex items-center gap-2 flex-wrap">
                      <span className="px-2 py-0.5 rounded-full text-[10px] font-mono uppercase bg-[#C6FF34]/15 text-[#C6FF34] border border-[#C6FF34]/30">
                        {card.evidence_strength}
                      </span>
                      <span
                        className={`px-2 py-0.5 rounded-full text-[10px] font-mono uppercase border ${
                          card.freshness_status === 'fresh'
                            ? 'bg-emerald-500/15 text-emerald-300 border-emerald-500/30'
                            : 'bg-amber-500/15 text-amber-300 border-amber-500/30'
                        }`}
                      >
                        {card.freshness_status}
                      </span>
                      {card.affected_segment && (
                        <span className="text-[11px] text-white/50 font-mono">
                          segment: {card.affected_segment}
                        </span>
                      )}
                    </div>
                    <h2 className="text-lg font-semibold text-white">{card.issue_statement}</h2>
                    <p className="text-xs text-white/50">
                      <strong className="text-white/80">{card.independent_count}</strong> independent
                      {' · '}
                      <strong className="text-white/80">{card.duplicate_count}</strong> copy/copies excluded
                      {' · '}
                      <strong className="text-white/80">{card.counterevidence_count}</strong> counterexample(s)
                    </p>
                  </div>

                  <button
                    onClick={() => toggleSaveCluster(card.id, !card.is_saved)}
                    className={`p-2 rounded-lg border cursor-pointer transition-colors ${
                      card.is_saved
                        ? 'bg-[#C6FF34]/20 border-[#C6FF34]/40 text-[#C6FF34]'
                        : 'bg-white/5 border-white/10 text-white/40 hover:text-white'
                    }`}
                    title={card.is_saved ? 'Remove saved opportunity' : 'Save opportunity'}
                  >
                    <Bookmark className="w-4 h-4" fill={card.is_saved ? 'currentColor' : 'none'} />
                  </button>
                </div>

                {/* Separate Dimension Averages */}
                <div className="flex flex-wrap gap-2">
                  {scoreBadge('Rel', card.avg_relevance)}
                  {scoreBadge('Pain', card.avg_pain_severity)}
                  {scoreBadge('Urg', card.avg_urgency)}
                  {scoreBadge('Intent', card.avg_purchase_intent)}
                  <div className="bg-black/40 border border-white/10 rounded-lg px-3 py-1.5 flex items-center gap-1.5 flex-wrap">
                    <span className="text-[10px] font-mono uppercase text-white/40 mr-1">Sources</span>
                    {Object.entries(card.source_breakdown).map(([src, cnt]) => (
                      <span
                        key={src}
                        className="text-[11px] font-mono px-1.5 py-0.5 rounded bg-white/10 text-white/80"
                      >
                        {src}: {cnt}
                      </span>
                    ))}
                  </div>
                </div>

                {/* Alternatives */}
                {card.mentioned_alternatives.length > 0 && (
                  <div className="flex items-center gap-2 flex-wrap text-xs">
                    <span className="text-white/40 font-mono uppercase text-[10px]">Alternatives:</span>
                    {card.mentioned_alternatives.map(alt => (
                      <span
                        key={alt}
                        className="px-2 py-0.5 rounded bg-white/5 border border-white/10 text-white/80"
                      >
                        {alt}
                      </span>
                    ))}
                  </div>
                )}

                {/* Supporting Evidence & Counterexamples */}
                <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
                  <div className="bg-black/30 border border-white/10 rounded-xl p-3 space-y-2">
                    <div className="text-[10px] font-mono uppercase tracking-wider text-white/40">
                      Grounded Supporting Evidence
                    </div>
                    {card.sample_evidence.map(ev => (
                      <div key={ev.observation_id} className="text-xs border-l-2 border-[#C6FF34]/50 pl-2.5 space-y-1">
                        <div className="text-white/70 font-medium">
                          {ev.title || ev.external_id}{' '}
                          <span className="text-[10px] font-mono text-white/40">({ev.source_type})</span>
                        </div>
                        {ev.quotes.slice(0, 2).map((q, idx) => (
                          <div key={idx} className="text-white/50 italic">
                            &ldquo;{q.quote_text}&rdquo;{' '}
                            <span className="not-italic text-[10px] text-white/30">[{q.dimension}]</span>
                          </div>
                        ))}
                      </div>
                    ))}
                  </div>

                  <div className="bg-black/30 border border-white/10 rounded-xl p-3 space-y-2">
                    <div className="text-[10px] font-mono uppercase tracking-wider text-amber-300/80">
                      Counterevidence & Open Unknowns
                    </div>
                    {card.counterexamples.map(ce => (
                      <div key={ce.observation_id} className="text-xs border-l-2 border-amber-400/60 pl-2.5 space-y-1">
                        <div className="text-amber-200/90 font-medium">
                          {ce.title || ce.external_id}{' '}
                          <span className="text-[10px] font-mono text-white/40">({ce.source_type})</span>
                        </div>
                        {ce.quotes.slice(0, 2).map((q, idx) => (
                          <div key={idx} className="text-white/50 italic">
                            &ldquo;{q.quote_text}&rdquo;
                          </div>
                        ))}
                      </div>
                    ))}
                    <ul className="list-disc list-inside text-xs text-white/50 space-y-1 pt-1">
                      {card.open_assumptions.map((item, idx) => (
                        <li key={idx}>{item}</li>
                      ))}
                    </ul>
                  </div>
                </div>
              </article>
            ))}
          </section>
        )}

        {/* SIGNALS TAB */}
        {activeTab === 'signals' && (
          <section className="space-y-4">
            <div className="flex flex-wrap items-center gap-3 text-xs">
              <select
                value={filters.sourceType}
                onChange={e => setFilters(prev => ({ ...prev, sourceType: e.target.value }))}
                className="bg-black/50 border border-white/10 rounded-lg px-2.5 py-1.5 text-white"
              >
                <option value="">All sources</option>
                <option value="hacker_news">hacker_news</option>
                <option value="stack_exchange">stack_exchange</option>
                <option value="synthetic">synthetic</option>
                <option value="interview">interview</option>
                <option value="survey">survey</option>
                <option value="support">support</option>
                <option value="csv_import">csv_import</option>
                <option value="json_import">json_import</option>
              </select>
              <select
                value={filters.status}
                onChange={e => setFilters(prev => ({ ...prev, status: e.target.value }))}
                className="bg-black/50 border border-white/10 rounded-lg px-2.5 py-1.5 text-white"
              >
                <option value="">All statuses</option>
                <option value="queued">queued</option>
                <option value="scored">scored</option>
                <option value="failed_retryable">failed_retryable</option>
                <option value="failed_terminal">failed_terminal</option>
                <option value="reviewed">reviewed</option>
              </select>
              <label className="inline-flex items-center gap-1.5 text-white/60 cursor-pointer">
                <input
                  type="checkbox"
                  checked={filters.includeDuplicates}
                  onChange={e =>
                    setFilters(prev => ({ ...prev, includeDuplicates: e.target.checked }))
                  }
                  className="accent-[#C6FF34]"
                />
                Show duplicate copies
              </label>
            </div>

            <div className="space-y-3">
              {signals.map(sig => (
                <article
                  key={sig.id}
                  className="bg-white/[0.03] border border-white/10 rounded-xl p-4 space-y-2.5"
                >
                  <div className="flex items-start justify-between gap-3 flex-wrap">
                    <div className="space-y-1">
                      <div className="flex items-center gap-2 flex-wrap text-[10px] font-mono uppercase">
                        <span className="px-2 py-0.5 rounded bg-white/10 text-white/80">
                          {sig.source_type}
                        </span>
                        <span className="px-2 py-0.5 rounded bg-white/5 border border-white/10 text-white/60">
                          {sig.classification_status}
                        </span>
                        {sig.is_duplicate_content && (
                          <span className="px-2 py-0.5 rounded bg-amber-500/15 border border-amber-500/30 text-amber-300">
                            duplicate copy
                          </span>
                        )}
                        {sig.score?.is_counterevidence && (
                          <span className="px-2 py-0.5 rounded bg-rose-500/15 border border-rose-500/30 text-rose-300">
                            counterexample
                          </span>
                        )}
                      </div>
                      <h3 className="text-sm font-semibold text-white">
                        {sig.title || sig.external_id}
                      </h3>
                    </div>

                    {sig.score && (
                      <div className="flex gap-1.5 flex-wrap">
                        {scoreBadge('Rel', sig.score.relevance_score)}
                        {scoreBadge('Pain', sig.score.pain_severity_score)}
                        {scoreBadge('Urg', sig.score.urgency_score)}
                        {scoreBadge('Intent', sig.score.purchase_intent_score)}
                      </div>
                    )}
                  </div>

                  <p className="text-xs text-white/65 leading-relaxed">{sig.body}</p>

                  {sig.last_error && sig.classification_status !== 'scored' && (
                    <div className="text-[11px] font-mono text-amber-300/90">
                      Retry info (attempt {sig.attempt_count}): {sig.last_error}
                    </div>
                  )}

                  {sig.evidence_refs.length > 0 && (
                    <div className="flex flex-wrap gap-2 pt-1">
                      {sig.evidence_refs.map(ref => (
                        <span
                          key={ref.id}
                          className="text-[11px] bg-black/40 border border-white/10 rounded-lg px-2 py-1 text-white/60"
                        >
                          <strong className="text-[#C6FF34]/80 font-mono">{ref.dimension}:</strong>{' '}
                          &ldquo;{ref.quote_text}&rdquo;
                        </span>
                      ))}
                    </div>
                  )}
                </article>
              ))}
            </div>
          </section>
        )}

        {/* ALTERNATIVES TAB */}
        {activeTab === 'alternatives' && (
          <section className="space-y-3">
            {alternatives.length === 0 && !loading && (
              <div className="bg-white/[0.02] border border-white/10 rounded-2xl p-8 text-center text-sm text-white/50">
                No mentioned alternatives yet. Rebuild clusters after scoring observations.
              </div>
            )}
            {alternatives.map(alt => (
              <article
                key={alt.name}
                className="bg-white/[0.03] border border-white/10 rounded-xl p-4 space-y-2.5"
              >
                <div className="flex items-center justify-between gap-2 flex-wrap">
                  <div className="flex items-center gap-2">
                    <h3 className="text-base font-semibold text-white">{alt.name}</h3>
                    <span className="text-[10px] font-mono uppercase px-2 py-0.5 rounded bg-amber-500/15 border border-amber-500/30 text-amber-200">
                      User-reported claim
                    </span>
                  </div>
                  <div className="text-xs font-mono text-white/50">
                    {alt.mention_count} independent mention(s) · {alt.sources.join(', ')}
                  </div>
                </div>
                <p className="text-[11px] text-white/40">{alt.verified_feature_note}</p>
                <div className="space-y-1.5">
                  {alt.evidence_quotes.map((q, idx) => (
                    <div
                      key={idx}
                      className="text-xs text-white/65 border-l-2 border-white/20 pl-2.5 italic"
                    >
                      &ldquo;{q.quote_text}&rdquo;{' '}
                      <span className="not-italic text-[10px] font-mono text-white/40">
                        ({q.source_type} · {q.dimension})
                      </span>
                    </div>
                  ))}
                </div>
              </article>
            ))}
          </section>
        )}

        {/* VALIDATION TAB */}
        {activeTab === 'validation' && (
          <section className="space-y-5">
            <form
              onSubmit={async e => {
                e.preventDefault();
                if (!hypothesis.trim()) return;
                setFormMsg(null);
                try {
                  await va.createTest({
                    hypothesis: hypothesis.trim(),
                    test_type: testType,
                    interview_notes: interviewNotes.trim(),
                    buyer_commitment: commitment,
                    cluster_id: opportunities[0]?.id ?? null,
                    consent_confirmed: consentChecked,
                  });
                  setHypothesis('');
                  setInterviewNotes('');
                  setFormMsg('Validation test recorded.');
                } catch (err: unknown) {
                  setFormMsg(err instanceof Error ? err.message : 'Failed to save test.');
                }
              }}
              className="bg-white/[0.03] border border-white/10 rounded-2xl p-5 space-y-3"
            >
              <h2 className="text-sm font-semibold text-white">New Validation Hypothesis / Experiment</h2>
              <input
                value={hypothesis}
                onChange={e => setHypothesis(e.target.value)}
                placeholder="e.g., Small design studios will pay $39/mo for zero-login client approvals"
                className="w-full bg-black/50 border border-white/10 rounded-lg px-3 py-2 text-xs text-white placeholder:text-white/30"
              />
              <textarea
                value={interviewNotes}
                onChange={e => setInterviewNotes(e.target.value)}
                rows={2}
                placeholder="Consented interview/experiment notes (avoid unnecessary personal details)"
                className="w-full bg-black/50 border border-white/10 rounded-lg px-3 py-2 text-xs text-white placeholder:text-white/30"
              />
              <div className="flex flex-wrap items-center gap-3 text-xs">
                <select
                  value={testType}
                  onChange={e => setTestType(e.target.value)}
                  className="bg-black/50 border border-white/10 rounded-lg px-2.5 py-1.5 text-white"
                >
                  <option value="interview">interview</option>
                  <option value="landing_page">landing_page</option>
                  <option value="concierge">concierge</option>
                  <option value="pilot">pilot</option>
                  <option value="pricing_test">pricing_test</option>
                </select>
                <select
                  value={commitment}
                  onChange={e => setCommitment(e.target.value)}
                  className="bg-black/50 border border-white/10 rounded-lg px-2.5 py-1.5 text-white"
                >
                  <option value="none">no commitment</option>
                  <option value="interest">interest</option>
                  <option value="meeting_booked">meeting booked</option>
                  <option value="letter_of_intent">letter of intent</option>
                  <option value="paid_pilot">paid pilot</option>
                </select>
                <label className="inline-flex items-center gap-1.5 text-white/60 cursor-pointer">
                  <input
                    type="checkbox"
                    checked={consentChecked}
                    onChange={e => setConsentChecked(e.target.checked)}
                    className="accent-[#C6FF34]"
                  />
                  Consent confirmed
                </label>
                <button
                  type="submit"
                  className="ml-auto px-4 py-1.5 rounded-lg bg-[#C6FF34] text-black font-mono text-xs font-semibold hover:bg-[#b8f028] cursor-pointer"
                >
                  Save Experiment
                </button>
              </div>
              {formMsg && <div className="text-xs font-mono text-[#C6FF34]">{formMsg}</div>}
            </form>

            <div className="space-y-3">
              {va.tests.map(t => (
                <article key={t.id} className="bg-white/[0.03] border border-white/10 rounded-xl p-4 space-y-2.5">
                  <div className="flex items-start justify-between gap-3 flex-wrap">
                    <div>
                      <div className="flex items-center gap-2 text-[10px] font-mono uppercase mb-1">
                        <span className="px-2 py-0.5 rounded bg-white/10 text-white/80">{t.test_type}</span>
                        <span className="px-2 py-0.5 rounded bg-[#C6FF34]/15 text-[#C6FF34] border border-[#C6FF34]/30">
                          {t.decision}
                        </span>
                        <span className="text-white/50">commitment: {t.buyer_commitment}</span>
                      </div>
                      <h3 className="text-sm font-semibold text-white">{t.hypothesis}</h3>
                    </div>
                    <div className="flex gap-1.5 text-[10px] font-mono">
                      {(['go', 'iterate', 'no_go', 'parked'] as const).map(dec => (
                        <button
                          key={dec}
                          onClick={() => va.updateDecision(t.id, dec, `Updated to ${dec} from workspace`)}
                          className="px-2 py-1 rounded bg-white/5 hover:bg-white/15 border border-white/10 text-white/70 cursor-pointer"
                        >
                          {dec}
                        </button>
                      ))}
                    </div>
                  </div>
                  {t.interview_notes && <p className="text-xs text-white/60">{t.interview_notes}</p>}
                  <div className="text-[11px] font-mono text-white/40">
                    History entries: {t.decision_history.length}
                  </div>
                </article>
              ))}
            </div>
          </section>
        )}

        {/* ALERTS TAB */}
        {activeTab === 'alerts' && (
          <section className="space-y-4">
            {va.prefs && (
              <div className="bg-white/[0.03] border border-white/10 rounded-2xl p-5 space-y-4">
                <div className="flex items-center justify-between gap-3 flex-wrap">
                  <div>
                    <h2 className="text-base font-semibold text-white">Opt-in Telegram Alert Preferences</h2>
                    <p className="text-xs text-white/50">
                      Link via a short-lived one-time code — bot tokens and secrets stay strictly server-side.
                    </p>
                  </div>
                  <span
                    className={`px-2.5 py-1 rounded-full text-[10px] font-mono uppercase border ${
                      va.prefs.telegram_linked
                        ? 'bg-emerald-500/15 text-emerald-300 border-emerald-500/30'
                        : 'bg-white/5 text-white/50 border-white/10'
                    }`}
                  >
                    {va.prefs.telegram_linked ? 'Linked' : 'Not linked'}
                  </span>
                </div>

                <div className="flex flex-wrap items-center gap-3 text-xs">
                  <select
                    value={va.prefs.frequency}
                    onChange={e =>
                      va.savePrefs({ frequency: e.target.value as 'instant' | 'daily' | 'weekly' })
                    }
                    className="bg-black/50 border border-white/10 rounded-lg px-2.5 py-1.5 text-white"
                  >
                    <option value="instant">instant</option>
                    <option value="daily">daily digest</option>
                    <option value="weekly">weekly digest</option>
                  </select>
                  <button
                    onClick={() => va.savePrefs({ paused: !va.prefs!.paused })}
                    className="px-3 py-1.5 rounded-lg bg-white/5 hover:bg-white/10 border border-white/10 text-white/80 cursor-pointer"
                  >
                    {va.prefs.paused ? 'Resume Alerts' : 'Pause Alerts'}
                  </button>
                  <button
                    onClick={va.generateLinkCode}
                    className="px-3.5 py-1.5 rounded-lg bg-[#C6FF34] text-black font-mono font-semibold hover:bg-[#b8f028] cursor-pointer"
                  >
                    Generate Link Code
                  </button>
                  {va.prefs.telegram_linked && (
                    <button
                      onClick={async () => {
                        try {
                          const res = await va.sendTestAlert();
                          setTgMsg(`Sent redesigned alert card (msg_id=${res.message_id}) — tap Save/Dismiss/Pause in Telegram!`);
                        } catch (err: unknown) {
                          setTgMsg(err instanceof Error ? err.message : 'Failed to send test alert.');
                        }
                      }}
                      className="px-3.5 py-1.5 rounded-lg bg-emerald-500/20 hover:bg-emerald-500/30 border border-emerald-500/40 text-emerald-200 font-mono font-semibold cursor-pointer"
                    >
                      Send Test Card
                    </button>
                  )}
                </div>

                {tgMsg && <div className="text-xs font-mono text-[#C6FF34]">{tgMsg}</div>}

                {va.botStatus && (
                  <div className="text-xs font-mono text-white/60">
                    Bot: {va.botStatus.bot_username ? `@${va.botStatus.bot_username}` : 'configured'} · Mode: {va.botStatus.mode}
                    {va.botStatus.running ? ' (live instant callbacks active)' : ''} · Commands: /status · /digest · /pause · /resume · /help · /stop
                  </div>
                )}

                {va.linkCommand && (
                  <div className="bg-black/50 border border-[#C6FF34]/30 rounded-lg px-3 py-2 text-xs font-mono text-[#C6FF34]">
                    Send this one-time command to your SignalRadar Telegram bot (expires in 10m):{' '}
                    <strong className="text-white">{va.linkCommand}</strong>
                  </div>
                )}

                <div className="text-xs text-white/50 font-mono">
                  Timezone: {va.prefs.timezone} · Quiet hours: {va.prefs.quiet_hours_start ?? 'off'}–{va.prefs.quiet_hours_end ?? 'off'} · Min relevance: {va.prefs.min_relevance} · Min intent: {va.prefs.min_purchase_intent}
                </div>
              </div>
            )}

            <div className="bg-white/[0.03] border border-white/10 rounded-2xl p-5 space-y-2.5">
              <h3 className="text-sm font-semibold text-white">Delivery Outbox Audit ({va.outbox.length})</h3>
              {va.outbox.length === 0 ? (
                <p className="text-xs text-white/40">No alerts queued yet.</p>
              ) : (
                va.outbox.map(item => (
                  <div key={item.id} className="bg-black/40 border border-white/10 rounded-lg px-3 py-2 text-xs flex justify-between gap-3">
                    <div>
                      <div className="text-white/80">{item.summary_text}</div>
                      <div className="text-[10px] font-mono text-white/40">{item.signal_key}</div>
                    </div>
                    <span className="text-[10px] font-mono uppercase text-[#C6FF34] shrink-0">
                      {item.status}
                    </span>
                  </div>
                ))
              )}
            </div>
          </section>
        )}

        {/* SETTINGS / HEALTH TAB */}
        {activeTab === 'settings' && (
          <section className="space-y-4">
            <div className="bg-white/[0.03] border border-white/10 rounded-2xl p-5 space-y-3">
              <h2 className="text-base font-semibold text-white">Workspaces & Isolation</h2>
              <div className="flex flex-wrap items-center gap-2 text-xs">
                <span className="text-white/50 font-mono">Active:</span>
                <select
                  value={filters.workspaceId}
                  onChange={e => setFilters(prev => ({ ...prev, workspaceId: e.target.value }))}
                  className="bg-black/50 border border-white/10 rounded-lg px-2.5 py-1.5 text-white font-mono"
                >
                  <option value={filters.workspaceId}>{filters.workspaceId}</option>
                  {workspaces
                    .filter(w => w.id !== filters.workspaceId)
                    .map(w => (
                      <option key={w.id} value={w.id}>
                        {w.id} ({w.name})
                      </option>
                    ))}
                </select>
              </div>
              <form
                onSubmit={async e => {
                  e.preventDefault();
                  if (!newWsId.trim() || !newWsName.trim()) return;
                  try {
                    await createWorkspace(newWsId.trim().toLowerCase(), newWsName.trim());
                    setNewWsId('');
                    setNewWsName('');
                    setPurgeMsg('Workspace created and set active.');
                  } catch (err: unknown) {
                    setPurgeMsg(err instanceof Error ? err.message : 'Failed to create workspace.');
                  }
                }}
                className="flex flex-wrap gap-2 text-xs pt-1"
              >
                <input
                  value={newWsId}
                  onChange={e => setNewWsId(e.target.value)}
                  placeholder="workspace-id (lowercase)"
                  className="bg-black/50 border border-white/10 rounded-lg px-3 py-1.5 min-w-[230px] flex-1 sm:flex-none sm:w-64 text-white placeholder:text-white/30 font-mono"
                />
                <input
                  value={newWsName}
                  onChange={e => setNewWsName(e.target.value)}
                  placeholder="Display name"
                  className="bg-black/50 border border-white/10 rounded-lg px-3 py-1.5 min-w-[180px] flex-1 sm:flex-none sm:w-52 text-white placeholder:text-white/30"
                />
                <button
                  type="submit"
                  className="px-3 py-1.5 rounded-lg bg-[#C6FF34] text-black font-mono font-semibold cursor-pointer"
                >
                  Create Workspace
                </button>
              </form>
            </div>

            <div className="bg-white/[0.03] border border-white/10 rounded-2xl p-5 space-y-4">
              <div>
                <h2 className="text-base font-semibold text-white">Tracked Topics &amp; Niches</h2>
                <p className="text-xs text-white/50">
                  Every user/workspace can track multiple niches, pause or switch focus day-to-day, and scan any topic immediately — no .env edits needed.
                </p>
              </div>
              <form
                onSubmit={async e => {
                  e.preventDefault();
                  if (!newTopicQuery.trim()) return;
                  try {
                    const created = await saveTopic({
                      query: newTopicQuery.trim(),
                      se_site: newTopicSite,
                      target_segment: newTopicSegment.trim() || undefined,
                    });
                    setNewTopicQuery('');
                    setNewTopicSegment('');
                    setTopicMsg(`Tracking "${created.query}" under project '${created.project_id}'. Click Scan Now to fetch immediately!`);
                  } catch (err: unknown) {
                    setTopicMsg(err instanceof Error ? err.message : 'Failed to save topic.');
                  }
                }}
                className="flex flex-wrap gap-2 text-xs"
              >
                <input
                  value={newTopicQuery}
                  onChange={e => setNewTopicQuery(e.target.value)}
                  placeholder="Keyword / niche (e.g. invoice chasing)"
                  className="bg-black/50 border border-white/10 rounded-lg px-3 py-1.5 min-w-[240px] flex-1 sm:flex-none sm:w-64 text-white placeholder:text-white/30"
                />
                <select
                  aria-label="Stack Exchange site"
                  value={newTopicSite}
                  onChange={e => setNewTopicSite(e.target.value)}
                  className="bg-black/50 border border-white/10 rounded-lg px-2.5 py-1.5 text-white font-mono cursor-pointer"
                >
                  <option value="pm">pm (Project Mgmt)</option>
                  <option value="freelancing">freelancing</option>
                  <option value="softwarerecs">softwarerecs</option>
                  <option value="softwareengineering">softwareengineering</option>
                  <option value="startups">startups</option>
                  <option value="workplace">workplace</option>
                  <option value="webapps">webapps</option>
                </select>
                <input
                  value={newTopicSegment}
                  onChange={e => setNewTopicSegment(e.target.value)}
                  placeholder="Target audience (optional)"
                  className="bg-black/50 border border-white/10 rounded-lg px-3 py-1.5 min-w-[180px] flex-1 sm:flex-none sm:w-52 text-white placeholder:text-white/30"
                />
                <button
                  type="submit"
                  className="px-3.5 py-1.5 rounded-lg bg-[#C6FF34] text-black font-mono font-semibold cursor-pointer"
                >
                  Save &amp; Track
                </button>
              </form>
              {topicMsg && <div className="text-xs font-mono text-[#C6FF34]">{topicMsg}</div>}
              {topics.length === 0 ? (
                <p className="text-xs text-white/40 font-mono">
                  No custom topics saved yet — add any niche above to start tracking.
                </p>
              ) : (
                <div className="space-y-2">
                  {topics.map(t => (
                    <div
                      key={t.id}
                      className="bg-black/40 border border-white/10 rounded-lg px-3 py-2.5 text-xs flex flex-wrap items-center justify-between gap-2"
                    >
                      <div className="space-y-0.5">
                        <div className="flex items-center gap-2 flex-wrap">
                          <span className={`font-semibold ${t.enabled ? 'text-white' : 'text-white/40 line-through'}`}>
                            {t.query}
                          </span>
                          <span className="px-1.5 py-0.5 rounded bg-white/5 border border-white/10 font-mono text-[10px] text-white/60">
                            {t.project_id} · {t.se_site}
                          </span>
                          <span
                            className={`px-1.5 py-0.5 rounded font-mono text-[10px] uppercase border ${
                              t.enabled
                                ? 'bg-emerald-500/15 text-emerald-300 border-emerald-500/30'
                                : 'bg-white/5 text-white/40 border-white/10'
                            }`}
                          >
                            {t.enabled ? 'active' : 'paused'}
                          </span>
                        </div>
                        <div className="text-[11px] font-mono text-white/40">
                          {t.target_segment ? `Audience: ${t.target_segment} · ` : ''}
                          Last scan: {t.last_status}
                          {t.last_scanned_at ? ` (${new Date(t.last_scanned_at).toLocaleString()})` : ''}
                        </div>
                      </div>
                      <div className="flex items-center gap-1.5 flex-wrap font-mono text-[11px]">
                        <button
                          onClick={() => {
                            setFilters(prev => ({ ...prev, projectId: t.project_id }));
                            setActiveTab('opportunities');
                          }}
                          className="px-2.5 py-1 rounded bg-white/5 hover:bg-white/10 border border-white/10 text-white/80 cursor-pointer"
                        >
                          Open
                        </button>
                        <button
                          onClick={async () => {
                            try {
                              const res = await scanTopicNow(t.id);
                              setTopicMsg(res.message || `Scan started for '${t.query}'.`);
                            } catch (err: unknown) {
                              setTopicMsg(err instanceof Error ? err.message : 'Scan failed.');
                            }
                          }}
                          className="px-2.5 py-1 rounded bg-[#C6FF34]/15 hover:bg-[#C6FF34]/25 border border-[#C6FF34]/30 text-[#C6FF34] cursor-pointer"
                        >
                          Scan Now
                        </button>
                        <button
                          onClick={() => toggleTopicEnabled(t.id, !t.enabled)}
                          className="px-2.5 py-1 rounded bg-white/5 hover:bg-white/10 border border-white/10 text-white/70 cursor-pointer"
                        >
                          {t.enabled ? 'Pause' : 'Resume'}
                        </button>
                        <button
                          onClick={async () => {
                            try {
                              await deleteTopic(t.id);
                              setTopicMsg(`Removed topic "${t.query}".`);
                            } catch (err: unknown) {
                              setTopicMsg(err instanceof Error ? err.message : 'Delete failed.');
                            }
                          }}
                          className="px-2.5 py-1 rounded bg-red-500/10 hover:bg-red-500/20 border border-red-500/25 text-red-300 cursor-pointer"
                        >
                          Delete
                        </button>
                      </div>
                    </div>
                  ))}
                </div>
              )}
            </div>

            {intelScheduler && (
              <div className="bg-white/[0.03] border border-white/10 rounded-2xl p-5 space-y-3">
                <div className="flex items-center justify-between gap-2 flex-wrap">
                  <div>
                    <h2 className="text-base font-semibold text-white">Automated Multi-Source Refresh (Free APIs)</h2>
                    <p className="text-xs text-white/50">
                      Official Hacker News + Stack Exchange APIs with saved cursors and gentle 12s Groq pacing.
                    </p>
                  </div>
                  <div className="flex items-center gap-2 flex-wrap">
                    <button
                      onClick={async () => {
                        try {
                          await updateIntelSchedule(intelScheduler.interval_hours, !intelScheduler.enabled);
                          setSchedMsg(
                            intelScheduler.enabled
                              ? 'Multi-source scheduler paused.'
                              : `Multi-source scheduler enabled (every ${intelScheduler.interval_hours}h).`
                          );
                        } catch (err: unknown) {
                          setSchedMsg(err instanceof Error ? err.message : 'Failed to toggle scheduler.');
                        }
                      }}
                      className="px-3 py-1.5 text-xs font-mono rounded-lg bg-white/5 hover:bg-white/10 border border-white/10 text-white/80 cursor-pointer"
                    >
                      {intelScheduler.enabled ? 'Pause Auto-Refresh' : 'Enable Auto-Refresh'}
                    </button>
                    <button
                      onClick={async () => {
                        try {
                          await triggerIntelRefresh();
                          setSchedMsg('Multi-source refresh started in background.');
                        } catch (err: unknown) {
                          setSchedMsg(err instanceof Error ? err.message : 'Failed to trigger refresh.');
                        }
                      }}
                      disabled={intelScheduler.status === 'running'}
                      className="px-3 py-1.5 text-xs font-mono font-semibold rounded-lg bg-[#C6FF34] text-black hover:bg-[#b8f028] cursor-pointer disabled:opacity-50"
                    >
                      {intelScheduler.status === 'running' ? 'Running...' : 'Run Refresh Now'}
                    </button>
                  </div>
                </div>
                <div className="grid grid-cols-2 md:grid-cols-4 gap-2 text-xs font-mono">
                  <div className="bg-black/40 border border-white/10 rounded-lg p-3">
                    <div className="text-white/40 text-[10px]">Status</div>
                    <div className="text-sm font-semibold text-white">
                      {intelScheduler.enabled ? intelScheduler.status : 'paused'}
                    </div>
                  </div>
                  <div className="bg-black/40 border border-white/10 rounded-lg p-3">
                    <div className="text-white/40 text-[10px]">Query / Site</div>
                    <div className="text-sm font-semibold text-white truncate">
                      {intelScheduler.query} · {intelScheduler.se_site}
                    </div>
                  </div>
                  <div className="bg-black/40 border border-white/10 rounded-lg p-3">
                    <div className="text-white/40 text-[10px]">Last HN / SE Added</div>
                    <div className="text-sm font-semibold text-[#C6FF34]">
                      +{intelScheduler.last_hn_inserted} / +{intelScheduler.last_se_inserted}
                    </div>
                  </div>
                  <div className="bg-black/40 border border-white/10 rounded-lg p-3">
                    <div className="text-white/40 text-[10px]">Last Scored / Clusters</div>
                    <div className="text-sm font-semibold text-white">
                      {intelScheduler.last_scored} / {intelScheduler.last_clusters_rebuilt}
                    </div>
                  </div>
                </div>
                <div className="flex flex-wrap items-center justify-between gap-2 text-xs font-mono text-white/50">
                  <div className="flex items-center gap-1.5 flex-wrap">
                    <span>Interval:</span>
                    {[1, 3, 6, 12, 24].map(h => (
                      <button
                        key={h}
                        onClick={async () => {
                          try {
                            await updateIntelSchedule(h, intelScheduler.enabled);
                            setSchedMsg(`Schedule updated to every ${h}h.`);
                          } catch (err: unknown) {
                            setSchedMsg(err instanceof Error ? err.message : 'Failed to update interval.');
                          }
                        }}
                        className={`px-2 py-0.5 rounded border cursor-pointer ${
                          intelScheduler.interval_hours === h
                            ? 'bg-[#C6FF34] text-black border-[#C6FF34] font-semibold'
                            : 'bg-white/5 text-white/60 border-white/10 hover:text-white'
                        }`}
                      >
                        {h}h
                      </button>
                    ))}
                  </div>
                  <div>
                    Next run: {intelScheduler.next_run_at ? new Date(intelScheduler.next_run_at).toLocaleString() : '—'}
                  </div>
                </div>
                {(schedMsg || intelScheduler.last_error) && (
                  <div className={`text-xs font-mono ${intelScheduler.last_error && !schedMsg ? 'text-amber-300' : 'text-[#C6FF34]'}`}>
                    {schedMsg || `Last warning: ${intelScheduler.last_error}`}
                  </div>
                )}
              </div>
            )}

            {health && (
              <>
                <div className="bg-white/[0.03] border border-white/10 rounded-2xl p-5 space-y-3">
                  <div className="flex items-center justify-between gap-2 flex-wrap">
                    <h2 className="text-base font-semibold text-white">Pipeline Health & Retention</h2>
                    <button
                      onClick={async () => {
                        try {
                          const deleted = await purgeExpired();
                          setPurgeMsg(`Purged ${deleted} expired observation(s).`);
                        } catch (err: unknown) {
                          setPurgeMsg(err instanceof Error ? err.message : 'Purge failed.');
                        }
                      }}
                      className="px-3 py-1.5 text-xs font-mono rounded-lg bg-white/5 hover:bg-white/10 border border-white/10 text-white/80 cursor-pointer"
                    >
                      Purge Expired
                    </button>
                  </div>
                  <div className="grid grid-cols-2 md:grid-cols-4 gap-2 text-xs font-mono">
                    <div className="bg-black/40 border border-white/10 rounded-lg p-3">
                      <div className="text-white/40 text-[10px]">Observations</div>
                      <div className="text-lg font-semibold text-white">{health.observations_total}</div>
                    </div>
                    <div className="bg-black/40 border border-white/10 rounded-lg p-3">
                      <div className="text-white/40 text-[10px]">Duplicate Copies</div>
                      <div className="text-lg font-semibold text-amber-300">{health.duplicate_copies}</div>
                    </div>
                    <div className="bg-black/40 border border-white/10 rounded-lg p-3">
                      <div className="text-white/40 text-[10px]">Tokens (recent runs)</div>
                      <div className="text-lg font-semibold text-[#C6FF34]">{health.recent_tokens_used}</div>
                    </div>
                    <div className="bg-black/40 border border-white/10 rounded-lg p-3">
                      <div className="text-white/40 text-[10px]">Connections</div>
                      <div className="text-lg font-semibold text-white">{health.source_connections.length}</div>
                    </div>
                  </div>
                  {purgeMsg && <div className="text-xs font-mono text-[#C6FF34]">{purgeMsg}</div>}
                </div>

                <div className="bg-white/[0.03] border border-white/10 rounded-2xl p-5 space-y-2">
                  <h3 className="text-sm font-semibold text-white">Source Connections & Cursors</h3>
                  {health.source_connections.map((conn, idx) => (
                    <div
                      key={`${conn.source_type}:${conn.connection_name}:${conn.cursor ?? idx}`}
                      className="bg-black/40 border border-white/10 rounded-lg px-3 py-2 text-xs font-mono flex flex-wrap justify-between gap-2"
                    >
                      <span className="text-white/80">
                        {conn.source_type} · {conn.connection_name} ({conn.permission_status})
                      </span>
                      <span className="text-white/50">
                        cursor={conn.cursor || 'none'} · status={conn.last_status}
                      </span>
                    </div>
                  ))}
                </div>

                <div className="bg-white/[0.03] border border-white/10 rounded-2xl p-5 space-y-2">
                  <h3 className="text-sm font-semibold text-white">Recent Scoring Runs</h3>
                  {health.analysis_runs.map(run => (
                    <div
                      key={run.id}
                      className="bg-black/40 border border-white/10 rounded-lg px-3 py-2 text-xs font-mono flex flex-wrap justify-between gap-2"
                    >
                      <span className="text-white/80">
                        {run.model_name} ({run.prompt_version}) · {run.status}
                      </span>
                      <span className="text-white/50">
                        ok={run.scored_count} retry={run.failed_retryable_count} term={run.failed_terminal_count} drop={run.ungrounded_spans_dropped} tok={run.prompt_tokens + run.completion_tokens}
                      </span>
                    </div>
                  ))}
                </div>
              </>
            )}
          </section>
        )}
      </div>
    </div>
  );
}

export default IntelligencePage;
