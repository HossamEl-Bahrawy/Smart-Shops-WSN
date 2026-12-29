(() => {
  'use strict';

  const REFRESH_MS = 5000;
  const SHOP_IDS = [1, 2, 3];
  const SHOP_NAMES = { 1: 'Shop 1', 2: 'Shop 2', 3: 'Shop 3' };
  const FAN_LABELS = ['OFF', 'MEDIUM', 'HIGH'];
  const PENDING_STATUSES = new Set(['PENDING', 'DISPATCHED', 'ACCEPTED']);
  const STATUS_COPY = {
    PENDING: { label: 'Pending', kind: 'warn', detail: 'Waiting for gateway dispatch' },
    DISPATCHED: { label: 'Dispatched', kind: 'warn', detail: 'Sent by backend to gateway queue' },
    ACCEPTED: { label: 'Node acknowledged', kind: 'warn', detail: 'Receipt acknowledged; execution not yet confirmed' },
    EXECUTED: { label: 'Executed', kind: 'good', detail: 'Node result received by backend' },
    FAILED: { label: 'Failed', kind: 'bad', detail: 'Node reported execution failure' },
    TIMEOUT: { label: 'Timeout', kind: 'bad', detail: 'Gateway reported command timeout' }
  };
  const COLORS = {
    ink: '#182230', muted: '#667085', line: '#E2E8E0', teal: '#4D8C7D',
    blue: '#315D7D', blueSoft: '#88A7BD', healthy: '#26734D', warning: '#B7791F',
    critical: '#B42318'
  };

  let currentShopId = 1;
  let summary = null;
  let historyLoadedShopId = null;
  let apiHealthy = null;
  let isRefreshing = false;
  let refreshAgain = false;
  let submittingCommand = false;
  let commandFeedback = { text: 'No command sent from this dashboard session.', kind: '' };
  let awaitingCommand = null;
  let previewActive = false;
  let previewLevel = 0;
  let previewTimer = null;
  let previewRunning = false;

  const $ = (id) => document.getElementById(id);

  function escapeHtml(value) {
    return String(value ?? '').replace(/[&<>"']/g, (ch) => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
    })[ch]);
  }

  function isValidLevel(value) {
    return Number.isInteger(value) && value >= 0 && value <= 2;
  }

  function formatNumber(value, digits = 2) {
    if (value === null || value === undefined || value === '' || !Number.isFinite(Number(value))) return 'N/A';
    const number = Number(value);
    return number.toLocaleString(undefined, { maximumFractionDigits: digits, minimumFractionDigits: digits });
  }

  function formatTime(epochSeconds, opts = {}) {
    if (epochSeconds === null || epochSeconds === undefined || !Number.isFinite(Number(epochSeconds)) || Number(epochSeconds) <= 0) return '—';
    try {
      return new Date(Number(epochSeconds) * 1000).toLocaleString(undefined, opts);
    } catch (_) {
      return '—';
    }
  }

  function formatClock(epochSeconds) {
    return formatTime(epochSeconds, { hour: '2-digit', minute: '2-digit', second: '2-digit' });
  }

  function relativeAge(seconds) {
    if (seconds === null || seconds === undefined || !Number.isFinite(Number(seconds))) return 'age unknown';
    const age = Math.max(0, Math.floor(Number(seconds)));
    if (age < 60) return `${age}s ago`;
    if (age < 3600) return `${Math.floor(age / 60)}m ago`;
    if (age < 86400) return `${Math.floor(age / 3600)}h ago`;
    return `${Math.floor(age / 86400)}d ago`;
  }

  async function getJson(url, options = {}) {
    const response = await fetch(url, { cache: 'no-store', ...options });
    let body;
    try { body = await response.json(); }
    catch (_) { body = null; }
    if (!response.ok) {
      const serverMessage = body && typeof body.error === 'string' ? body.error : `HTTP ${response.status}`;
      const error = new Error(serverMessage);
      error.status = response.status;
      throw error;
    }
    if (body === null || typeof body !== 'object') throw new Error('The backend returned an invalid response.');
    return body;
  }

  function selectedShop(summaryObject = summary) {
    if (!summaryObject || !Array.isArray(summaryObject.shops)) return null;
    return summaryObject.shops.find((shop) => Number(shop.shop_id) === currentShopId) || null;
  }

  function setServiceStatus(healthy, detail = '') {
    apiHealthy = healthy;
    const chip = $('apiChip');
    const stateText = healthy === true ? 'Flask API available' : healthy === false ? 'Flask API unavailable' : 'Checking API';
    const dotClass = healthy === true ? 'good' : healthy === false ? 'bad' : 'neutral';
    chip.innerHTML = `<span class="status-dot ${dotClass}"></span><span>${escapeHtml(stateText)}</span>`;
    $('sidebarServiceDot').className = `status-dot ${dotClass}`;
    $('sidebarServiceState').textContent = stateText;
    $('sidebarServiceDetail').textContent = healthy === true ? 'HTTP health endpoint OK' : healthy === false ? 'Requests may be failing' : 'Flask service health';
    if (detail) chip.title = detail;
  }

  async function refreshDashboard() {
    if (isRefreshing) {
      refreshAgain = true;
      return;
    }
    isRefreshing = true;
    do {
      refreshAgain = false;
      const shopAtStart = currentShopId;
      try {
        const healthPromise = getJson('/api/health').then((data) => {
          const ok = data.status === 'ok';
          setServiceStatus(ok, ok ? '' : 'Health endpoint returned an unexpected status.');
        }).catch((error) => setServiceStatus(false, error.message));
        const statusPromise = getJson(`/api/dashboard/summary?shop_id=${shopAtStart}`);
        const latestPromise = Promise.all(SHOP_IDS.map(async (sid) => {
          try {
            return [sid, await getJson(`/api/data/${sid}/latest`)];
          } catch (error) {
            if (error.status === 404) return [sid, null];
            throw error;
          }
        }));
        const canReuseHistory = summary && Number(summary.selected_shop_id) === shopAtStart && historyLoadedShopId === shopAtStart && Array.isArray(summary.history);
        const historyPromise = canReuseHistory ? Promise.resolve(null) : getJson(`/api/data/${shopAtStart}`);
        const controlStatePromise = getJson(`/api/control/state/${shopAtStart}`);
        const commandsPromise = getJson('/api/control/commands');
        const [response, latestPairs, historyRows, fanState, commandResponse] = await Promise.all([
          statusPromise, latestPromise, historyPromise, controlStatePromise, commandsPromise, healthPromise
        ]);
        if (shopAtStart !== currentShopId) {
          refreshAgain = true;
          continue;
        }
        const latestByShop = Object.fromEntries(latestPairs);
        response.shops = (response.shops || []).map((shop) => ({ ...shop, latest_reading: latestByShop[Number(shop.shop_id)] || null }));
        response.fan_state = fanState;
        let chartHistory;
        if (Array.isArray(historyRows)) {
          chartHistory = historyRows.slice(0, 120).reverse();
          historyLoadedShopId = shopAtStart;
        } else if (canReuseHistory && summary && Array.isArray(summary.history)) {
          chartHistory = summary.history.slice();
        } else {
          chartHistory = [];
        }
        const newestSelectedReading = latestByShop[shopAtStart];
        if (newestSelectedReading) {
          const matchIndex = chartHistory.findIndex((row) => Number(row.id) === Number(newestSelectedReading.id));
          if (matchIndex >= 0) chartHistory[matchIndex] = newestSelectedReading;
          else {
            chartHistory.push(newestSelectedReading);
            chartHistory.sort((left, right) => Number(left.id || 0) - Number(right.id || 0));
          }
        }
        response.history = chartHistory.slice(-120);
        response.commands = commandResponse && Array.isArray(commandResponse.commands)
          ? commandResponse.commands.filter((command) => Number(command.shop_id) === shopAtStart).slice(0, 20)
          : [];
        summary = response;
        $('globalError').hidden = true;
        $('lastRefresh').textContent = `Updated ${formatClock(response.generated_at)}`;
        renderDashboard();
      } catch (error) {
        $('globalError').hidden = false;
        $('globalError').textContent = `Dashboard data unavailable: ${error.message}. The existing backend and its data have not been modified by this view.`;
        if (!summary) renderDashboard();
      }
    } while (refreshAgain);
    isRefreshing = false;
  }

  function renderDashboard() {
    renderShopTabs();
    renderNodeStrip();
    renderMetrics();
    renderCharts();
    renderCommands();
    renderFan();
    renderObservations();
    renderCommandControls();
  }

  function renderShopTabs() {
    const shops = summary && Array.isArray(summary.shops) ? summary.shops : [];
    document.querySelectorAll('.shop-tab').forEach((button) => {
      const sid = Number(button.dataset.shop);
      const shop = shops.find((item) => Number(item.shop_id) === sid);
      button.classList.toggle('active', sid === currentShopId);
      button.setAttribute('aria-pressed', sid === currentShopId ? 'true' : 'false');
      const small = button.querySelector('small');
      const dot = button.querySelector('.status-dot');
      let state = 'Waiting for data';
      let dotClass = 'neutral';
      if (shop) {
        if (shop.node_online === false) { state = `OFFLINE · ${shop.reading_age_seconds === null ? 'no recent signal' : relativeAge(shop.reading_age_seconds)}`; dotClass = 'bad'; }
        else if (shop.node_online === true) { state = `ONLINE · ${shop.reading_age_seconds === null ? 'gateway signal' : relativeAge(shop.reading_age_seconds)}`; dotClass = 'good'; }
        else { state = 'Waiting for first signal'; dotClass = 'neutral'; }
      }
      small.textContent = state;
      dot.className = `status-dot ${dotClass}`;
    });
  }

  function renderNodeStrip() {
    const shop = selectedShop();
    const dot = $('nodeStrip').querySelector('.status-dot');
    if (!shop) {
      dot.className = 'status-dot neutral';
      $('nodeHeadline').textContent = `${SHOP_NAMES[currentShopId]} · status unavailable`;
      $('nodeDetail').textContent = 'No dashboard summary loaded';
      $('readingReceived').textContent = 'LAST RECEIVED —';
      return;
    }
    const latest = shop.latest_reading;
    if (shop.node_online === false) {
      dot.className = 'status-dot bad';
      $('nodeHeadline').textContent = 'Node OFFLINE';
      $('nodeDetail').textContent = `No telemetry packet received for at least ${summary.node_offline_timeout_seconds || 60} seconds`;
    } else if (shop.node_online === true) {
      dot.className = 'status-dot good';
      $('nodeHeadline').textContent = 'Node ONLINE';
      $('nodeDetail').textContent = shop.reading_age_seconds === null
        ? 'Recent gateway ONLINE signal; waiting for first telemetry packet'
        : `last packet ${relativeAge(shop.reading_age_seconds)} · offline timeout ${summary.node_offline_timeout_seconds || 60}s`;
    } else {
      dot.className = 'status-dot neutral';
      $('nodeHeadline').textContent = 'Node status unknown';
      $('nodeDetail').textContent = 'No telemetry packet or gateway status has been received yet';
    }
    const nodeStatus = shop.last_node_status_report;
    if (nodeStatus) {
      $('nodeDetail').textContent += ` · last gateway-reported transition: ${nodeStatus.status} (${relativeAge(Math.max(0, summary.generated_at - Number(nodeStatus.stored_at || summary.generated_at)))})`;
    }
    if (latest && Number(latest.timestamp) === 0) $('nodeDetail').textContent += ' · node clock unsynchronized';
    $('readingReceived').textContent = latest && latest.received_at ? `LAST RECEIVED ${formatClock(latest.received_at)}` : 'LAST RECEIVED —';
  }

  function renderMetrics() {
    const shop = selectedShop();
    const reading = shop && shop.latest_reading ? shop.latest_reading : null;
    const specs = [
      ['customers', (v) => formatNumber(v, 0)],
      ['current_a', (v) => v === null || v === undefined ? 'N/A' : `${formatNumber(v, 2)} A`],
      ['power_w', (v) => v === null || v === undefined ? 'N/A' : `${formatNumber(v, 2)} W`],
      ['temperature_c', (v) => v === null || v === undefined ? 'N/A' : `${formatNumber(v, 2)} °C`],
      ['humidity_pct', (v) => v === null || v === undefined ? 'N/A' : `${formatNumber(v, 2)} %`],
      ['mq135_raw_adc', (v) => formatNumber(v, 0)]
    ];
    specs.forEach(([key, formatter]) => {
      const node = document.querySelector(`[data-metric="${key}"]`);
      let value = reading ? reading[key] : null;
      if (key === 'mq135_raw_adc' && currentShopId !== 1) value = null;
      node.textContent = formatter(value);
      node.classList.toggle('na', value === null || value === undefined);
      node.title = value === null || value === undefined ? 'Unavailable; null values are not converted to zero.' : `${key}: ${value}`;
    });
    $('mqFoot').textContent = currentShopId === 1 ? 'Raw sensor count · not a calibrated concentration' : 'Not installed on this shop';
    $('mqMetric').style.opacity = currentShopId === 1 ? '1' : '.72';
    $('mqChartTitle').textContent = currentShopId === 1 ? 'MQ-135 raw ADC' : 'MQ-135 raw ADC · Shop 1 only';
  }

  function svgNumber(value) {
    return Number(Number(value).toFixed(2));
  }

  function chartTick(value) {
    return Number(value).toLocaleString(undefined, { maximumFractionDigits: Math.abs(value) >= 100 ? 0 : 2 });
  }

  function upsertChart(id, label, color, labels, values, type = 'line', fill = false, unavailable = false) {
    const host = $(id);
    const empty = host.parentElement.querySelector('.chart-empty');
    const valid = Array.isArray(values) ? values.map((value, index) => ({ value, index }))
      .filter((point) => point.value !== null && point.value !== undefined && Number.isFinite(Number(point.value))) : [];
    if (unavailable) {
      host.hidden = true;
      empty.hidden = false;
      empty.textContent = 'MQ-135 is only installed on Shop 1.';
      host.innerHTML = '';
      return;
    }
    if (!valid.length || !Array.isArray(labels) || labels.length === 0) {
      host.hidden = true;
      empty.hidden = false;
      empty.textContent = 'No history available yet';
      host.innerHTML = '';
      return;
    }

    const width = 520;
    const height = 150;
    const left = 44;
    const right = 10;
    const top = 11;
    const bottom = 25;
    const plotWidth = width - left - right;
    const plotHeight = height - top - bottom;
    let low = Math.min(...valid.map((point) => Number(point.value)));
    let high = Math.max(...valid.map((point) => Number(point.value)));
    if (type === 'bar') low = Math.min(0, low);
    if (high === low) {
      const pad = Math.max(Math.abs(high) * 0.08, 1);
      low -= type === 'bar' ? 0 : pad;
      high += pad;
    } else {
      const pad = (high - low) * 0.08;
      if (type !== 'bar') { low -= pad; high += pad; }
      else high += pad;
    }
    const xAt = (index) => labels.length < 2 ? left + plotWidth / 2 : left + (index / (labels.length - 1)) * plotWidth;
    const yAt = (value) => top + ((high - Number(value)) / (high - low)) * plotHeight;
    const axis = [];
    for (let i = 0; i <= 4; i += 1) {
      const y = top + (plotHeight * i / 4);
      const tick = high - ((high - low) * i / 4);
      axis.push(`<line x1="${left}" y1="${svgNumber(y)}" x2="${width - right}" y2="${svgNumber(y)}" stroke="#E8EDE8" stroke-width="1"/>`);
      axis.push(`<text x="${left - 7}" y="${svgNumber(y + 3)}" text-anchor="end" fill="#8B95A1" font-family="IBM Plex Mono, monospace" font-size="9">${escapeHtml(chartTick(tick))}</text>`);
    }
    const tickIndexes = [...new Set([0, Math.round((labels.length - 1) / 4), Math.round((labels.length - 1) / 2), Math.round(3 * (labels.length - 1) / 4), labels.length - 1])];
    const xTicks = tickIndexes.map((index) => {
      const x = xAt(index);
      return `<text x="${svgNumber(x)}" y="${height - 7}" text-anchor="${index === 0 ? 'start' : index === labels.length - 1 ? 'end' : 'middle'}" fill="#8B95A1" font-family="IBM Plex Mono, monospace" font-size="9">${escapeHtml(labels[index] || '—')}</text>`;
    }).join('');

    let marks = '';
    if (type === 'bar') {
      const step = plotWidth / Math.max(labels.length, 1);
      const barWidth = Math.max(2, Math.min(18, step * .56));
      marks = values.map((value, index) => {
        if (value === null || value === undefined || !Number.isFinite(Number(value))) return '';
        const x = labels.length < 2 ? xAt(index) - barWidth / 2 : xAt(index) - barWidth / 2;
        const y = yAt(value);
        const zeroY = yAt(0);
        const rectY = Math.min(y, zeroY);
        const rectHeight = Math.max(1, Math.abs(zeroY - y));
        return `<rect x="${svgNumber(x)}" y="${svgNumber(rectY)}" width="${svgNumber(barWidth)}" height="${svgNumber(rectHeight)}" rx="2" fill="${color}" opacity=".9"/>`;
      }).join('');
    } else {
      const segments = [];
      let current = [];
      values.forEach((value, index) => {
        if (value === null || value === undefined || !Number.isFinite(Number(value))) {
          if (current.length) segments.push(current);
          current = [];
          return;
        }
        current.push({ x: xAt(index), y: yAt(value), index });
      });
      if (current.length) segments.push(current);
      marks = segments.map((segment) => {
        const path = segment.map((point, index) => `${index === 0 ? 'M' : 'L'} ${svgNumber(point.x)} ${svgNumber(point.y)}`).join(' ');
        const dots = segment.length <= 24 ? segment.map((point) => `<circle cx="${svgNumber(point.x)}" cy="${svgNumber(point.y)}" r="2.2" fill="${color}" stroke="#FFFFFF" stroke-width="1"/>`).join('') : '';
        return `<path d="${path}" fill="none" stroke="${color}" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>${dots}`;
      }).join('');
    }
    host.innerHTML = `<svg viewBox="0 0 ${width} ${height}" preserveAspectRatio="none" role="img" aria-label="${escapeHtml(label)} chart"><title>${escapeHtml(label)}</title>${axis.join('')}${marks}${xTicks}</svg>`;
    host.hidden = false;
    empty.hidden = true;
  }

  function renderCharts() {
    const shop = selectedShop();
    const isCurrentSummary = summary && Number(summary.selected_shop_id) === currentShopId;
    const history = isCurrentSummary && Array.isArray(summary.history) ? summary.history : [];
    const labels = history.map((row) => row.received_at ? formatTime(row.received_at, { hour: '2-digit', minute: '2-digit' }) : '—');
    upsertChart('powerChart', 'Power (W)', COLORS.teal, labels, history.map((row) => row.power_w));
    upsertChart('temperatureChart', 'Temperature (°C)', COLORS.blueSoft, labels, history.map((row) => row.temperature_c), 'line', false);
    upsertChart('customersChart', 'Customers', COLORS.blueSoft, labels, history.map((row) => row.customers), 'bar', false);
    upsertChart('mqChart', 'MQ-135 raw ADC', COLORS.teal, labels, history.map((row) => row.mq135_raw_adc), 'line', false, currentShopId !== 1);
  }

  function resolveFanState(shop) {
    if (!shop) return { level: null, source: 'Waiting for backend state', sourceType: 'unknown', at: null, pending: false, pendingCommand: null };
    const reading = shop.latest_reading;
    const state = summary && Number(summary.selected_shop_id) === currentShopId ? (summary.fan_state || {}) : {};
    const telemetryLevel = reading && isValidLevel(reading.fan_level) ? Number(reading.fan_level) : null;
    const telemetryAt = reading && reading.received_at ? Number(reading.received_at) : null;
    const controlLevel = isValidLevel(state.last_confirmed_fan_level) ? Number(state.last_confirmed_fan_level) : null;
    const controlAt = state.last_confirmed_at === null || state.last_confirmed_at === undefined ? null : Number(state.last_confirmed_at);
    let result = { level: null, source: 'Unknown / not reported', sourceType: 'unknown', at: null };
    // Compare backend receipt times. The freshest valid node telemetry may confirm
    // a level after an earlier command result; creation/request never changes rotor state.
    if (telemetryLevel !== null && (controlLevel === null || (telemetryAt || 0) >= (controlAt || 0))) {
      result = { level: telemetryLevel, source: 'Telemetry-reported applied level', sourceType: 'telemetry', at: telemetryAt };
    } else if (controlLevel !== null) {
      result = { level: controlLevel, source: 'Backend-confirmed command result', sourceType: 'command', at: controlAt };
    }
    const commands = summary && Number(summary.selected_shop_id) === currentShopId && Array.isArray(summary.commands) ? summary.commands : [];
    const pendingCommand = commands.find((command) => PENDING_STATUSES.has(String(command.status || '').toUpperCase())) || null;
    return { ...result, pending: Boolean(pendingCommand), pendingCommand };
  }

  function renderFan() {
    const shop = selectedShop();
    const live = resolveFanState(shop);
    const showingLevel = previewActive ? previewLevel : live.level;
    const visual = $('fanVisual');
    if (showingLevel === null || !isValidLevel(showingLevel)) {
      visual.dataset.level = 'unknown';
      visual.setAttribute('aria-label', 'Fan level unknown or not reported; rotor is stationary');
      $('fanLevelNumber').textContent = '—';
      $('fanLevelWord').textContent = 'UNKNOWN';
    } else {
      visual.dataset.level = String(showingLevel);
      visual.setAttribute('aria-label', `Fan level ${showingLevel}, ${FAN_LABELS[showingLevel]}${previewActive ? ', demo preview only' : ''}`);
      $('fanLevelNumber').textContent = String(showingLevel);
      $('fanLevelWord').textContent = FAN_LABELS[showingLevel];
    }

    $('demoBanner').hidden = !previewActive;
    $('previewControls').hidden = !previewActive;
    $('openPreview').hidden = previewActive;
    $('liveControls').hidden = previewActive;
    $('demoBanner').setAttribute('aria-live', 'polite');
    if (previewActive) {
      $('fanStateLabel').textContent = `Demo preview · ${FAN_LABELS[previewLevel]}`;
      $('fanStateSource').textContent = previewRunning ? 'Preview sequence is running locally; no live state is changed.' : 'Local animation only. Select a level or run the three-state preview.';
    } else if (live.level !== null) {
      $('fanStateLabel').textContent = `${live.level} — ${FAN_LABELS[live.level]}`;
      const timeCopy = live.at ? ` · received ${relativeAge(Math.max(0, (summary?.generated_at || Math.floor(Date.now() / 1000)) - live.at))}` : '';
      $('fanStateSource').textContent = live.pending ? `A command is pending; holding the last confirmed level. Current source: ${live.source.toLowerCase()}${timeCopy}.` : `${live.source}${timeCopy}. PWM level only; no tachometer/RPM feedback is available.`;
    } else {
      $('fanStateLabel').textContent = 'Unknown / not reported';
      $('fanStateSource').textContent = live.pending ? 'Command pending; no applied level has been confirmed yet.' : 'No valid applied level has been reported. Unknown is not the same as OFF.';
    }
  }

  function renderCommands() {
    const tbody = $('commandRows');
    const commands = summary && Number(summary.selected_shop_id) === currentShopId && Array.isArray(summary.commands) ? summary.commands : [];
    $('commandCount').textContent = `${commands.length} command${commands.length === 1 ? '' : 's'}`;
    if (!commands.length) {
      tbody.innerHTML = '<tr><td colspan="4" class="empty-cell">No commands recorded for this shop.</td></tr>';
      return;
    }
    tbody.innerHTML = commands.slice(0, 10).map((command) => {
      const rawStatus = String(command.status || 'UNKNOWN').toUpperCase();
      const status = STATUS_COPY[rawStatus] || { label: rawStatus, kind: '' };
      const level = isValidLevel(command.fan_level) ? `${command.fan_level} · ${FAN_LABELS[command.fan_level]}` : 'Unknown';
      const created = formatTime(command.created_at || command.issued_at, { month: 'short', day: '2-digit', hour: '2-digit', minute: '2-digit' });
      return `<tr>
        <td><span class="command-id">${escapeHtml(command.command_id || '—')}</span><span class="command-type">${escapeHtml(command.command_type || 'SET_FAN_LEVEL')}</span></td>
        <td><span class="level-pill">${escapeHtml(level)}</span></td>
        <td><span class="command-status ${status.kind}" title="${escapeHtml(status.detail || status.label)}">${escapeHtml(status.label)}</span></td>
        <td>${escapeHtml(created)}</td>
      </tr>`;
    }).join('');
  }

  function renderCommandControls() {
    const shop = selectedShop();
    const summaryCurrent = summary && Number(summary.selected_shop_id) === currentShopId;
    const commands = summaryCurrent && Array.isArray(summary.commands) ? summary.commands : [];
    const pending = commands.find((command) => PENDING_STATUSES.has(String(command.status || '').toUpperCase())) || null;
    let awaitingForShop = awaitingCommand && awaitingCommand.shopId === currentShopId ? awaitingCommand : null;
    if (awaitingForShop) {
      const tracked = commands.find((command) => command.command_id === awaitingForShop.id);
      const trackedStatus = tracked ? String(tracked.status || '').toUpperCase() : '';
      if (tracked && ['EXECUTED', 'FAILED', 'TIMEOUT'].includes(trackedStatus)) {
        awaitingCommand = null;
        awaitingForShop = null;
      }
    }
    const awaiting = Boolean(awaitingForShop && !commands.some((command) => command.command_id === awaitingForShop.id && ['EXECUTED', 'FAILED', 'TIMEOUT'].includes(String(command.status || '').toUpperCase())));
    const blocked = submittingCommand || Boolean(pending) || awaiting || previewActive || apiHealthy !== true || !summaryCurrent;
    $('sendCommand').disabled = blocked;
    $('liveFanLevel').disabled = blocked;
    $('pendingWarning').hidden = !pending && !awaiting;
    if (pending) $('pendingWarning').textContent = `Command ${pending.command_id} is ${String(pending.status).toLowerCase()}. Wait for its result before sending another command.`;
    else if (awaitingForShop) $('pendingWarning').textContent = `Command ${awaitingForShop.id} is awaiting a fresh lifecycle read. No duplicate command will be sent.`;
    $('commandFeedback').textContent = commandFeedback.text;
    $('commandFeedback').className = `request-feedback ${commandFeedback.kind}`;
    if (apiHealthy === false && !commandFeedback.text) $('commandFeedback').textContent = 'Backend health could not be confirmed.';
  }

  function renderObservations() {
    const shop = selectedShop();
    const rows = [];
    if (!shop) {
      rows.push({ kind: 'neutral', title: 'Waiting for data', body: 'Dashboard data has not been loaded from the backend.' });
    } else {
      const reading = shop.latest_reading;
      if (shop.data_state === 'RECENT') {
        rows.push({ kind: 'good', title: 'Recent telemetry stored', body: `The latest backend-received reading is ${relativeAge(shop.reading_age_seconds)}. This indicates data freshness, not verified radio health.` });
      } else if (shop.data_state === 'STALE') {
        if (shop.node_online === false) {
          rows.push({ kind: 'warn', title: 'Node offline by packet timeout', body: `No packet has reached the backend for ${relativeAge(shop.reading_age_seconds)}; the configured timeout is ${summary.node_offline_timeout_seconds || 60} seconds.` });
        } else {
          rows.push({ kind: 'warn', title: 'Telemetry is stale but node is still online', body: `The last packet arrived ${relativeAge(shop.reading_age_seconds)} ago. The node becomes OFFLINE at ${summary.node_offline_timeout_seconds || 60} seconds without a packet.` });
        }
      } else {
        rows.push({ kind: shop.node_online === false ? 'warn' : 'neutral', title: shop.node_online === false ? 'Node offline' : 'No readings received yet', body: shop.node_online === false ? `No telemetry or gateway ONLINE signal has been received within the ${summary.node_offline_timeout_seconds || 60}-second timeout.` : 'Waiting for the first stored telemetry packet from this shop.' });
      }
      if (reading && Number(reading.timestamp) === 0) {
        rows.push({ kind: 'warn', title: 'Node clock unsynchronized', body: 'This packet has timestamp=0. Recency is shown using received_at, the backend receipt time.' });
      }
      if (reading) {
        const nullFields = ['current_a', 'power_w', 'temperature_c', 'humidity_pct'].filter((key) => reading[key] === null || reading[key] === undefined);
        if (currentShopId === 1 && (reading.mq135_raw_adc === null || reading.mq135_raw_adc === undefined)) nullFields.push('mq135_raw_adc');
        if (nullFields.length) rows.push({ kind: 'warn', title: 'Sensor values unavailable', body: `${nullFields.join(', ')} is null or unavailable in the latest packet; the dashboard does not substitute zero.` });
      }
      if (currentShopId !== 1) rows.push({ kind: 'neutral', title: 'MQ-135 not installed here', body: 'Raw ADC data is specified for Shop 1 only and is not displayed for this shop.' });
      const fan = resolveFanState(shop);
      if (fan.level === null) rows.push({ kind: 'neutral', title: 'Fan applied level unknown', body: 'No confirmed control result or valid telemetry fan_level is available. The visualization remains stationary.' });
      else rows.push({ kind: 'neutral', title: `Fan level ${fan.level} · ${FAN_LABELS[fan.level]}`, body: `${fan.source}. This is a software-applied level, not measured RPM or proof of physical rotation.` });
      if (shop.last_node_status_report) {
        const report = shop.last_node_status_report;
        rows.push({ kind: 'neutral', title: `Last gateway-reported transition: ${report.status}`, body: `The report was stored ${relativeAge(Math.max(0, summary.generated_at - Number(report.stored_at || summary.generated_at)))}. This is the last report received, not continuous physical verification.` });
      }
    }
    $('observations').innerHTML = rows.map((row) => `<div class="observation ${row.kind}"><span class="observation-mark">${row.kind === 'good' ? '✓' : row.kind === 'warn' ? '!' : 'i'}</span><div><strong>${escapeHtml(row.title)}</strong><p>${escapeHtml(row.body)}</p></div></div>`).join('');
  }

  function stopPreviewSequence() {
    if (previewTimer !== null) window.clearInterval(previewTimer);
    previewTimer = null;
    previewRunning = false;
    $('runPreview').textContent = 'Run 3-state preview';
  }

  function openPreview() {
    stopPreviewSequence();
    previewActive = true;
    previewLevel = Number($('previewFanLevel').value) || 0;
    renderFan();
    renderCommandControls();
  }

  function closePreview() {
    stopPreviewSequence();
    previewActive = false;
    previewLevel = 0;
    // Clear the local preview and show unknown until a fresh backend read arrives.
    summary = null;
    historyLoadedShopId = null;
    renderFan();
    renderCommandControls();
    // Re-read backend truth before the live fan state is displayed again.
    $('lastRefresh').textContent = 'Refreshing live state…';
    refreshDashboard();
  }

  function applyPreviewLevel() {
    stopPreviewSequence();
    const level = Number($('previewFanLevel').value);
    if (!isValidLevel(level)) return;
    previewLevel = level;
    renderFan();
  }

  function runPreviewSequence() {
    if (previewRunning) {
      stopPreviewSequence();
      renderFan();
      return;
    }
    previewActive = true;
    previewLevel = 0;
    $('previewFanLevel').value = '0';
    previewRunning = true;
    $('runPreview').textContent = 'Stop preview';
    renderFan();
    const sequence = [0, 1, 2];
    let idx = 0;
    previewTimer = window.setInterval(() => {
      idx = (idx + 1) % sequence.length;
      previewLevel = sequence[idx];
      $('previewFanLevel').value = String(previewLevel);
      renderFan();
    }, 1100);
  }

  async function submitFanCommand(event) {
    event.preventDefault();
    if (previewActive || submittingCommand) return;
    const level = Number($('liveFanLevel').value);
    if (!Number.isInteger(level) || !isValidLevel(level)) {
      commandFeedback = { text: 'Choose a fan level from 0 through 2.', kind: 'error' };
      renderCommandControls();
      return;
    }
    const commands = summary && Number(summary.selected_shop_id) === currentShopId && Array.isArray(summary.commands) ? summary.commands : [];
    const pending = commands.find((command) => PENDING_STATUSES.has(String(command.status || '').toUpperCase()));
    if (pending) {
      commandFeedback = { text: `Command ${pending.command_id} is still pending.`, kind: 'error' };
      renderCommandControls();
      return;
    }
    if (apiHealthy === false) {
      commandFeedback = { text: 'The backend health endpoint is unavailable. No command was sent.', kind: 'error' };
      renderCommandControls();
      return;
    }
    submittingCommand = true;
    commandFeedback = { text: 'Creating command… the fan level will not change until a result or valid telemetry confirms it.', kind: '' };
    renderCommandControls();
    try {
      const created = await getJson('/api/control/commands', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ shop_id: currentShopId, fan_level: level, command_type: 'SET_FAN_LEVEL' })
      });
      awaitingCommand = { id: created.command_id, shopId: currentShopId };
      commandFeedback = { text: `Command ${created.command_id} created · status ${created.status}. Creation is not execution confirmation.`, kind: 'success' };
      $('lastRefresh').textContent = 'Updating command state…';
    } catch (error) {
      commandFeedback = { text: `Command was not confirmed as created: ${error.message}`, kind: 'error' };
    } finally {
      // Keep controls locked until the follow-up state/history read arrives,
      // preventing a fast second click between creation and pending-state refresh.
      await refreshDashboard();
      submittingCommand = false;
      renderCommandControls();
    }
  }

  function updateClock() {
    $('clock').textContent = new Date().toLocaleString(undefined, { weekday: 'short', month: 'short', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit' });
  }

  function bindEvents() {
    document.querySelectorAll('.shop-tab').forEach((button) => button.addEventListener('click', () => {
      const nextId = Number(button.dataset.shop);
      if (!SHOP_IDS.includes(nextId) || nextId === currentShopId) return;
      currentShopId = nextId;
      $('lastRefresh').textContent = 'Refreshing selected shop…';
      renderShopTabs();
      refreshDashboard();
    }));
    document.querySelectorAll('.nav-link').forEach((link) => link.addEventListener('click', () => {
      document.querySelectorAll('.nav-link').forEach((item) => item.classList.toggle('active', item === link));
    }));
    $('fanCommandForm').addEventListener('submit', submitFanCommand);
    $('openPreview').addEventListener('click', openPreview);
    $('closePreview').addEventListener('click', closePreview);
    $('applyPreviewLevel').addEventListener('click', applyPreviewLevel);
    $('previewFanLevel').addEventListener('change', applyPreviewLevel);
    $('runPreview').addEventListener('click', runPreviewSequence);
    window.addEventListener('beforeunload', stopPreviewSequence);
  }

  bindEvents();
  updateClock();
  window.setInterval(updateClock, 1000);
  refreshDashboard();
  window.setInterval(refreshDashboard, REFRESH_MS);
})();
