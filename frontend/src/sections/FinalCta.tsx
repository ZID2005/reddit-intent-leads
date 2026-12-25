import React from 'react';
import { PerformanceOverview } from '.';

const dashboardData = [
  {
    id: 'week',
    label: 'Weekly',
    metrics: [
      {
        id: 'm1',
        label: 'Observations',
        value: '21',
        changePercent: 18.0,
        icon: 'chart' as const,
      },
      {
        id: 'm2',
        label: 'Sources Live',
        value: '6',
        changePercent: 50.0,
        icon: 'users' as const,
      },
      {
        id: 'm3',
        label: 'Verified Quotes',
        value: '22',
        changePercent: 100.0,
        icon: 'product' as const,
      },
      {
        id: 'm4',
        label: 'Copies Filtered',
        value: '1',
        changePercent: -100.0,
        icon: 'finance' as const,
      },
    ],
    activities: [
      {
        id: 'a1',
        title: 'Client approvals cluster refreshed',
        timestamp: '2 hours ago',
        value: '4 independent',
        isPositive: true,
      },
      {
        id: 'a2',
        title: 'Duplicate copy excluded from counts',
        timestamp: '5 hours ago',
        value: 'syn-005',
        isPositive: false,
      },
    ],
  },
  {
    id: 'month',
    label: 'Snapshot',
    metrics: [
      {
        id: 'm1',
        label: 'Legacy Leads',
        value: '997',
        changePercent: 12.4,
        icon: 'chart' as const,
      },
      {
        id: 'm2',
        label: 'Scheduler Runs',
        value: '88',
        changePercent: 9.2,
        icon: 'users' as const,
      },
      {
        id: 'm3',
        label: 'RLS Tables',
        value: '19 / 19',
        changePercent: 100.0,
        icon: 'product' as const,
      },
      {
        id: 'm4',
        label: 'Anon Leaks',
        value: '0',
        changePercent: 0,
        icon: 'finance' as const,
      },
    ],
    activities: [
      {
        id: 'a1',
        title: 'Stack Exchange & HN free APIs connected',
        timestamp: 'Today',
        value: '$0 / mo',
        isPositive: true,
      },
      {
        id: 'a2',
        title: 'Zero-score error fallback eliminated',
        timestamp: 'Today',
        value: 'retryable',
        isPositive: true,
      },
    ],
  },
];

interface FinalCtaProps {
  onStart: () => void;
}

export function FinalCta({ onStart }: FinalCtaProps) {
  return (
    <PerformanceOverview
      title="Turn Scattered Signals Into"
      accentWord="Evidence-Backed Decisions"
      subtitle="Group recurring problems across permitted sources, verify every quote verbatim, and track validation experiments in one workspace. (Sample metrics shown reflect the SignalRadar 2.0 demo workspace, not total market size.)"
      ctaLabel="Open Intelligence Workspace"
      onCtaClick={onStart}
      periods={dashboardData}
      defaultPeriodId="week"
    />
  );
}

export default FinalCta;
