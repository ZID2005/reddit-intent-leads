import React, { CSSProperties } from 'react';

export const tooltipStyle: CSSProperties = {
  background: 'rgba(7, 7, 8, 0.95)',
  border: '1px solid rgba(255, 255, 255, 0.08)',
  borderRadius: '8px',
  padding: '10px',
  boxShadow: '0 4px 12px rgba(0, 0, 0, 0.5)',
};

export const tooltipLabelStyle: CSSProperties = {
  color: 'rgba(255, 255, 255, 0.4)',
  fontSize: '11px',
  fontFamily: 'monospace',
  marginBottom: '4px',
};

export const tooltipItemStyle: CSSProperties = {
  color: '#ffffff',
  fontSize: '12px',
  padding: '2px 0',
};

export const limeGradient = (id: string) => (
  React.createElement('defs', null,
    React.createElement('linearGradient', { id, x1: '0', y1: '0', x2: '0', y2: '1' },
      React.createElement('stop', { offset: '0%', stopColor: '#C6FF34', stopOpacity: 0.85 }),
      React.createElement('stop', { offset: '100%', stopColor: '#C6FF34', stopOpacity: 0.15 })
    )
  )
);

export const areaGradient = (id: string) => (
  React.createElement('defs', null,
    React.createElement('linearGradient', { id, x1: '0', y1: '0', x2: '0', y2: '1' },
      React.createElement('stop', { offset: '0%', stopColor: '#C6FF34', stopOpacity: 0.3 }),
      React.createElement('stop', { offset: '100%', stopColor: '#C6FF34', stopOpacity: 0 })
    )
  )
);
