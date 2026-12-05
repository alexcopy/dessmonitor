/* controls.js — observed inverter output-mode diagnostics */
(function () {
    'use strict';

    var requestVersion = 0;
    var charts = {};
    var allObservations = [];
    var apiTransitions = [];
    var summary24h = {};
    var currentDays = 1; // fixture hosts without a 72h selector retain legacy 24h default
    var displayedDays = 0;
    var REFRESH_MS = 60 * 1000;
    // Sparse persisted samples are NOT a DESS poll-success timeline.
    // Allow ordinary 5/15-minute checkpoints plus scheduling jitter.
    var GAP_MS = 20 * 60 * 1000;
    var loading = false;
    var hasData = false;
    var activeController = null;
    var pendingRangeLoad = false;
    var winterController = null;
    var winterLoading = false;

    function fmtDT(value) {
        if (value == null) return '—';
        return new Date(value).toLocaleString('en-GB', { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' });
    }
    function fmtDTFull(value) {
        if (value == null) return '—';
        return new Date(value).toLocaleString('en-GB', { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit', second: '2-digit' });
    }
    function fmtValue(value, unit, decimals) {
        if (value == null) return '—';
        var number = Number(value);
        return Number.isFinite(number) ? number.toFixed(decimals == null ? 1 : decimals) + ' ' + unit : '—';
    }
    function fmtDuration(seconds) {
        if (seconds == null) return '—';
        var minutes = Math.round(Number(seconds) / 60);
        if (minutes < 1) return '<1 min';
        if (minutes < 60) return minutes + ' min';
        var hours = Math.floor(minutes / 60), remainder = minutes % 60;
        return hours + ' h' + (remainder ? ' ' + remainder + ' min' : '');
    }
    function fmtSignificantDuration(ms) {
        if (ms <= 0) return '<1 min';
        var minutes = Math.round(ms / 60000);
        if (minutes < 60) return minutes + ' min';
        var hours = Math.floor(minutes / 60), remainder = minutes % 60;
        return hours + ' h' + (remainder ? ' ' + remainder + ' min' : '');
    }

    var SOURCE_LABEL = { solar_only: 'Solar only', solar_priority: 'Solar priority', solar_and_mains: 'Solar + mains' };
    var SOURCE_COLOR = { solar_only: '#26a69a', solar_priority: '#ffca28', solar_and_mains: '#42a5f5' };

    function setText(id, value) {
        var element = document.getElementById(id);
        if (element) element.textContent = value == null ? '—' : value;
    }
    function sortedRows(rows) {
        return rows.slice().sort(function (a, b) { return Date.parse(a.time) - Date.parse(b.time); });
    }
    function rowsForDays(rows, days) {
        var cutoff = Date.now() - days * 24 * 60 * 60 * 1000;
        return sortedRows(rows).filter(function (row) { return Date.parse(row.time) >= cutoff; });
    }
    function detectTelemetryGaps(rows) {
        var gaps = [], previous = null;
        sortedRows(rows).forEach(function (row) {
            var end = Date.parse(row.time);
            if (previous && chargeStory.isPlotGap(previous.row, row)) {
                gaps.push({start: previous.time, end: row.time, startMs: previous.end, endMs: end,
                    durationMs: end - previous.end});
            }
            previous = {time: row.time, end: end, row: row};
        });
        return gaps;
    }
    function exactGapTime(value) { return new Date(value).toISOString(); }
    function formatGapDuration(milliseconds) {
        var seconds = Math.max(0, Math.round(milliseconds / 1000));
        var hours = Math.floor(seconds / 3600), minutes = Math.floor((seconds % 3600) / 60), rest = seconds % 60;
        return (hours ? hours + ' h ' : '') + (minutes ? minutes + ' min ' : '') + rest + ' s';
    }
    function renderTelemetryGapSummary(gaps) {
        var summary = document.getElementById('telemetryGapSummary');
        var details = document.getElementById('telemetryGapDetails');
        var list = document.getElementById('telemetryGapList');
        if (summary) summary.textContent = gaps.length
            ? 'No stored measurements · ' + gaps.length + ' interval' + (gaps.length === 1 ? '' : 's') +
                ' beyond the display tolerance (20 min active/unknown; 60 min idle-like). Connection status unknown.'
            : 'No long gaps between saved measurements in the selected period.';
        if (details) details.hidden = !gaps.length;
        if (!list) return;
        list.replaceChildren();
        gaps.forEach(function (gap, index) {
            var item = document.createElement('li');
            item.id = 'telemetry-gap-' + gap.startMs + '-' + index;
            item.textContent = 'No saved samples · ' + exactGapTime(gap.start) + ' → ' + exactGapTime(gap.end) +
                ' · ' + formatGapDuration(gap.durationMs) + ' · Connection status unknown';
            list.appendChild(item);
        });
    }

    var telemetryGapPlugin = {
        id: 'telemetryGaps',
        beforeDatasetsDraw: function (chart, _args, options) {
            var gaps = options && Array.isArray(options.gaps) ? options.gaps : [];
            if (!gaps.length || !chart.chartArea || !chart.scales || !chart.scales.x) return;
            var ctx = chart.ctx, area = chart.chartArea, x = chart.scales.x;
            ctx.save();
            gaps.forEach(function (gap) {
                var left = Math.max(area.left, x.getPixelForValue(gap.startMs));
                var right = Math.min(area.right, x.getPixelForValue(gap.endMs));
                if (right < area.left || left > area.right) return;
                ctx.fillStyle = 'rgba(239, 83, 80, 0.10)';
                ctx.fillRect(left, area.top, Math.max(1, right - left), area.bottom - area.top);
                ctx.strokeStyle = 'rgba(239, 83, 80, 0.75)';
                ctx.setLineDash([3, 3]);
                ctx.beginPath(); ctx.moveTo(left, area.top); ctx.lineTo(left, area.bottom);
                ctx.moveTo(right, area.top); ctx.lineTo(right, area.bottom); ctx.stroke();
                ctx.setLineDash([]);
                ctx.fillStyle = '#ff8a80';
                ctx.font = '10px sans-serif';
                ctx.fillText('No saved samples', Math.min(Math.max(left + 3, area.left + 2), area.right - 100), area.top + 12);
            });
            ctx.restore();
        }
    };

    /* Historical significant events compare against the last recorded event. */
    function buildSignificantEvents(rows, days) {
        var events = [], prev = null;
        rowsForDays(rows, days).forEach(function (row) {
            var soc = typeof row.battery_soc === 'number' && Number.isFinite(row.battery_soc)
                ? Math.round(row.battery_soc) : null;
            var batTenths = typeof row.battery_voltage === 'number' && Number.isFinite(row.battery_voltage)
                ? Math.round(row.battery_voltage * 10) : null;
            var src = row.charger_priority || '—', mode = row.working_mode || '—';
            var priority = row.output_priority_raw || '—';
            var chargeA = typeof row.battery_current_chg === 'number' && Number.isFinite(row.battery_current_chg)
                ? row.battery_current_chg : null;
            var charging = chargeA === null ? null : chargeA > 0.5; // display event only
            var changed = !prev || src !== prev.src || mode !== prev.mode || priority !== prev.priority ||
                (charging !== null && prev.charging !== null && charging !== prev.charging) ||
                (soc !== null && prev.soc !== null && Math.abs(soc - prev.soc) >= 5) ||
                (batTenths !== null && prev.batTenths !== null && Math.abs(batTenths - prev.batTenths) >= 3);
            if (!changed) return;
            if (prev && events.length) {
                events[events.length - 1].duration = Date.parse(row.time) - Date.parse(events[events.length - 1].time);
            }
            events.push({ time: row.time, duration: null, src: src, mode: mode,
                soc: soc, batV: batTenths === null ? null : batTenths / 10,
                pvW: row.pv_power_w, outW: row.output_power_w, priority: priority, chargeA: chargeA });
            prev = { src: src, mode: mode, priority: priority, soc: soc, batTenths: batTenths, charging: charging };
        });
        return events.reverse();
    }

    /* Fallback for cached/older API responses. SOC and voltage never create events. */
    function buildObservedTransitions(rows, days) {
        var filtered = rowsForDays(rows, days), transitions = [], previousMode = null, previousIndex = null;
        filtered.forEach(function (row, index) {
            var mode = row.working_mode;
            if (mode == null || String(mode).trim() === '') {
                previousMode = null; previousIndex = null; return;
            }
            mode = String(mode);
            if (previousMode !== null && mode !== previousMode && previousIndex !== null) {
                transitions.push({
                    observed_at: row.time, from_mode: previousMode, to_mode: mode,
                    battery_voltage: row.battery_voltage, battery_soc: row.battery_soc,
                    battery_current_chg: row.battery_current_chg, battery_current_dis: row.battery_current_dis,
                    pv_power_w: row.pv_power_w, output_power_w: row.output_power_w,
                    ac_input_voltage: row.ac_input_voltage, output_voltage: row.output_voltage,
                    charger_priority: row.charger_priority, output_priority_raw: row.output_priority_raw,
                    mains_status: row.mains_status, observed_dwell: null, _index: index
                });
            }
            previousMode = mode; previousIndex = index;
        });
        transitions.forEach(function (transition, index) {
            var next = transitions[index + 1];
            if (!next) return;
            var continuous = true;
            for (var rowIndex = transition._index; rowIndex < next._index; rowIndex++) {
                if (Date.parse(filtered[rowIndex + 1].time) - Date.parse(filtered[rowIndex].time) > GAP_MS) {
                    continuous = false; break;
                }
            }
            if (continuous) transition.observed_dwell = (Date.parse(next.observed_at) - Date.parse(transition.observed_at)) / 1000;
        });
        transitions.forEach(function (transition) { delete transition._index; });
        return transitions.reverse();
    }
    function transitionsForDays(days) {
        var cutoff = Date.now() - days * 24 * 60 * 60 * 1000;
        var transitions = apiTransitions.length ? apiTransitions : buildObservedTransitions(allObservations, days);
        return transitions.filter(function (transition) { return Date.parse(transition.observed_at) >= cutoff; });
    }

    function renderSummary(observations, summary) {
        var sorted = sortedRows(observations);
        var ids = ['kpi-source', 'kpi-mode', 'kpi-mode-changes', 'kpi-line-invert', 'kpi-invert-line',
            'kpi-source-changes', 'kpi-shortest-dwell', 'kpi-median-dwell', 'kpi-soc', 'kpi-batv'];
        if (!sorted.length) {
            ids.forEach(function (id) { setText(id, '—'); });
            setText('sourceChangesCount', 'No observations available');
            return;
        }
        var last = sorted[sorted.length - 1]; summary = summary || {};
        setText('kpi-source', SOURCE_LABEL[last.charger_priority] || last.charger_priority || '—');
        setText('kpi-mode', last.working_mode || '—');
        setText('kpi-mode-changes', summary.output_mode_changes == null ? 0 : summary.output_mode_changes);
        setText('kpi-line-invert', summary.line_to_invert == null ? 0 : summary.line_to_invert);
        setText('kpi-invert-line', summary.invert_to_line == null ? 0 : summary.invert_to_line);
        setText('kpi-source-changes', summary.charger_source_changes == null ? 0 : summary.charger_source_changes);
        setText('kpi-shortest-dwell', fmtDuration(summary.shortest_observed_dwell));
        setText('kpi-median-dwell', fmtDuration(summary.median_observed_dwell));
        setText('kpi-soc', last.battery_soc == null ? '—' : Math.round(last.battery_soc) + '%');
        setText('kpi-batv', fmtValue(last.battery_voltage, 'V', 1));
        var sourceElement = document.getElementById('kpi-source');
        if (sourceElement) sourceElement.style.color = SOURCE_COLOR[last.charger_priority] || '';
        var modeElement = document.getElementById('kpi-mode');
        if (modeElement) modeElement.style.color = last.working_mode === 'Invert Mode' ? 'var(--amber)' : '';
        setText('sourceChangesCount', (summary.output_mode_changes == null ? 0 : summary.output_mode_changes) +
            ' output-mode changes · ' + (summary.charger_source_changes == null ? 0 : summary.charger_source_changes) +
            ' charger-source changes in 24h');
    }

    function td_(row, text, cls) {
        var cell = document.createElement('td');
        if (cls) cell.className = cls;
        cell.textContent = text == null ? '—' : text;
        row.appendChild(cell);
        return cell;
    }
    function renderSignificantEvents(events) {
        var body = document.getElementById('significantEventsBody');
        if (!body) return;
        body.replaceChildren();
        setText('significant-events-count', events.length + ' event' + (events.length !== 1 ? 's' : ''));
        if (!events.length) {
            var empty = document.createElement('tr'), cell = document.createElement('td');
            cell.colSpan = 10;
            cell.className = 'dm-mono';
            cell.style.textAlign = 'center';
            cell.style.color = 'var(--text-dim)';
            cell.textContent = 'No significant changes in this period.';
            empty.appendChild(cell);
            body.appendChild(empty);
            return;
        }
        var fragment = document.createDocumentFragment();
        events.forEach(function (event) {
            var row = document.createElement('tr');
            td_(row, fmtDT(event.time), 'dm-mono');
            var sourceCell = document.createElement('td'), badge = document.createElement('span');
            badge.className = 'dm-ev-badge';
            badge.style.color = SOURCE_COLOR[event.src] || 'var(--text)';
            badge.textContent = SOURCE_LABEL[event.src] || event.src;
            sourceCell.appendChild(badge);
            row.appendChild(sourceCell);
            td_(row, event.mode, 'dm-mono');
            var socCell = td_(row, event.soc === null ? '—' : event.soc + '%', 'dm-mono');
            if (event.soc !== null) socCell.style.color = event.soc >= 80 ? 'var(--green)' : event.soc >= 40 ? 'var(--amber)' : 'var(--red)';
            td_(row, event.batV === null ? '—' : event.batV.toFixed(1) + ' V', 'dm-mono');
            td_(row, typeof event.pvW === 'number' && Number.isFinite(event.pvW) ? Math.round(event.pvW) + ' W' : '—', 'dm-mono');
            td_(row, event.duration === null ? '…' : fmtSignificantDuration(event.duration), 'dm-mono');
            td_(row, event.priority === '—' ? 'Unreported' : event.priority, 'dm-mono');
            td_(row, fmtValue(event.outW, 'W', 0), 'dm-mono');
            td_(row, fmtValue(event.chargeA, 'A', 1), 'dm-mono');
            fragment.appendChild(row);
        });
        body.appendChild(fragment);
    }
    function renderTransitions(transitions) {
        var body = document.getElementById('eventsBody');
        if (!body) return;
        body.replaceChildren();
        transitions = transitions.slice().sort(function (a, b) {
            return Date.parse(b.observed_at) - Date.parse(a.observed_at);
        });
        setText('events-count', transitions.length + ' transition' + (transitions.length === 1 ? '' : 's'));
        if (!transitions.length) {
            var empty = document.createElement('tr'), emptyCell = document.createElement('td');
            emptyCell.colSpan = 10;
            emptyCell.className = 'dm-mono';
            emptyCell.style.color = 'var(--text-dim)'; emptyCell.style.textAlign = 'center';
            emptyCell.textContent = 'No observed output-mode transitions in this period.';
            empty.appendChild(emptyCell);
            body.appendChild(empty);
            return;
        }
        var fragment = document.createDocumentFragment();
        transitions.forEach(function (transition) {
            var row = document.createElement('tr');
            row.title = transition.battery_soc == null ? '' : 'Reported SOC at transition: ' + Math.round(transition.battery_soc) + '%';
            td_(row, fmtDT(transition.observed_at), 'dm-mono');
            td_(row, transition.from_mode + ' → ' + transition.to_mode, 'dm-mono');
            td_(row, fmtValue(transition.battery_voltage, 'V', 1), 'dm-mono');
            td_(row, fmtValue(transition.pv_power_w, 'W', 0), 'dm-mono');
            td_(row, fmtValue(transition.battery_current_chg, 'A', 1), 'dm-mono');
            td_(row, fmtValue(transition.battery_current_dis, 'A', 1), 'dm-mono');
            td_(row, fmtValue(transition.output_power_w, 'W', 0), 'dm-mono');
            td_(row, SOURCE_LABEL[transition.charger_priority] || transition.charger_priority || '—', 'dm-mono');
            td_(row, transition.output_priority_raw || '—', 'dm-mono');
            td_(row, fmtDuration(transition.observed_dwell), 'dm-mono');
            fragment.appendChild(row);
        });
        body.appendChild(fragment);
    }

    function updateChart(key, canvas, config) {
        if (charts[key]) {
            charts[key].data = config.data;
            charts[key].options = config.options;
            charts[key].update('none');
        } else {
            charts[key] = new Chart(canvas, config);
        }
    }
    function pointsWithGaps(rows, valueForRow, gaps) {
        var points = [], previous = null, gapEndTimes = Object.create(null);
        (gaps || []).forEach(function (gap) { gapEndTimes[gap.endMs] = gap.startMs; });
        rows.forEach(function (row) {
            var x = Date.parse(row.time);
            if (previous !== null && Object.prototype.hasOwnProperty.call(gapEndTimes, x)) {
                points.push({ x: gapEndTimes[x] + 1, y: null });
            }
            points.push({ x: x, y: valueForRow(row) });
            previous = x;
        });
        return points;
    }
    function withGaps(rows, key, gaps) {
        return pointsWithGaps(rows, function (row) { return row[key] == null ? null : row[key]; }, gaps);
    }
    var TICK_OPTS = {
        maxTicksLimit: 7,
        callback: function (value) {
            return new Date(value).toLocaleString('en-GB', { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' });
        }
    };
    function xScale(days) {
        return { type: 'linear', min: Date.now() - days * 24 * 60 * 60 * 1000, max: Date.now(), ticks: TICK_OPTS };
    }

    function renderOutputChart(rows, days, gaps) {
        var canvas = document.getElementById('outputChart');
        if (!canvas) return;
        var data = rowsForDays(rows, days), states = {};
        data.forEach(function (row) {
            if (row.working_mode != null && String(row.working_mode).trim() !== '') {
                var label = String(row.working_mode);
                if (!Object.prototype.hasOwnProperty.call(states, label)) states[label] = Object.keys(states).length;
            }
        });
        var labels = Object.keys(states);
        var modePoints = pointsWithGaps(data, function (row) {
            var mode = row.working_mode == null ? null : String(row.working_mode);
            return Object.prototype.hasOwnProperty.call(states, mode) ? states[mode] : null;
        }, gaps);
        var transitionPoints = transitionsForDays(days).map(function (transition) {
            return { x: Date.parse(transition.observed_at), y: Object.prototype.hasOwnProperty.call(states, transition.to_mode) ? states[transition.to_mode] : null };
        });
        var config = {
            type: 'line',
            data: { datasets: [
                { label: 'Battery voltage (V)', data: withGaps(data, 'battery_voltage', gaps), yAxisID: 'voltage', borderColor: '#26a69a', pointRadius: 0, borderWidth: 2, spanGaps: false, tension: 0 },
                { label: 'Output mode', data: modePoints, yAxisID: 'mode', borderColor: '#ffca28', pointRadius: 0, borderWidth: 2, spanGaps: false, stepped: true, tension: 0 },
                { label: 'Observed transition', data: transitionPoints, yAxisID: 'mode', borderColor: '#ef5350', backgroundColor: '#ef5350', pointRadius: 5, pointHoverRadius: 7, showLine: false, pointStyle: 'triangle' }
            ]},
            plugins: [telemetryGapPlugin],
            options: {
                responsive: true, maintainAspectRatio: false, animation: false, interaction: { mode: 'nearest', intersect: false },
                scales: {
                    x: xScale(days),
                    voltage: { type: 'linear', position: 'left', title: { display: true, text: 'Battery voltage (V)' } },
                    mode: { type: 'linear', position: 'right', min: -0.5, max: Math.max(0.5, labels.length - 0.5), grid: { drawOnChartArea: false }, ticks: { stepSize: 1, callback: function (value) { return labels[value] || ''; } }, title: { display: true, text: 'Output mode' } }
                },
                plugins: { telemetryGaps: {gaps: gaps}, tooltip: { callbacks: {
                    title: function (items) { return items.length ? fmtDTFull(items[0].raw.x) : ''; },
                    label: function (context) {
                        if (context.dataset.label === 'Observed transition') return 'Observed transition';
                        if (context.dataset.yAxisID === 'mode') return 'Output mode: ' + (labels[context.raw.y] || '—');
                        return context.dataset.label + ': ' + fmtValue(context.raw.y, 'V', 1);
                    }
                }}}
            }
        };
        updateChart('output', canvas, config);
    }

    function renderPvChart(rows, days, gaps) {
        var canvas = document.getElementById('pvChart');
        if (!canvas) return;
        var data = rowsForDays(rows, days);
        var config = {
            type: 'line',
            data: { datasets: [{ label: 'PV power (W)', data: withGaps(data, 'pv_power_w', gaps), borderColor: '#42a5f5', backgroundColor: 'rgba(66,165,245,0.10)', pointRadius: 0, borderWidth: 2, spanGaps: false, tension: 0, fill: true }] },
            plugins: [telemetryGapPlugin],
            options: { responsive: true, maintainAspectRatio: false, animation: false, interaction: { mode: 'nearest', intersect: false }, scales: { x: xScale(days), y: { beginAtZero: true, title: { display: true, text: 'PV power (W)' } } }, plugins: { telemetryGaps: {gaps: gaps}, tooltip: { callbacks: { title: function (items) { return items.length ? fmtDTFull(items[0].raw.x) : ''; } } } } }
        };
        updateChart('pv', canvas, config);
    }

    function renderSourceChart(rows, days, gaps) {
        var canvas = document.getElementById('sourceChart');
        if (!canvas) return;
        var states = { solar_only: 0, solar_priority: 1, solar_and_mains: 2 };
        var labels = ['Solar only', 'Solar priority', 'Solar + mains'];
        var data = rowsForDays(rows, days);
        var points = pointsWithGaps(data, function (row) {
            return Object.prototype.hasOwnProperty.call(states, row.charger_priority) ? states[row.charger_priority] : null;
        }, gaps);
        var config = {
            type: 'line',
            data: { datasets: [{ label: 'Charger source', data: points, borderColor: '#ab47bc', stepped: true, pointRadius: 0, spanGaps: false }] },
            plugins: [telemetryGapPlugin],
            options: { responsive: true, maintainAspectRatio: false, animation: false, interaction: { mode: 'nearest', intersect: false }, scales: { x: xScale(days), y: { min: -0.5, max: 2.5, ticks: { stepSize: 1, callback: function (value) { return labels[value] || ''; } } } }, plugins: { telemetryGaps: {gaps: gaps}, tooltip: { callbacks: { title: function (items) { return items.length ? fmtDTFull(items[0].raw.x) : ''; }, label: function (context) { return 'Charger source: ' + (labels[context.raw.y] || '—'); } } } } }
        };
        updateChart('source', canvas, config);
    }

    /* BEGIN CHARGE_STORY_V2: compact 72h charts inside already-working controls.js */
    var chargeStory = (function () {
        'use strict';
        var GAP_LIMIT = 20 * 60 * 1000; // Keep the original event / setting continuity limit.
        // Display tolerance only; NOT the actual checkpoint interval or proof of connectivity.
        // The collector allows 15 min checkpoints in validated stable grid night.
        var IDLE_PLOT_GAP_LIMIT = 60 * 60 * 1000;
        var CHARGE_MIN_A = 0.5; // Display-only event threshold, NOT a control threshold.
        var sources = {solar_only: 0, solar_priority: 1, solar_and_mains: 2};
        var sourceLabels = ['Solar only', 'Solar priority', 'Solar + mains'];
        var priorities = ['utility', 'sbu', 'solar', 'unknown'];
        var priorityLabels = {utility:'Utility', sbu:'SBU', solar:'Solar', unknown:'Not recorded'};
        var modeLabels = {line:'Line Mode', invert:'Invert Mode', other:'Other', unknown:'Not recorded'};
        var latestLive = null;
        function ts(value) { var t = Date.parse(value); return Number.isFinite(t) ? t : NaN; }
        function sorted(rows, days, now) {
            var after = now - days * 86400000;
            return (Array.isArray(rows) ? rows : []).filter(function (row) {
                var t = ts(row.time);
                return Number.isFinite(t) && t >= after && t <= now + 60000;
            }).slice().sort(function (a,b) {return ts(a.time)-ts(b.time);});
        }
        function normalize(value) {
            return typeof value === 'string' ? value.trim().toLowerCase().replace(/[_-]/g, ' ').replace(/\s+/g, ' ') : '';
        }
        function priority(raw) {
            var v = normalize(raw);
            if (['uti','utility','utility first','grid first'].indexOf(v) >= 0) return 'utility';
            if (['sbu','solar battery utility'].indexOf(v) >= 0) return 'sbu';
            if (['sol','solar','solar first'].indexOf(v) >= 0) return 'solar';
            return 'unknown';
        }
        function charger(raw) {
            var v = normalize(raw);
            if (v === 'solar only' || v === 'only solar') return 'solar_only';
            if (v === 'solar priority' || v === 'solar first') return 'solar_priority';
            if (v === 'solar and mains' || v === 'solar + mains' || v === 'solar and utility') return 'solar_and_mains';
            return 'unknown';
        }
        function mode(raw) {
            var v = normalize(raw);
            if (v === 'line mode' || v === 'line') return 'line';
            if (v === 'invert mode' || v === 'invert' || v === 'inverter mode') return 'invert';
            return v ? 'other' : 'unknown';
        }
        function number(value) { return typeof value === 'number' && Number.isFinite(value) ? value : null; }
        function positive(value) { var n = number(value); return n !== null && n >= 0 ? n : null; }
        function value(value, unit, digits) { var n = number(value); return n === null ? '—' : n.toFixed(digits || 0) + ' ' + unit; }
        function dateTime(row) { return new Date(ts(row.time)).toLocaleString('en-GB', {day:'numeric',month:'short',hour:'2-digit',minute:'2-digit'}); }
        function set(id, message) { var el = document.getElementById(id); if (el) el.textContent = message; }
        function cell(row, content, className) { var el = document.createElement('td'); el.textContent = content == null ? '—' : String(content); if (className) el.className = className; row.appendChild(el); }
        function segments(rows, days, now, select) {
            var arr = sorted(rows, days, now), result = [];
            for (var i=0;i<arr.length-1;i++) {
                var start=ts(arr[i].time), end=ts(arr[i+1].time), key=select(arr[i]);
                if (end <= start || end-start > GAP_LIMIT || key === 'unknown') continue;
                var prev=result[result.length-1];
                if (prev && prev.key === key && prev.end === start) prev.end = end;
                else result.push({start:start,end:end,key:key});
            }
            return result;
        }
        function events(rows, days, now) {
            var arr=sorted(rows,days,now), found=[], last=null;
            arr.forEach(function (row) {
                if (!last) {last=row;return;}
                var prevSource=charger(last.charger_priority), nextSource=charger(row.charger_priority);
                var longGap=ts(row.time)-ts(last.time)>GAP_LIMIT;
                if (prevSource !== 'unknown' && nextSource !== 'unknown' && prevSource !== nextSource) {
                    var title=nextSource === 'solar_and_mains' ? 'Mains charging PERMITTED' :
                        prevSource === 'solar_and_mains' ? 'Mains charging DISABLED' : 'Charger setting changed';
                    found.push({row:row,kind:'setting',title:title+(longGap?' · after storage gap':''),
                        setting:sourceLabels[sources[nextSource]],state:nextSource,previous:prevSource});
                }
                var currentA=number(row.battery_current_chg), previousA=number(last.battery_current_chg);
                if (currentA !== null && previousA !== null &&
                        (currentA>CHARGE_MIN_A) !== (previousA>CHARGE_MIN_A)) {
                    var source=chargeOrigin(row);
                    var annotation=source==='utility'?' · likely Utility':
                        source==='solar'?' · likely Solar':' · source uncertain';
                    found.push({row:row,kind:'current',title:currentA>CHARGE_MIN_A?
                        'Battery charging OBSERVED'+annotation:'Battery charge current stopped',
                        setting:nextSource==='unknown'?'Not recorded':sourceLabels[sources[nextSource]],
                        state:nextSource,previous:prevSource});
                }
                last=row;
            });
            return found.reverse();
        }
        // Only relax the visual gap threshold for two compatible idle-like samples.
        // History has no per-row sun-times / scheduled checkpoint interval, so this
        // is a presentation heuristic, not a claim that the intervening night was healthy.
        function idlePlotSample(row) {
            var pv=positive(row.pv_power_w), voltage=number(row.battery_voltage);
            return mode(row.working_mode)==='line' && priority(row.output_priority_raw)==='utility' &&
                charger(row.charger_priority)==='solar_only' && row.battery_current_chg===0 &&
                pv!==null && pv<=PV_NEAR_ZERO_W && voltage!==null && voltage>=25.5;
        }
        function plotGapLimit(left, right) {
            return idlePlotSample(left) && idlePlotSample(right) ? IDLE_PLOT_GAP_LIMIT : GAP_LIMIT;
        }
        function isPlotGap(left, right) {
            return ts(right.time)-ts(left.time)>plotGapLimit(left,right);
        }
        function gapRange(rows) {
            var result=[];
            for (var i=1;i<rows.length;i++) {
                var a=ts(rows[i-1].time),b=ts(rows[i].time);
                if (isPlotGap(rows[i-1],rows[i])) result.push({a:a,b:b});
            }
            return result;
        }
        // The DESS API/database has ONE total battery charging current, not
        // independent grid and PV charging currents. Never split the total
        // by charger_priority alone. A source may be labelled "likely" only
        // when corroborating saved PV / grid / setting evidence is available.
        // Otherwise the current is displayed as measured but unattributed.
        var PV_NEAR_ZERO_W = 2;
        var MIN_MAINS_VOLTAGE = 80;
        function chargeOrigin(row) {
            var amps=positive(row.battery_current_chg);
            if(amps===null) return 'missing';
            if(amps===0) return 'idle';
            var cfg=charger(row.charger_priority), pv=positive(row.pv_power_w);
            if(cfg==='solar_only' && pv!==null && pv>PV_NEAR_ZERO_W) return 'solar';
            // In mixed charging mode, PV > 2 W means attribution is impossible.
            // Even with PV=0 this is an inference from contextual evidence,
            // never an independent current sensor or a verified grid charge.
            if(cfg==='solar_and_mains' && pv!==null && pv<=PV_NEAR_ZERO_W &&
                number(row.ac_input_voltage)!==null && row.ac_input_voltage>=MIN_MAINS_VOLTAGE &&
                mode(row.working_mode)==='line') return 'utility';
            return 'unknown';
        }
        function sourceCurrent(row, origin) {
            var measured=positive(row.battery_current_chg), kind=chargeOrigin(row);
            if(measured===null) return null;
            if(measured===0) return origin==='unknown'?null:0;
            if(kind===origin) return measured;
            // Solar-only excludes mains under the *reported* setting;
            // with PV=0 there is no evidence for solar charging either.
            if(origin==='utility' && kind==='solar') return 0;
            if(origin==='solar' && kind==='utility') return 0;
            return null; // no invented 0 A for ambiguous source attribution
        }
        function plot(rows, accessor) {
            var result=[],prev=null;
            rows.forEach(function (row) {
                var x=ts(row.time);
                if (prev!==null && isPlotGap(prev,row)) result.push({x:ts(prev.time)+1,y:null});
                result.push({x:x,y:accessor(row)}); prev=row;
            });
            return result;
        }
        function gapPlugin(gaps) {
            return {id:'chargeGaps',beforeDatasetsDraw:function (chart) {
                if (!chart.chartArea || !chart.scales || !chart.scales.x) return;
                var ctx=chart.ctx,area=chart.chartArea,x=chart.scales.x;
                ctx.save();
                gaps.forEach(function (gap) {
                    var left=Math.max(area.left,x.getPixelForValue(gap.a)),right=Math.min(area.right,x.getPixelForValue(gap.b));
                    if (left>=right) return;
                    ctx.fillStyle='rgba(140,155,180,.075)';ctx.fillRect(left,area.top,right-left,area.bottom-area.top);
                });
                ctx.restore();
            }};
        }
        function chartBase(days, now, gaps) {
            var xMin=now-days*86400000;
            return {responsive:true,maintainAspectRatio:false,animation:false,parsing:false,
                interaction:{mode:'nearest',intersect:false},
                scales:{x:{type:'linear',min:xMin,max:now,
                    ticks:{maxTicksLimit:6,color:'#9da9b7',callback:function (n) {return new Date(n).toLocaleString('en-GB',{day:'numeric',month:'short',hour:'2-digit',minute:'2-digit'});}},
                    grid:{color:'rgba(140,160,180,.11)'}}},
                plugins:{legend:{labels:{color:'#c3cbd5',boxWidth:15}},tooltip:{callbacks:{title:function (items) {
                    return items.length?new Date(items[0].parsed.x).toLocaleString('en-GB',{day:'numeric',month:'short',hour:'2-digit',minute:'2-digit'}):'';
                }}}}};
        }
        // Grid-charge permission is a *setting*. It must never be presented as
        // measured energy from the grid. Only shade intervals supported by
        // adjacent stored measurements with the same setting (< 20 min apart).
        function mainsPermissionPlugin(rows) {
            var allowed=[];
            for(var i=0;i+1<rows.length;i++) {
                var a=rows[i], b=rows[i+1], lo=ts(a.time),hi=ts(b.time);
                if(hi>lo && hi-lo<=GAP_LIMIT && charger(a.charger_priority)==='solar_and_mains'
                        && charger(b.charger_priority)==='solar_and_mains') allowed.push({start:lo,end:hi});
            }
            return {id:'mainsPermissionBands',beforeDatasetsDraw:function(chart){
                if(!chart.chartArea||!chart.scales||!chart.scales.x)return;
                var ctx=chart.ctx,area=chart.chartArea,x=chart.scales.x;
                ctx.save();ctx.fillStyle='rgba(255,57,185,.055)';
                allowed.forEach(function(span){
                    var left=Math.max(area.left,x.getPixelForValue(span.start));
                    var right=Math.min(area.right,x.getPixelForValue(span.end));
                    if(right>left)ctx.fillRect(left,area.top,right-left,area.bottom-area.top);
                });ctx.restore();
            }};
        }
        // Thin strokes; retain a small dot for a genuinely isolated sample.
        function quietPointRadius(context) {
            var points=context.dataset && context.dataset.data, i=context.dataIndex;
            if (!points || !Number.isInteger(i) || !points[i] || points[i].y == null) return 0;
            var left=i>0 && points[i-1] && points[i-1].y != null;
            var right=i+1<points.length && points[i+1] && points[i+1].y != null;
            return !left && !right ? 1.6 : 0;
        }
        function drawCharts(arr, days, now, changelist, telemetryGaps) {
            if (typeof Chart !== 'function') {
                set('charge-ui-status','Chart.js did not load. The event and mode tables are still available.');return;
            }
            var gaps=gapRange(arr),plugin=gapPlugin(gaps),cfg,canvas;
            var classified={utility:0,solar:0,unknown:0,missing:0,idle:0};
            arr.forEach(function(row){classified[chargeOrigin(row)]++;});
            set('charge-sources-evidence',
                'Saved samples with likely Utility: '+classified.utility+
                ' · likely Solar: '+classified.solar+
                ' · charging, source unknown: '+classified.unknown+
                ' · no charge: '+classified.idle+
                '. The inverter reports total battery charge current only. Utility and Solar traces are estimates, never verified source-specific current.');
            // 2. Battery voltage uses the EXACT same x window as charge current.
            // A hidden, correctly sourced charge dataset preserves the ability
            // to inspect the old dual-axis series but does not obscure voltage.
            canvas=document.getElementById('outputChart');
            if(canvas){
                var voltageMarkers=changelist.filter(function(ev){
                    return ev.kind==='setting'&&positive(ev.row.battery_voltage)!==null;
                }).map(function(ev){return {x:ts(ev.row.time),y:ev.row.battery_voltage,title:ev.title};});
                cfg={type:'line',plugins:[plugin],data:{datasets:[
                    {label:'Battery voltage (V)',data:plot(arr,function(r){return positive(r.battery_voltage);}),
                        yAxisID:'v',borderColor:'#2ec3a3',borderWidth:1.35,pointRadius:quietPointRadius,pointBorderWidth:0,pointHoverRadius:4,spanGaps:false,tension:0},
                    {label:'Battery charge (A)',data:plot(arr,function(r){return positive(r.battery_current_chg);}),
                        yAxisID:'amps',hidden:true,borderColor:'#ffca62',pointRadius:0,spanGaps:false,tension:0},
                    {label:'Charger setting changed',data:voltageMarkers,yAxisID:'v',showLine:false,
                        pointStyle:'triangle',pointRadius:4,pointHoverRadius:6,borderColor:'#bc9bff',backgroundColor:'#bc9bff'}
                ]},options:chartBase(days,now,gaps)};
                cfg.options.plugins.telemetryGaps={gaps:telemetryGaps||[]};
                cfg.options.scales.v={position:'left',title:{display:true,text:'Battery voltage (V)',color:'#2ec3a3'},
                    ticks:{color:'#b4c2ce'},grid:{color:'rgba(140,160,180,.12)'}};
                cfg.options.scales.amps={display:false,position:'right',beginAtZero:true,grid:{drawOnChartArea:false}};
                cfg.options.plugins.tooltip.callbacks.label=function(item){
                    return item.raw&&item.raw.title?item.raw.title:
                        item.dataset.label+': '+item.parsed.y.toFixed(1)+(item.dataset.yAxisID==='v'?' V':' A');
                };
                updateChart('output',canvas,cfg);
            }
            // 3. Actual load in W, separate from PV input W. No inferred source mix.
            canvas=document.getElementById('pvChart');
            if(canvas){
                cfg={type:'line',plugins:[plugin],data:{datasets:[
                    {label:'PV input (W)',data:plot(arr,function(r){return positive(r.pv_power_w);}),
                        borderColor:'#64b5f6',borderWidth:1.15,pointRadius:quietPointRadius,pointBorderWidth:0,pointHoverRadius:4,spanGaps:false,tension:0},
                    {label:'AC output load (W)',data:plot(arr,function(r){return positive(r.output_power_w);}),
                        borderColor:'#ffd060',backgroundColor:'rgba(255,208,96,.08)',borderWidth:1.45,pointRadius:quietPointRadius,pointBorderWidth:0,pointHoverRadius:4,spanGaps:false,tension:0}
                ]},options:chartBase(days,now,gaps)};
                cfg.options.plugins.telemetryGaps={gaps:telemetryGaps||[]};
                cfg.options.scales.y={beginAtZero:true,title:{display:true,text:'Power (W)',color:'#bac5ce'},
                    ticks:{color:'#bac5ce'},grid:{color:'rgba(140,160,180,.12)'}};
                updateChart('pv',canvas,cfg);
            }
            // 1. Source-attributed traces. A missing source is NULL, not zero.
            // A separate grey dotted trace retains real measured amps for rows
            // whose source cannot be resolved using saved telemetry.
            canvas=document.getElementById('sourceChart');
            if(canvas){
                cfg={type:'line',plugins:[plugin,mainsPermissionPlugin(arr)],data:{datasets:[
                    {label:'Utility charge · likely (A)',data:plot(arr,function(r){return sourceCurrent(r,'utility');}),
                        borderColor:'#ff39b9',backgroundColor:'rgba(255,57,185,.15)',fill:true,
                        borderWidth:1.8,pointRadius:quietPointRadius,pointBorderWidth:0,pointHoverRadius:4,stepped:'after',spanGaps:false,tension:0},
                    {label:'Solar charge · likely (A)',data:plot(arr,function(r){return sourceCurrent(r,'solar');}),
                        borderColor:'#ffd36a',backgroundColor:'rgba(255,211,106,.04)',fill:false,
                        borderWidth:1.1,pointRadius:quietPointRadius,pointBorderWidth:0,pointHoverRadius:4,stepped:'after',spanGaps:false,tension:0},
                    {label:'Battery charge · source unknown (A)',data:plot(arr,function(r){return sourceCurrent(r,'unknown');}),
                        borderColor:'#9aa7b5',borderDash:[5,4],borderWidth:1.3,pointRadius:quietPointRadius,pointBorderWidth:0,pointHoverRadius:4,stepped:'after',
                        spanGaps:false,tension:0,fill:false}
                ]},options:chartBase(days,now,gaps)};
                cfg.options.plugins.telemetryGaps={gaps:telemetryGaps||[]};
                cfg.options.scales.y={beginAtZero:true,min:0,title:{display:true,text:'Charge current (A)',color:'#ffd36a'},
                    ticks:{color:'#b4c2ce'},grid:{color:'rgba(140,160,180,.12)'}};
                cfg.options.plugins.tooltip.callbacks.label=function(item){
                    return item.dataset.label+': '+item.parsed.y.toFixed(1)+' A';
                };
                updateChart('source',canvas,cfg);
            }
        }
        function renderEvents(list) {
            var el=document.getElementById('charge-events-body');if(!el)return;
            el.replaceChildren();set('charge-events-count',list.length+' observed changes');
            if(!list.length){var tr=document.createElement('tr');cell(tr,'No charger-setting or battery-charge-current transitions between saved samples.');tr.children[0].colSpan=11;el.appendChild(tr);return;}
            list.slice(0,120).forEach(function (ev) {
                var tr=document.createElement('tr'),row=ev.row;
                cell(tr,dateTime(row),'dm-mono');
                cell(tr,ev.title,ev.kind==='current'?'dm-charge-event-observed':
                    ev.state==='solar_and_mains'?'dm-charge-event-allowed':'dm-charge-event-disabled');
                cell(tr,ev.setting);cell(tr,row.working_mode||'Not recorded');cell(tr,value(row.battery_voltage,'V',1),'dm-mono');
                cell(tr,value(row.battery_soc,'%',0),'dm-mono');cell(tr,value(row.battery_current_chg,'A',1),'dm-mono');
                cell(tr,value(row.ac_input_voltage,'V',0),'dm-mono');cell(tr,value(row.pv_power_w,'W',0),'dm-mono');
                cell(tr,value(row.output_power_w,'W',0),'dm-mono');
                cell(tr,row.output_priority_raw||'Not recorded');el.appendChild(tr);
            });
        }
        function drawTrack(id,arr,days,now,selector) {
            var root=document.getElementById(id);if(!root)return;
            root.replaceChildren();var result=segments(arr,days,now,selector);
            result.forEach(function (seg) {
                var el=document.createElement('div');el.className='dm-charge-mode-segment dm-charge-mode-segment--'+seg.key;
                el.style.left=(100*(seg.start-(now-days*86400000))/(days*86400000))+'%';
                el.style.width=(100*(seg.end-seg.start)/(days*86400000))+'%';
                el.title=seg.key+' · stored readings '+new Date(seg.start).toLocaleString('en-GB')+' → '+new Date(seg.end).toLocaleString('en-GB');
                if (seg.end-seg.start>days*86400000*.1) el.textContent=seg.key.toUpperCase();
                root.appendChild(el);
            });
            if (!result.length) {var el=document.createElement('span');el.className='dm-charge-track-empty';el.textContent='No linked historical samples';root.appendChild(el);}
        }
        function modeSummary(arr) {
            var groups=Object.create(null);
            priorities.forEach(function (key) {groups[key]={key:key,samples:0,line:0,invert:0,loadN:0,loadSum:0,loadPeak:null,pvN:0,pvSum:0};});
            arr.forEach(function (row) {
                var group=groups[priority(row.output_priority_raw)],m=mode(row.working_mode);
                group.samples++;if(m==='line')group.line++;if(m==='invert')group.invert++;
                var load=positive(row.output_power_w),pv=positive(row.pv_power_w);
                if(load!==null){group.loadN++;group.loadSum+=load;group.loadPeak=group.loadPeak===null?load:Math.max(load,group.loadPeak);}
                if(pv!==null){group.pvN++;group.pvSum+=pv;}
            });
            return priorities.map(function (key) {return groups[key];});
        }
        function renderModes(arr,days,now) {
            drawTrack('charge-priority-track',arr,days,now,function (row) {return priority(row.output_priority_raw);});
            drawTrack('charge-working-track',arr,days,now,function (row) {return mode(row.working_mode);});
            function when(t) {return new Date(t).toLocaleString('en-GB',{day:'numeric',month:'short',hour:'2-digit',minute:'2-digit'});}
            set('charge-axis-left',when(now-days*86400000));set('charge-axis-middle',when(now-days*43200000));set('charge-axis-right',when(now));
            var groups=modeSummary(arr),known=arr.length-groups[3].samples;
            set('charge-mode-evidence',known?known+' of '+arr.length+' saved readings contain a recognized output priority.':
                'Output priority was not recorded or not recognized in this history. Current DESS priority above is separate; historical SBU/Utility/Solar switching cannot be reconstructed from Line Mode.');
            var el=document.getElementById('charge-modes-body');if(!el)return;el.replaceChildren();
            groups.forEach(function (g) {var tr=document.createElement('tr');cell(tr,priorityLabels[g.key]);cell(tr,g.samples);cell(tr,g.line);cell(tr,g.invert);
                cell(tr,g.loadN?value(g.loadSum/g.loadN,'W',0):'—');cell(tr,g.loadPeak===null?'—':value(g.loadPeak,'W',0));cell(tr,g.pvN?value(g.pvSum/g.pvN,'W',0):'—');el.appendChild(tr);});
        }
        function live(snapshot) {
            latestLive=snapshot;
            var inv=snapshot&&Array.isArray(snapshot.inverter)?snapshot.inverter[0]:null;
            var w=snapshot&&snapshot.winter_diagnostics, c=w&&w.coordination&&typeof w.coordination==='object'?w.coordination:null;
            var raw=c&&(c.loop_output_readback&&c.loop_output_readback!=='UNVERIFIED'?c.loop_output_readback:c.reported_output_priority);
            if((!raw || priority(raw)==='unknown') && inv && priority(inv.output_priority)!=='unknown')raw=inv.output_priority;
            else if(!raw && inv)raw=inv.output_priority;
            var known=priority(raw);
            set('charge-current-priority',known==='unknown'?(raw?'Unmapped: '+String(raw).slice(0,30):'Not reported'):priorityLabels[known]);
            set('charge-priority-note',raw?'DESS reported; not automatically a verified physical readback'+(inv&&inv.sbu_trial_enabled===false?' · SBU trials OFF':''):
                'DESS output priority unavailable · historical setting may also be absent');
        }
        function render(payload) {
            var arr=sorted(payload&&payload.observations,payload&&payload.days||1,Date.now());
            var days=payload&&payload.days||1,now=Date.now();
            try {
                set('charge-range-label',days===1?'24h':days===3?'72h':days+'d');
                var latest=arr[arr.length-1],observed=latest?positive(latest.battery_current_chg):null;
                set('charge-current-source',latest?(sourceLabels[sources[charger(latest.charger_priority)]]||'Not recorded'):'No stored data');
                set('charge-current-amps',observed===null?'Not reported':value(observed,'A',1));
                set('charge-current-evidence',observed===null?'No charge-current reading':observed>CHARGE_MIN_A?
                    'Battery charging observed; source not verified':'No measured charging at last stored sample');
                set('charge-current-voltage',latest?value(latest.battery_voltage,'V',1):'—');
                set('charge-current-soc',latest?'SOC '+value(latest.battery_soc,'%',0)+' · '+dateTime(latest):'No stored measurements');
                var list=events(arr,days,now);
                renderEvents(list);renderModes(arr,days,now);drawCharts(arr,days,now,list,payload&&payload.gaps);
                if(latestLive)live(latestLive);
                if(typeof Chart==='function')set('charge-ui-status','');
            } catch(error) {
                set('charge-ui-status','Charts unavailable; see event and mode tables. Details: '+(error&&error.message||'render error'));
                if(typeof console!=='undefined'&&console.error)console.error('Controls charge story:',error);
            }
        }
        return {render:render,live:live,isPlotGap:isPlotGap,_test:{priority:priority,charger:charger,mode:mode,events:events,segments:segments,modeSummary:modeSummary,plot:plot,sorted:sorted,chargeOrigin:chargeOrigin,sourceCurrent:sourceCurrent}};
    }());
    /* END CHARGE_STORY_V2 */

    function renderAll(days) {
        var gaps = detectTelemetryGaps(rowsForDays(allObservations, days));
        renderTelemetryGapSummary(gaps);
        renderTransitions(transitionsForDays(days));
        renderSignificantEvents(buildSignificantEvents(allObservations, days));
        // Charging history v2 renders from the same successful API response.
        // Only read-only history and existing read-only /control/state are used.
        chargeStory.render({observations:allObservations, days:days, gaps:gaps});
        setText('solarRangeLabel', days === 1 ? '24h' : days + ' days');
        setText('gridRangeLabel', days === 1 ? '24h' : days + ' days');
        setText('sourceRangeLabel', days === 1 ? '24h' : days + ' days');
    }
    function bindRangeButtons() {
        // Default to 72 hours on the real page, while old tests / clients
        // without a 72h button retain their old 24h behaviour.
        var rangeButtons = document.querySelectorAll('[data-days]');
        var has72h = Array.prototype.some.call(rangeButtons, function(button) {
            return Number(button.dataset.days) === 3;
        });
        if (has72h) currentDays = 3;
        try {
            var saved = Number(sessionStorage.getItem(has72h ? 'controls.v3.days' : 'controls.days'));
            if ((has72h ? [1,3,7] : [1,2,7]).indexOf(saved) !== -1) currentDays = saved;
        } catch (_) { /* Storage may be disabled. */ }
        rangeButtons.forEach(function (button) {
            button.classList.toggle('active', Number(button.dataset.days) === currentDays);
            button.addEventListener('click', function () {
                document.querySelectorAll('[data-days]').forEach(function (other) { other.classList.remove('active'); });
                button.classList.add('active');
                currentDays = parseInt(button.dataset.days, 10);
                try { sessionStorage.setItem(has72h ? 'controls.v3.days' : 'controls.days', String(currentDays)); sessionStorage.setItem('controls.days', String(currentDays)); } catch (_) { /* Optional. */ }
                setText('loadStatus', 'Loading ' + (currentDays === 1 ? '24h' : currentDays + ' days') + ' history…');
                load(true);
            });
        });
    }
    async function load(forceRangeRequest) {
        if (loading) {
            if (forceRangeRequest) {
                pendingRangeLoad = true;
                if (activeController) activeController.abort();
            }
            return;
        }
        loading = true;
        var version = ++requestVersion;
        var requestedDays = currentDays;
        var controller = new AbortController();
        activeController = controller;
        var timeout = setTimeout(function () { controller.abort(); }, 20000);
        if (!hasData) setText('loadStatus', 'Loading ' + (requestedDays === 1 ? '24h' : requestedDays + ' days') + '…');
        try {
            var response = await fetch('/api/charge/history?days=' + requestedDays, { cache: 'no-store', signal: controller.signal });
            if (!response.ok) throw new Error('Request failed');
            var payload = await response.json();
            if (!payload || !Array.isArray(payload.observations) || !Array.isArray(payload.transitions) ||
                !payload.summary_24h || typeof payload.summary_24h !== 'object' || Array.isArray(payload.summary_24h) ||
                payload.observations.some(function (row) { return !row || typeof row !== 'object' || !Number.isFinite(Date.parse(row.time)); }) ||
                payload.transitions.some(function (row) { return !row || typeof row !== 'object' || !Number.isFinite(Date.parse(row.observed_at)); })) {
                throw new Error('Invalid response');
            }
            if (version !== requestVersion || requestedDays !== currentDays) return;
            allObservations = payload.observations;
            apiTransitions = payload.transitions;
            summary24h = payload.summary_24h;
            renderSummary(allObservations, summary24h);
            renderAll(currentDays);
            hasData = true;
            displayedDays = requestedDays;
            setText('loadStatus', 'Updated ' + new Date().toLocaleTimeString('en-GB') + ' · refreshes every minute');
        } catch (error) {
            if (version === requestVersion && requestedDays === currentDays) {
                var previousRange = displayedDays === 1 ? '24h' : displayedDays + ' days';
                setText('loadStatus', hasData
                    ? (requestedDays !== displayedDays
                        ? 'Range refresh failed; showing the last successful ' + previousRange + ' results. Retrying automatically.'
                        : 'Refresh failed; showing the last successful results. Retrying automatically.')
                    : 'Unable to load diagnostics. Retrying automatically.');
                if (!hasData) setText('sourceChangesCount', 'Diagnostics unavailable');
            }
        } finally {
            clearTimeout(timeout);
            if (activeController === controller) activeController = null;
            loading = false;
            if (pendingRangeLoad) {
                pendingRangeLoad = false;
                load();
            }
        }
    }
    /* Winter intelligence is rendered by dashboard.js; this page only supplies fresh state. */
    function winterRenderer() {
        if (typeof window === 'undefined' || !window.dessmonitorWinterDiagnostics) return null;
        var render = window.dessmonitorWinterDiagnostics.render;
        return typeof render === 'function' ? render : null;
    }

    function winterPanelPresent() {
        return !!(document.getElementById && document.getElementById('winter-diagnostics-panel'));
    }

    function renderWinterUnavailable() {
        var render = winterRenderer();
        if (render) render(null);
    }

    async function loadWinterDiagnostics() {
        if (!winterPanelPresent() || winterLoading) return;
        winterLoading = true;
        var controller = new AbortController();
        winterController = controller;
        var timeout = setTimeout(function () { controller.abort(); }, 20000);
        try {
            var response = await fetch('/control/state', {
                method: 'GET', cache: 'no-store', credentials: 'same-origin',
                headers: { Accept: 'application/json' }, signal: controller.signal
            });
            if (response.status === 401) {
                if (typeof window !== 'undefined' && window.location) window.location.href = '/login';
                return;
            }
            if (!response.ok) throw new Error('Request failed');
            var payload = await response.json();
            if (!payload || typeof payload !== 'object') throw new Error('Invalid response');
            var render = winterRenderer();
            chargeStory.live(payload.snapshot || null);
            if (render) render(payload.snapshot || null);
        } catch (error) {
            renderWinterUnavailable();
        } finally {
            clearTimeout(timeout);
            if (winterController === controller) winterController = null;
            winterLoading = false;
        }
    }

    document.addEventListener('DOMContentLoaded', function () {
        bindRangeButtons();
        load();
        loadWinterDiagnostics();
        setInterval(function () {
            if (!document.hidden) { load(); loadWinterDiagnostics(); }
        }, REFRESH_MS);
        document.addEventListener('visibilitychange', function () {
            if (!document.hidden) { load(); loadWinterDiagnostics(); }
        });
    });
}());
