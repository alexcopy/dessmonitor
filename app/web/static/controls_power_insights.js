/* Controls power insights: presentation-only, using the existing /api/charge/history response.
 * A reported output-priority SETTING is not proof of the physical load power source.
 * Lines between stored samples are only visual interpolation; large gaps remain unknown.
 * No network requests, commands, or writable paths are used here.
 */
(function (root) {
    'use strict';
    var GAP_MS = 20 * 60 * 1000;
    var charts = {};
    var PRIORITIES = [
        {key: 'utility', label: 'Utility priority', className: 'utility'},
        {key: 'sbu', label: 'SBU priority', className: 'sbu'},
        {key: 'solar', label: 'Solar priority', className: 'solar'}
    ];
    var MODE_LABEL = {line: 'Line Mode', invert: 'Invert Mode', other: 'Other mode', unknown: 'Not reported'};
    var PRIORITY_LABEL = {utility: 'Utility', sbu: 'SBU', solar: 'Solar', unknown: 'Not reported'};
    var CHARGER_LABEL = {solar_only: 'Solar only', solar_priority: 'Solar priority',
        solar_and_mains: 'Solar + mains', unknown: 'Not reported'};

    function normalized(raw) {
        return typeof raw === 'string' ? raw.trim().toLowerCase().replace(/[_-]/g, ' ').replace(/\s+/g, ' ') : '';
    }
    function classifyPriority(raw) {
        var value = normalized(raw);
        if (['utility', 'utility first', 'grid first', 'uti'].indexOf(value) >= 0) return 'utility';
        if (['sbu', 'solar battery utility', 'solar battery grid'].indexOf(value) >= 0) return 'sbu';
        if (['solar', 'solar first', 'sol'].indexOf(value) >= 0) return 'solar';
        return 'unknown'; // Never invent what an unrecognised DESS code means.
    }
    function classifyMode(raw) {
        var value = normalized(raw);
        if (value === 'line mode' || value === 'line') return 'line';
        if (value === 'invert mode' || value === 'inverter mode' || value === 'invert') return 'invert';
        return value ? 'other' : 'unknown';
    }
    function classifyCharger(raw) {
        var value = normalized(raw);
        if (value === 'solar only' || value === 'only solar') return 'solar_only';
        if (value === 'solar priority' || value === 'solar first') return 'solar_priority';
        if (value === 'solar and mains' || value === 'solar + mains' || value === 'solar and utility') return 'solar_and_mains';
        return 'unknown';
    }
    function finiteNumber(value) {
        return typeof value === 'number' && Number.isFinite(value) && value >= 0 ? value : null;
    }
    function timeOf(row) {
        var stamp = row && Date.parse(row.time);
        return Number.isFinite(stamp) ? stamp : NaN;
    }
    function filteredRows(rows, days, now) {
        var cutoff = now - days * 86400000;
        return (Array.isArray(rows) ? rows : []).filter(function (r) {
            var t = timeOf(r);
            return Number.isFinite(t) && t >= cutoff && t <= now + 60000;
        }).sort(function (a, b) { return timeOf(a) - timeOf(b); });
    }
    function labelDate(ms) {
        return new Date(ms).toLocaleString('en-GB', {day:'numeric', month:'short', hour:'2-digit', minute:'2-digit'});
    }
    function asWatts(value) {
        var n = finiteNumber(value);
        return n === null ? '—' : Math.round(n).toLocaleString('en-GB') + ' W';
    }
    function segmentsFor(rows, days, now, selector) {
        var observations = filteredRows(rows, days, now), segments = [], gaps = 0;
        for (var i = 0; i < observations.length - 1; i++) {
            var left = timeOf(observations[i]), right = timeOf(observations[i + 1]);
            if (right <= left) continue;
            if (right - left > GAP_MS) { gaps++; continue; }
            var key = selector(observations[i]);
            if (key === 'unknown') continue;
            var previous = segments[segments.length - 1];
            if (previous && previous.key === key && previous.end === left) previous.end = right;
            else segments.push({start: left, end: right, key: key});
        }
        return {segments: segments, longGaps: gaps};
    }
    function summaryByPriority(rows, days, now) {
        var list = filteredRows(rows, days, now), grouped = Object.create(null);
        list.forEach(function (row) {
            var priority = classifyPriority(row.output_priority_raw), mode = classifyMode(row.working_mode);
            var key = priority + ':' + mode;
            var item = grouped[key];
            if (!item) item = grouped[key] = {priority:priority, mode:mode,
                samples:0, loadSamples:0, loadSum:0, loadPeak:null, pvSamples:0, pvSum:0};
            item.samples++;
            var load = finiteNumber(row.output_power_w), pv = finiteNumber(row.pv_power_w);
            if (load !== null) {
                item.loadSamples++;
                item.loadSum += load;
                item.loadPeak = item.loadPeak === null ? load : Math.max(load, item.loadPeak);
            }
            if (pv !== null) { item.pvSamples++; item.pvSum += pv; }
        });
        var order = ['utility', 'sbu', 'solar', 'unknown'];
        var modeOrder = ['line', 'invert', 'other', 'unknown'];
        var result = Object.keys(grouped).map(function (k) { return grouped[k]; });
        PRIORITIES.forEach(function (state) {
            if (!result.some(function (r) { return r.priority === state.key; })) {
                result.push({priority:state.key, mode:'unknown', samples:0, loadSamples:0,
                    loadSum:0, loadPeak:null, pvSamples:0, pvSum:0});
            }
        });
        result.sort(function (a, b) {
            return order.indexOf(a.priority) - order.indexOf(b.priority) ||
                modeOrder.indexOf(a.mode) - modeOrder.indexOf(b.mode);
        });
        return result;
    }
    function text(id, value) {
        var element = document.getElementById(id);
        if (element) element.textContent = value == null ? '—' : String(value);
    }
    function setStatus(id, label, key) {
        var el = document.getElementById(id);
        if (!el) return;
        el.textContent = label;
        el.className = 'dm-power-metric-value dm-power-tone-' + key;
    }
    function currentStats(rows, days, now) {
        var sorted = filteredRows(rows, days, now), latest = sorted[sorted.length - 1];
        if (!latest) {
            ['power-priority-value', 'power-operating-value', 'power-load-value',
                'power-pv-value', 'power-charger-value', 'power-last-value'].forEach(function (id) { text(id, '—'); });
            text('power-load-percent', 'Rated-load percentage: not reported');
            text('power-receipt-caveat', 'No saved inverter measurements in this period.');
            return;
        }
        var priorityKey = classifyPriority(latest.output_priority_raw);
        var priorityLabel = PRIORITY_LABEL[priorityKey];
        if (priorityKey === 'unknown' && latest.output_priority_raw) priorityLabel += ' (raw: ' + String(latest.output_priority_raw).slice(0, 32) + ')';
        setStatus('power-priority-value', priorityLabel, priorityKey);
        var modeKey = classifyMode(latest.working_mode);
        setStatus('power-operating-value', MODE_LABEL[modeKey], modeKey);
        text('power-load-value', asWatts(latest.output_power_w));
        var loadPercent = finiteNumber(latest.ac_output_load_pct);
        text('power-load-percent', 'Rated-load percentage: ' + (loadPercent === null ? 'not reported' : loadPercent.toFixed(0) + '%'));
        text('power-pv-value', asWatts(latest.pv_power_w));
        var chargerKey = classifyCharger(latest.charger_priority);
        text('power-charger-value', CHARGER_LABEL[chargerKey] || 'Not reported');
        text('power-last-value', labelDate(timeOf(latest)));
        var ageMs = now - timeOf(latest);
        text('power-receipt-caveat', ageMs > GAP_MS
            ? 'Last stored sample is over 20 minutes old. Values may be stale; this does not prove a DESS outage.'
            : 'Most recent stored measurement (not a verified real-time output-source readback).');
    }
    function lane(containerId, rows, days, now, selector, labels, legendId) {
        var container = document.getElementById(containerId);
        if (!container) return;
        container.replaceChildren();
        var from = now - days * 86400000;
        var result = segmentsFor(rows, days, now, selector);
        result.segments.forEach(function (entry) {
            var box = document.createElement('div');
            box.className = 'dm-power-segment dm-power-segment--' + entry.key;
            box.style.left = (100 * Math.max(0, entry.start - from) / (now - from)) + '%';
            box.style.width = (100 * Math.min(now, entry.end) / (now - from) - 100 * Math.max(0, entry.start - from) / (now - from)) + '%';
            var legend = labels[entry.key] || 'Unknown';
            box.title = legend + ' · samples ' + labelDate(entry.start) + ' → ' + labelDate(entry.end) +
                ' · intervening state and switching time not independently verified';
            if (entry.end - entry.start >= (now - from) * 0.11) {
                box.textContent = legend;
            }
            container.appendChild(box);
        });
        if (!result.segments.length) {
            var empty = document.createElement('span');
            empty.className = 'dm-power-lane-empty';
            empty.textContent = 'No continuous sample pairs';
            container.appendChild(empty);
        }
        var legendEl = document.getElementById(legendId);
        if (legendEl) legendEl.textContent = result.longGaps
            ? result.longGaps + ' long storage gaps (uncoloured = unknown)'
            : 'Uncoloured = no confirmed interval';
    }
    function appendCell(tr, value, className) {
        var cell = document.createElement('td');
        cell.textContent = value;
        if (className) cell.className = className;
        tr.appendChild(cell);
    }
    function loadTable(rows, days, now) {
        var body = document.getElementById('power-load-by-priority');
        if (!body) return;
        body.replaceChildren();
        var result = summaryByPriority(rows, days, now);
        result.forEach(function (entry) {
            var tr = document.createElement('tr');
            var priority = PRIORITY_LABEL[entry.priority];
            appendCell(tr, priority, 'dm-mono dm-power-tone-' + entry.priority);
            appendCell(tr, entry.samples ? MODE_LABEL[entry.mode] : '—');
            appendCell(tr, String(entry.samples), 'dm-mono');
            appendCell(tr, entry.loadSamples ? asWatts(entry.loadSum / entry.loadSamples) : '—', 'dm-mono');
            appendCell(tr, entry.loadPeak === null ? '—' : asWatts(entry.loadPeak), 'dm-mono');
            appendCell(tr, entry.pvSamples ? asWatts(entry.pvSum / entry.pvSamples) : '—', 'dm-mono');
            body.appendChild(tr);
        });
        text('power-sample-count', filteredRows(rows, days, now).length + ' recorded samples');
    }
    function chartPoints(rows, days, now, key) {
        var selected = filteredRows(rows, days, now), points = [], previous = NaN;
        selected.forEach(function (row) {
            var t = timeOf(row);
            if (Number.isFinite(previous) && t - previous > GAP_MS)
                points.push({x:previous + 1, y:null});
            points.push({x:t, y:finiteNumber(row[key])});
            previous = t;
        });
        return points;
    }
    function renderChart(chartId, series, rows, days, now, yAxisLabel) {
        var canvas = document.getElementById(chartId);
        if (!canvas) return;
        if (typeof root.Chart !== 'function') {
            text('power-chart-fallback', 'Chart.js unavailable. The readings table above is still available.');
            return;
        }
        var from = now - days * 86400000;
        var datasets = series.map(function (item) {
            return {label:item.label, data:chartPoints(rows, days, now, item.key),
                borderColor:item.color, backgroundColor:item.color,
                borderWidth:2.3, pointRadius:1.6, pointHoverRadius:4, spanGaps:false, tension:0, fill:false};
        });
        var config = {type:'line', data:{datasets:datasets}, options:{
            responsive:true, maintainAspectRatio:false, animation:false, parsing:false,
            interaction:{mode:'nearest', intersect:false},
            plugins:{legend:{position:'top', labels:{color:'#b8c3cf', boxWidth:12}}, tooltip:{callbacks:{
                title:function (items) {return items.length ? labelDate(items[0].parsed.x) : '';},
                label:function (item) {return item.dataset.label + ': ' + (item.parsed.y == null ? 'no reading' :
                    (yAxisLabel === 'W' ? Math.round(item.parsed.y) : item.parsed.y.toFixed(1)) + ' ' + yAxisLabel);}
            }}},
            scales:{x:{type:'linear', min:from, max:now, grid:{color:'rgba(160,180,200,0.08)'},
                ticks:{color:'#98a7b8', maxTicksLimit:5, callback:function (v) {return labelDate(v);}}},
                y:{beginAtZero:yAxisLabel==='W', grid:{color:'rgba(160,180,200,0.1)'},
                    ticks:{color:'#98a7b8', maxTicksLimit:6}, title:{display:true, text:yAxisLabel, color:'#98a7b8'}}}
        }};
        if (charts[chartId]) {
            charts[chartId].data = config.data;
            charts[chartId].options = config.options;
            charts[chartId].update('none');
        } else charts[chartId] = new root.Chart(canvas, config);
    }
    function render(payload) {
        if (typeof document === 'undefined') return;
        var rows = payload && payload.observations || [], days = payload && payload.days || 1;
        var now = Date.now();
        currentStats(rows, days, now);
        lane('power-lane-operating', rows, days, now, function (row) {return classifyMode(row.working_mode);}, MODE_LABEL, 'power-mode-gap-note');
        lane('power-lane-priority', rows, days, now, function (row) {return classifyPriority(row.output_priority_raw);}, PRIORITY_LABEL, 'power-priority-gap-note');
        lane('power-lane-charger', rows, days, now, function (row) {return classifyCharger(row.charger_priority);}, CHARGER_LABEL, 'power-charger-gap-note');
        text('power-range-start', labelDate(now - days * 86400000));
        text('power-range-mid', labelDate(now - days * 43200000));
        text('power-range-end', labelDate(now));
        loadTable(rows, days, now);
        renderChart('powerVoltageChart', [{key:'battery_voltage', label:'Battery voltage', color:'#26a69a'}], rows, days, now, 'V');
        renderChart('powerWattsChart', [
            {key:'output_power_w', label:'AC output load', color:'#f9c74f'},
            {key:'pv_power_w', label:'PV power', color:'#42a5f5'}
        ], rows, days, now, 'W');
    }
    root.dessmonitorPowerInsights = {render:render, _test:{classifyPriority:classifyPriority,
        classifyMode:classifyMode, classifyCharger:classifyCharger,
        filteredRows:filteredRows, segmentsFor:segmentsFor, summaryByPriority:summaryByPriority, chartPoints:chartPoints}};
}(typeof window !== 'undefined' ? window : globalThis));
