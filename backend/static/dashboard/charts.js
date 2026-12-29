/* charts.js — thin Chart.js 4 factory themed for the Industrial Graphite
   design system (redesign 2026-12-03). Chart.js is vendored at
   static/vendor/chart.umd.min.js so the dashboard works fully offline.

   Chart color rules (DESIGN_SYSTEM.md §2):
   - metric colors and shop colors never co-render on the same chart;
   - semantic status colors are never used for chart series;
   - invalid/missing samples stay gaps (spanGaps: false) — never bridged;
   - discrete quantities (occupancy, fan level) render as step lines. */

const CHART_FONT = {
  family: 'system-ui, -apple-system, "Segoe UI", Roboto, sans-serif',
  size: 10.5,
  weight: 500,
};
const MONO_FONT = 'ui-monospace, "JetBrains Mono", "Cascadia Mono", Consolas, monospace';
const GRID = 'rgba(52, 74, 90, 0.5)';     /* derived from border token #344652 */
const GRID_SOFT = 'rgba(52, 74, 90, 0.28)';
const TICK = '#8C9AA4';                    /* text-low token */
const TOOLTIP_BG = 'rgba(12, 19, 25, 0.96)';  /* surface-inset token */

/* Apply theme defaults once. */
if (window.Chart) {
  Chart.defaults.font.family = CHART_FONT.family;
  Chart.defaults.font.size = CHART_FONT.size;
  Chart.defaults.color = TICK;
  Chart.defaults.borderColor = GRID_SOFT;
  Chart.defaults.plugins.legend.labels.boxWidth = 10;
  Chart.defaults.plugins.legend.labels.boxHeight = 10;
  Chart.defaults.plugins.legend.labels.usePointStyle = true;
  Chart.defaults.plugins.legend.labels.padding = 14;
  Chart.defaults.plugins.tooltip.backgroundColor = TOOLTIP_BG;
  Chart.defaults.plugins.tooltip.borderColor = 'rgba(52, 74, 90, 0.9)';
  Chart.defaults.plugins.tooltip.borderWidth = 1;
  Chart.defaults.plugins.tooltip.titleColor = '#EDF3F5';
  Chart.defaults.plugins.tooltip.bodyColor = '#B5C2C9';
  Chart.defaults.plugins.tooltip.padding = 10;
  Chart.defaults.plugins.tooltip.titleFont = { family: MONO_FONT, size: 10.5 };
  Chart.defaults.plugins.tooltip.bodyFont = { family: MONO_FONT, size: 11 };
  Chart.defaults.animation.duration = 260;
}

/* Create a time line chart.
   labels: ['HH:MM:SS', ...] ascending; series: [{label, data, color, unit,
   stepped: bool, dashed: bool}]. */
export function createLineChart(canvas, labels, series, { yTitle } = {}) {
  if (!window.Chart) return null;
  return new Chart(canvas, {
    type: 'line',
    data: {
      labels,
      datasets: series.map((s) => seriesDataset(s)),
    },
    options: lineOptions(series, yTitle),
  });
}

function seriesDataset(s) {
  return {
    label: s.label,
    data: s.data,
    borderColor: s.color,
    backgroundColor: s.color,
    borderWidth: 2,
    pointRadius: 0,
    pointHitRadius: 12,
    tension: s.stepped ? 0 : 0.25,
    stepped: s.stepped ? 'before' : false,
    spanGaps: false,
    borderDash: s.dashed ? [5, 4] : undefined,
  };
}

function lineOptions(series, yTitle = '') {
  const unit = series.find((s) => s.unit && s.unit !== '')?.unit || '';
  return {
    responsive: true,
    maintainAspectRatio: false,
    animation: { duration: 260 },
    interaction: { mode: 'nearest', intersect: false },
    plugins: {
      legend: { display: series.length > 1, position: 'top', align: 'end' },
      tooltip: {
        callbacks: {
          label: (ctx) => {
            const v = ctx.parsed.y;
            if (v === null || v === undefined) return `${ctx.dataset.label}: —`;
            return `${ctx.dataset.label}: ${Number(v).toFixed(2)}${unit ? ` ${unit}` : ''}`;
          },
        },
      },
    },
    scales: {
      x: {
        grid: { color: GRID_SOFT },
        ticks: {
          color: TICK, maxTicksLimit: 8, maxRotation: 0, autoSkip: true,
          font: { family: MONO_FONT, size: 10 },
        },
        title: { display: true, text: 'Time (local clock)', color: TICK, font: CHART_FONT },
      },
      y: {
        grid: { color: GRID },
        ticks: {
          color: TICK, font: { family: MONO_FONT, size: 10 },
        },
        title: { display: !!yTitle, text: yTitle || '', color: TICK, font: CHART_FONT },
      },
    },
  };
}

/* Grouped bar chart (shop comparison at coarse granularity).
   labels: category labels; series: [{label, data, color, unit}] */
export function createBarChart(canvas, labels, series, { yTitle } = {}) {
  if (!window.Chart) return null;
  const unit = series.find((s) => s.unit)?.unit || '';
  return new Chart(canvas, {
    type: 'bar',
    data: {
      labels,
      datasets: series.map((s) => ({
        label: s.label,
        data: s.data,
        backgroundColor: s.color,
        borderRadius: 3,
        borderSkipped: false,
        maxBarThickness: 34,
      })),
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      animation: { duration: 260 },
      interaction: { mode: 'index', intersect: false },
      plugins: {
        legend: { display: series.length > 1, position: 'top', align: 'end' },
        tooltip: {
          callbacks: {
            label: (ctx) => `${ctx.dataset.label}: ${Number(ctx.parsed.y).toFixed(2)}${unit ? ` ${unit}` : ''}`,
          },
        },
      },
      scales: {
        x: {
          grid: { display: false },
          ticks: { color: TICK, font: { family: MONO_FONT, size: 10 } },
          title: { display: !!yTitle, text: yTitle || '', color: TICK, font: CHART_FONT },
        },
        y: {
          grid: { color: GRID_SOFT },
          ticks: { color: TICK, font: { family: MONO_FONT, size: 10 } },
          beginAtZero: true,
        },
      },
    },
  });
}

/* Mixed chart: bars (entries / visitor volume) + line (average occupancy)
   on independent axes — deliberately two visual encodings so "busiest
   occupancy hour" and "highest traffic hour" can never be confused. */
export function createHourlyMixedChart(canvas, labels, { occupancy, entries,
  occupancyLabel = 'Average occupancy', entriesLabel = 'Entries' } = {}) {
  if (!window.Chart) return null;
  return new Chart(canvas, {
    data: {
      labels,
      datasets: [
        {
          type: 'bar', label: entriesLabel, data: entries,
          backgroundColor: '#9C8FE0', borderRadius: 3, borderSkipped: false,
          maxBarThickness: 30, yAxisID: 'yEntries',
        },
        {
          type: 'line', label: occupancyLabel, data: occupancy,
          borderColor: OCCUPANCY_COLOR, backgroundColor: OCCUPANCY_COLOR,
          borderWidth: 2, pointRadius: 2, pointHitRadius: 10, tension: 0.25,
          spanGaps: false, yAxisID: 'yOccupancy',
        },
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      animation: { duration: 260 },
      interaction: { mode: 'index', intersect: false },
      plugins: {
        legend: { display: true, position: 'top', align: 'end' },
        tooltip: {
          callbacks: {
            label: (ctx) => `${ctx.dataset.label}: ${
              ctx.parsed.y === null || ctx.parsed.y === undefined
                ? '—' : Number(ctx.parsed.y).toFixed(2)}`,
          },
        },
      },
      scales: {
        x: {
          grid: { display: false },
          ticks: { color: TICK, font: { family: MONO_FONT, size: 10 } },
          title: { display: true, text: 'Hour of day (local render)',
                   color: TICK, font: CHART_FONT },
        },
        yOccupancy: {
          type: 'linear', position: 'left',
          grid: { color: GRID_SOFT }, beginAtZero: true,
          ticks: { color: TICK, font: { family: MONO_FONT, size: 10 } },
          title: { display: true, text: 'people', color: TICK, font: CHART_FONT },
        },
        yEntries: {
          type: 'linear', position: 'right',
          grid: { drawOnChartArea: false }, beginAtZero: true,
          ticks: { color: TICK, font: { family: MONO_FONT, size: 10 } },
          title: { display: true, text: 'entries', color: TICK, font: CHART_FONT },
        },
      },
    },
  });
}

/* Sparkline (no axes, no legend) for shop panels. */
export function createSparkline(canvas, color) {
  if (!window.Chart) return null;
  return new Chart(canvas, {
    type: 'line',
    data: { labels: [], datasets: [{
      label: '', data: [],
      borderColor: color, backgroundColor: color,
      borderWidth: 1.6, pointRadius: 0, pointHitRadius: 0,
      tension: 0.25, spanGaps: false,
    }] },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      animation: { duration: 200 },
      plugins: { legend: { display: false }, tooltip: { enabled: false } },
      scales: {
        x: { display: false },
        y: { display: false, grace: '12%' },
      },
      elements: { line: { capBezierPoints: true } },
    },
  });
}

/* Update an existing line chart with new labels/series without a page reload.
   Datasets are created on demand, so charts can start empty. */
export function updateLineChart(chart, labels, series) {
  if (!chart) return;
  chart.data.labels = labels;
  while (chart.data.datasets.length < series.length) {
    chart.data.datasets.push(seriesDataset(series[chart.data.datasets.length]));
  }
  chart.data.datasets.forEach((ds, i) => {
    if (!series[i]) return;
    const s = series[i];
    ds.data = s.data;
    ds.label = s.label;
    ds.borderColor = s.color;
    ds.backgroundColor = s.color;
    ds.stepped = s.stepped ? 'before' : false;
    ds.tension = s.stepped ? 0 : 0.25;
    ds.borderDash = s.dashed ? [5, 4] : undefined;
  });
  chart.data.datasets.length = series.length;
  chart.update('none');   // skip animation for smooth live updates
}

export function updateSparkline(chart, labels, data) {
  if (!chart) return;
  chart.data.labels = labels;
  chart.data.datasets[0].data = data;
  chart.update('none');
}

export function destroyChart(chart) {
  if (chart) { try { chart.destroy(); } catch (_) { /* noop */ } }
}

/* ------------------------------ color tokens ------------------------------ */
export const SHOP_COLORS = { 1: '#55B8A7', 2: '#9C8FE0', 3: '#D9A35B' };
export const TEMP_COLOR = '#E39A6B';
export const HUMIDITY_COLOR = '#7BAFE2';
export const CURRENT_COLOR = '#6FC7B4';
export const POWER_COLOR = '#A48FD0';
export const MQ_COLOR = '#7BC49A';
export const OCCUPANCY_COLOR = '#E0B074';
export const FAN_COLOR = '#B69AE8';
