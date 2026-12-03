/* analytics.js — dessmonitor
 * External script for analytics page. CSP 'default-src self' compliant.
 * No inline code, no eval, no external resources.
 */
(function () {
    'use strict';

    /* Date range button toggle */
    function setupDateRange() {
        var btns = document.querySelectorAll('.dm-range-btn');
        btns.forEach(function (btn) {
            btn.addEventListener('click', function () {
                btns.forEach(function (b) { b.classList.remove('active'); });
                btn.classList.add('active');
            });
        });
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', setupDateRange);
    } else {
        setupDateRange();
    }
}());

/* ── Daily Energy Table ─────────────────────────────────── */
(function() {
    function wh2kwh(wh) {
        if (wh == null) return "—";
        var v = (wh / 1000).toFixed(2);
        return wh > 0 ? v : '<span class="red-text">' + v + '</span>';
    }
    function selfPct(solar, load) {
        if (!load || load <= 0) return "—";
        return Math.min(100, Math.round((solar / load) * 100)) + "%";
    }

    function loadDailyTable() {
        var tbody = document.getElementById("dailyEnergyBody");
        var tfoot = document.getElementById("dailyEnergyFoot");
        if (!tbody) return;

        fetch("/api/energy/daily/balance?days=30")
            .then(function(r) { return r.ok ? r.json() : null; })
            .then(function(data) {
                if (!data || !data.days || !data.days.length) {
                    tbody.innerHTML = '<tr><td colspan="7">No data</td></tr>';
                    return;
                }
                var rows = data.days; // already newest first
                var totPv = 0, totBatt = 0, totGrid = 0, totLoad = 0;

                tbody.innerHTML = rows.map(function(r) {
                    var pv   = r.pv_kwh || 0;
                    var batt = r.battery_load_kwh || 0;
                    var grid = r.grid_kwh || 0;
                    var load = r.total_load_kwh || 0;
                    var self_p = r.self_pct || 0;
                    totPv   += pv;
                    totBatt += batt;
                    totGrid += grid;
                    totLoad += load;
                    var selfClass = self_p >= 70 ? "teal-text"
                                  : self_p >= 30 ? "amber-text" : "red-text";
                    return '<tr>' +
                        '<td class="dm-mono">' + r.day + '</td>' +
                        '<td class="dm-mono teal-text">' + pv.toFixed(2) + '</td>' +
                        '<td class="dm-mono amber-text">' + batt.toFixed(2) + '</td>' +
                        '<td class="dm-mono teal-text">' + batt.toFixed(2) + '</td>' +
                        '<td class="dm-mono blue-text">' + grid.toFixed(2) + '</td>' +
                        '<td class="dm-mono green-text">' + load.toFixed(2) + '</td>' +
                        '<td class="dm-mono ' + selfClass + '">' + self_p.toFixed(1) + '%</td>' +
                        '</tr>';
                }).join("");

                // Invert Mode load already includes both PV and battery supply.
                var totSolar = totBatt;
                var totSelf = totLoad > 0 ? (totSolar / totLoad * 100) : 0;
                var totSelfClass = totSelf >= 70 ? "teal-text"
                                 : totSelf >= 30 ? "amber-text" : "red-text";
                tfoot.innerHTML = '<tr class="dm-table-total">' +
                    '<td class="dm-mono">TOTAL 30d</td>' +
                    '<td class="dm-mono teal-text">' + totPv.toFixed(2) + '</td>' +
                    '<td class="dm-mono amber-text">' + totBatt.toFixed(2) + '</td>' +
                    '<td class="dm-mono teal-text">' + totSolar.toFixed(2) + '</td>' +
                    '<td class="dm-mono blue-text">' + totGrid.toFixed(2) + '</td>' +
                    '<td class="dm-mono green-text">' + totLoad.toFixed(2) + '</td>' +
                    '<td class="dm-mono ' + totSelfClass + '">' + totSelf.toFixed(1) + '%</td>' +
                    '</tr>';
            })
            .catch(function() {
                tbody.innerHTML = '<tr><td colspan="7">Failed to load</td></tr>';
            });
    }

    document.addEventListener("DOMContentLoaded", loadDailyTable);
})();

/* ── Inverter Metrics Table (TimescaleDB) ─────────────────── */
(function() {
    function fmt(v, dec) {
        return v == null ? "—" : parseFloat(v).toFixed(dec || 0);
    }
    function modeClass(m) {
        if (!m) return "";
        if (m.indexOf("Invert") >= 0) return "teal-text";
        if (m.indexOf("Line") >= 0) return "blue-text";
        return "amber-text";
    }

    function loadInverterMetrics() {
        var tbody = document.getElementById("inverterMetricsBody");
        if (!tbody) return;
        fetch("/api/inverter/metrics")
            .then(function(r) { return r.ok ? r.json() : null; })
            .then(function(data) {
                if (!data || !data.rows || !data.rows.length) {
                    tbody.innerHTML = '<tr><td colspan="9">No data yet</td></tr>';
                    return;
                }
                tbody.innerHTML = data.rows.map(function(r) {
                    var t = new Date(r.time);
                    var ts = t.toISOString().replace('T',' ').substring(0,19);
                    return '<tr>' +
                        '<td class="dm-mono">' + ts + '</td>' +
                        '<td class="dm-mono ' + modeClass(r.mode) + '">' + (r.mode || '—') + '</td>' +
                        '<td class="dm-mono teal-text">' + fmt(r.pv_w) + '</td>' +
                        '<td class="dm-mono amber-text">' + fmt(r.batt_v, 1) + '</td>' +
                        '<td class="dm-mono amber-text">' + fmt(r.batt_soc) + '</td>' +
                        '<td class="dm-mono">' + fmt(r.batt_dis, 1) + '</td>' +
                        '<td class="dm-mono green-text">' + fmt(r.output_w) + '</td>' +
                        '<td class="dm-mono green-text">' + fmt(r.load_w) + '</td>' +
                        '<td class="dm-mono">' + fmt(r.load_pct) + '</td>' +
                        '</tr>';
                }).join('');
            })
            .catch(function() {
                tbody.innerHTML = '<tr><td colspan="9">Failed to load</td></tr>';
            });
    }

    document.addEventListener("DOMContentLoaded", function() {
        loadInverterMetrics();
        setInterval(loadInverterMetrics, 120000); // refresh every 2min
    });
})();

/* ── Telemetry Events & Provenance (Task 0079; read-only, textContent only) ── */
(function() {
    var KIND_LABELS = {
        mode_transition: "Observed mode change",
        significant_payload_change: "Significant change",
        checkpoint: "Checkpoint",
        telemetry_interruption: "Telemetry interruption",
        telemetry_recovery: "Telemetry recovery",
        dess_api_request_failure: "DESS API request failure",
        database_persistence_failure: "Database persistence failure",
        repeated_payload: "Repeated identical payload"
    };

    function utc(iso) {
        if (!iso) return "\u2014";
        var t = new Date(iso);
        if (isNaN(t.getTime())) return "\u2014";
        return t.toISOString().replace("T", " ").substring(0, 19);
    }

    function cell(row, text, cls) {
        var td = document.createElement("td");
        td.textContent = text == null || text === "" ? "\u2014" : String(text);
        if (cls) td.className = cls;
        row.appendChild(td);
    }

    function message(tbody, text) {
        while (tbody.firstChild) tbody.removeChild(tbody.firstChild);
        var tr = document.createElement("tr");
        var td = document.createElement("td");
        td.colSpan = 7;
        td.textContent = text;
        tr.appendChild(td);
        tbody.appendChild(tr);
    }

    function modeText(ev) {
        if (ev.event_kind === "mode_transition") {
            return String(ev.from_mode || "?") + " \u2192 " + String(ev.to_mode || "?");
        }
        return ev.to_mode || "\u2014";
    }

    function changedText(ev) {
        if (ev.event_kind === "telemetry_interruption") {
            return "No telemetry after " + utc(ev.gap_start_at) + " · detected " + utc(ev.detected_at) +
                " · " + String(ev.cause || "Cause unknown");
        }
        if (ev.event_kind === "telemetry_recovery") {
            return "No telemetry " + utc(ev.gap_start_at) + " → " + utc(ev.gap_end_at) + " · " +
                String(ev.duration_seconds == null ? "duration unavailable" : Math.round(ev.duration_seconds) + " s") +
                " · " + String(ev.cause || "Cause unknown");
        }
        if (ev.event_kind === "dess_api_request_failure") {
            return "Observed request failure" + (ev.error_type ? " · " + String(ev.error_type) : "") +
                (ev.error_code == null ? "" : " · code " + String(ev.error_code));
        }
        if (ev.event_kind === "database_persistence_failure") {
            return "Observed persistence failure" + (ev.error_type ? " · " + String(ev.error_type) : "");
        }
        if (ev.event_kind === "repeated_payload") {
            return "Repeated identical payload · data-quality condition, not an outage";
        }
        if (ev.event_kind === "checkpoint") {
            if (ev.payload_changed_since_last_checkpoint === true) return "payload changed since last checkpoint";
            if (ev.payload_changed_since_last_checkpoint === false) return "repeated payload";
            return "first checkpoint";
        }
        var fields = Array.isArray(ev.changed_fields) ? ev.changed_fields : [];
        return fields.map(function(name) {
            var v = ev.quantized_values ? ev.quantized_values[name] : undefined;
            return v === undefined || v === null ? String(name) : String(name) + "\u2248" + String(v);
        }).join(", ");
    }

    function render(data) {
        var tbody = document.getElementById("telemetryEventsBody");
        var summary = document.getElementById("telemetryEventsSummary");
        if (!tbody) return;
        if (!data || !Array.isArray(data.events)) {
            if (summary) summary.textContent = "Telemetry events unavailable (persistence " +
                String((data && data.persistence_status) || "unavailable") + ")";
            message(tbody, "Unavailable");
            return;
        }
        var c = data.counts || {};
        if (summary) {
            summary.textContent = "Shown: " + data.events.length + " of max " + String(data.limit || 100) +
                " \u00b7 mode changes " + String(c.mode_transition || 0) +
                " \u00b7 significant changes " + String(c.significant_payload_change || 0) +
                " \u00b7 checkpoints " + String(c.checkpoint || 0) +
                " \u00b7 verified device measurements " +
                String(data.events.filter(function(ev) { return ev.verified_observation === true; }).length);
        }
        if (!data.events.length) { message(tbody, "No telemetry events recorded yet"); return; }
        while (tbody.firstChild) tbody.removeChild(tbody.firstChild);
        data.events.forEach(function(ev) {
            var tr = document.createElement("tr");
            cell(tr, utc(ev.collected_at), "dm-mono");
            cell(tr, KIND_LABELS[ev.event_kind] || "Unknown", "dm-telemetry-kind-" + (KIND_LABELS[ev.event_kind] ? ev.event_kind : "unknown"));
            cell(tr, modeText(ev), "dm-mono");
            cell(tr, changedText(ev), "dm-mono");
            cell(tr, utc(ev.receipt_at), "dm-mono");
            cell(tr, ev.sample_continuity === "gap" ? "gap: DESS update(s) missed" : ev.sample_continuity, "dm-mono");
            cell(tr, ev.timestamp_quality || "device_time_unverified", "dm-mono");
            tbody.appendChild(tr);
        });
    }

    function loadTelemetryEvents() {
        if (!document.getElementById("telemetryEventsBody")) return;
        fetch("/api/inverter/events", { method: "GET", credentials: "same-origin" })
            .then(function(r) { return r.json().catch(function() { return null; }); })
            .then(render)
            .catch(function() { render(null); });
    }

    document.addEventListener("DOMContentLoaded", function() {
        loadTelemetryEvents();
        setInterval(loadTelemetryEvents, 120000); // same cadence as the inverter metrics table
    });
})();

/* ── Meter Daily Energy ─────────────────────────────────── */
(function() {
    var currentDays = 30;
    var chartInstance = null;

    function loadMeterData(days) {
        currentDays = days;
        var tbody = document.getElementById("meterDailyBody");
        var tfoot = document.getElementById("meterDailyFoot");
        var placeholder = document.getElementById("meterChartPlaceholder");
        if (tbody) tbody.innerHTML = '<tr><td colspan="4" class="dm-mono">Loading...</td></tr>';

        fetch("/api/energy/meter/daily?days=" + days)
            .then(function(r) { return r.ok ? r.json() : null; })
            .then(function(data) {
                if (!data || !data.days || !data.days.length) {
                    if (tbody) tbody.innerHTML = '<tr><td colspan="4" class="dm-mono">No meter data yet</td></tr>';
                    return;
                }
                if (placeholder) placeholder.style.display = "none";

                var rows = data.days;
                var totalKwh = 0;

                if (tbody) {
                    tbody.innerHTML = rows.map(function(r) {
                        totalKwh += r.consumed_kwh || 0;
                        return '<tr>' +
                            '<td class="dm-mono">' + r.day + '</td>' +
                            '<td class="dm-mono teal-text">' + (r.consumed_kwh || 0).toFixed(3) + '</td>' +
                            '<td class="dm-mono amber-text">' + (r.end_kwh || 0).toFixed(1) + '</td>' +
                            '<td class="dm-mono dm-text-dim">' + (r.samples || 0) + '</td>' +
                            '</tr>';
                    }).join('');
                }

                if (tfoot) {
                    tfoot.innerHTML = '<tr class="dm-table-total">' +
                        '<td class="dm-mono">TOTAL ' + days + 'd</td>' +
                        '<td class="dm-mono teal-text">' + totalKwh.toFixed(2) + ' kWh</td>' +
                        '<td></td><td></td></tr>';
                }

                // Chart
                renderMeterChart(rows);
            })
            .catch(function() {
                if (tbody) tbody.innerHTML = '<tr><td colspan="4">Failed to load</td></tr>';
            });
    }

    function renderMeterChart(rows) {
        var canvas = document.getElementById("meterChart");
        if (!canvas) return;
        if (typeof Chart === "undefined") return;

        var labels = rows.map(function(r) { return r.day; }).reverse();
        var values = rows.map(function(r) { return r.consumed_kwh || 0; }).reverse();

        if (chartInstance) { chartInstance.destroy(); }
        chartInstance = new Chart(canvas.getContext("2d"), {
            type: "bar",
            data: {
                labels: labels,
                datasets: [{
                    label: "kWh consumed",
                    data: values,
                    backgroundColor: "rgba(0,209,178,0.4)",
                    borderColor: "rgba(0,209,178,0.8)",
                    borderWidth: 1,
                }]
            },
            options: {
                responsive: true,
                maintainAspectRatio: false,
                plugins: { legend: { display: false } },
                scales: {
                    y: { beginAtZero: true, ticks: { color: "#8b949e" }, grid: { color: "#21262d" } },
                    x: { ticks: { color: "#8b949e", maxRotation: 45 }, grid: { display: false } }
                }
            }
        });
    }

    document.addEventListener("DOMContentLoaded", function() {
        // Period buttons
        document.querySelectorAll(".dm-meter-period").forEach(function(btn) {
            btn.addEventListener("click", function() {
                document.querySelectorAll(".dm-meter-period").forEach(function(b) {
                    b.classList.remove("active");
                });
                btn.classList.add("active");
                loadMeterData(parseInt(btn.dataset.days));
            });
        });
        loadMeterData(30);
    });
})();


/* ── Load Thresholds Table ───────────────────────────────── */
function loadThresholds() {
    fetch("/api/thresholds")
        .then(function(r) { return r.ok ? r.json() : null; })
        .then(function(data) {
            if (!data) return;
            var tbody = document.getElementById("thresholdsBody");
            var badge = document.getElementById("thresholdsSolarBadge");
            var voltEl = document.getElementById("thresholdsVoltage");
            if (!tbody) return;

            if (voltEl && data.battery_voltage != null) {
                voltEl.textContent = "Battery: " + parseFloat(data.battery_voltage).toFixed(1) + "V";
            }
            if (badge) {
                badge.classList.toggle("dm-initially-hidden", !data.solar_period);
            }

            if (!data.devices || !data.devices.length) {
                tbody.innerHTML = '<tr><td colspan="6" class="dm-mono">No devices</td></tr>';
                return;
            }

            var bv = data.battery_voltage ? parseFloat(data.battery_voltage) : null;
            tbody.innerHTML = data.devices.map(function(d) {
                var isOn = d.is_on === true;
                var hasSolar = d.coefficient > 0;
                var activeMin = data.solar_period && hasSolar ? d.solar_min_volt : d.min_volt;

                // Status indicator
                var status = "";
                if (bv !== null) {
                    if (isOn) {
                        status = bv < activeMin
                            ? '<span class="amber-text">will OFF soon</span>'
                            : '<span class="teal-text">ON ✓</span>';
                    } else {
                        var effectiveMax = (data.solar_period && hasSolar && d.solar_max_volt) ? d.solar_max_volt : d.max_volt;
                  status = bv >= effectiveMax
                            ? '<span class="green-text">ready to ON</span>'
                            : '<span class="dm-text-dim">waiting ' + effectiveMax.toFixed(1) + 'V' + (data.solar_period && hasSolar ? ' ☀' : '') + '</span>';
                    }
                }

                return '<tr>' +
                    '<td class="dm-mono">' + (d.desc || d.name) + '</td>' +
                    '<td class="dm-mono amber-text">' + d.max_volt.toFixed(1) + 'V</td>' +
                    '<td class="dm-mono red-text">' + d.min_volt.toFixed(1) + 'V</td>' +
                    '<td class="dm-mono ' + (hasSolar ? 'teal-text' : 'dm-text-dim') + '">' +
                        (hasSolar ? d.solar_max_volt.toFixed(1) + 'V' : '—') + '</td>' +
                    '<td class="dm-mono ' + (hasSolar ? 'teal-text' : 'dm-text-dim') + '">' +
                        (hasSolar ? d.solar_min_volt.toFixed(1) + 'V' : '—') + '</td>' +
                    '<td class="dm-mono dm-text-dim">' + (hasSolar ? d.coefficient.toFixed(1) + 'V' : '—') + '</td>' +
                    '<td>' + status + '</td>' +
                    '</tr>';
            }).join('');
        })
        .catch(function() {});
}

document.addEventListener("DOMContentLoaded", function() {
    loadThresholds();
    setInterval(loadThresholds, 30000);
});

/* ── Analytics Charts (Chart.js) ─────────────────────────────── */
(function() {
    'use strict';

    if (typeof Chart === 'undefined') return;

    /* Chart defaults (set once) */
    Chart.defaults.color = '#8b949e';
    Chart.defaults.borderColor = '#21262d';
    Chart.defaults.font.family = 'monospace';

    /* Shared options template */
    function baseOptions() {
        return {
            responsive: true,
            maintainAspectRatio: false,
            plugins: { legend: { display: false } },
            scales: {
                x: { ticks: { color: '#8b949e', maxTicksLimit: 8 }, grid: { color: '#21262d' } },
                y: { ticks: { color: '#8b949e' }, grid: { color: '#21262d' }, beginAtZero: false }
            }
        };
    }

    /* Store chart instances so we can destroy before re-render */
    window._charts = window._charts || {};

    function destroyChart(id) {
        if (window._charts[id]) {
            window._charts[id].destroy();
            delete window._charts[id];
        }
    }

    function renderChart(id, config) {
        var canvas = document.getElementById(id);
        if (!canvas) return;
        destroyChart(id);
        window._charts[id] = new Chart(canvas.getContext('2d'), config);
    }

    /* ── PV Power line chart ─────────────────────────────────── */
    function loadPvPowerChart(hours) {
        fetch('/api/charts/inverter?hours=' + hours)
            .then(function(r) { return r.ok ? r.json() : null; })
            .then(function(data) {
                if (!data || !data.data || !data.data.length) return;
                var labels = data.data.map(function(p) { return p.time; });
                var values = data.data.map(function(p) { return p.pv_power_w; });
                renderChart('pvPowerChart', {
                    type: 'line',
                    data: {
                        labels: labels,
                        datasets: [{
                            label: 'PV Power (W)',
                            data: values,
                            borderColor: '#00d1b2',
                            backgroundColor: 'rgba(0,209,178,0.15)',
                            borderWidth: 2,
                            pointRadius: 0,
                            fill: true,
                            tension: 0.2
                        }]
                    },
                    options: baseOptions()
                });
            })
            .catch(function() {});
    }

    /* ── Battery SOC line chart (reported SOC %, never derived from voltage) ── */
    function socSeries(points) {
        var values = points.map(function(p) {
            var v = p.battery_soc;
            return (v === null || v === undefined || v === '' || !isFinite(Number(v))) ? null : Number(v);
        });
        var reported = values.filter(function(v) { return v !== null; }).length;
        return { labels: points.map(function(p) { return p.time; }), values: values, reported: reported };
    }

    function showSocEmpty(message) {
        destroyChart('battSocChart');
        var canvas = document.getElementById('battSocChart');
        var empty = document.getElementById('battSocEmpty');
        if (canvas) canvas.classList.add('is-hidden');
        if (empty) { empty.textContent = message; empty.classList.remove('is-hidden'); }
    }

    function loadBattSocChart(hours) {
        fetch('/api/charts/inverter?hours=' + hours)
            .then(function(r) { return r.ok ? r.json() : null; })
            .then(function(data) {
                if (!data || !Array.isArray(data.data)) { showSocEmpty('SOC history unavailable'); return; }
                var series = socSeries(data.data);
                if (!series.reported) { showSocEmpty('No reported SOC readings in this period'); return; }
                var canvas = document.getElementById('battSocChart');
                var empty = document.getElementById('battSocEmpty');
                if (canvas) canvas.classList.remove('is-hidden');
                if (empty) empty.classList.add('is-hidden');
                // Point colors: blue for Line Mode, amber for Invert Mode
                var pointColors = data.data.map(function(p) {
                    return p.working_mode === 'Line Mode' ? 'rgba(100,149,237,0.8)' : 'rgba(255,221,87,0.8)';
                });
                var opts = baseOptions();
                opts.scales.y.min = 0;
                opts.scales.y.max = 100;
                opts.scales.y.ticks.callback = function(v) { return v + '%'; };
                renderChart('battSocChart', {
                    type: 'line',
                    data: {
                        labels: series.labels,
                        datasets: [{
                            label: 'Battery SOC (%)',
                            data: series.values,
                            borderColor: '#ffdd57',
                            pointBackgroundColor: pointColors,
                            pointRadius: 2,
                            borderWidth: 2,
                            fill: false,
                            spanGaps: false,   // missing SOC readings stay visible as gaps
                            tension: 0.2
                        }]
                    },
                    options: opts
                });
            })
            .catch(function() { showSocEmpty('SOC history unavailable'); });
    }

    /* ── Device energy bar chart (today) ─────────────────────── */
    function loadDeviceEnergyChart() {
        fetch('/api/energy/devices/today')
            .then(function(r) { return r.ok ? r.json() : null; })
            .then(function(data) {
                if (!data || !data.devices || !data.devices.length) return;
                var labels = data.devices.map(function(d) { return d.device_name; });
                var values = data.devices.map(function(d) { return d.real_wh || 0; });
                var colors = ['#00d1b2', '#48c78e', '#ffdd57', '#ff6b6b', '#a78bfa', '#f97316'];
                renderChart('deviceEnergyChart', {
                    type: 'bar',
                    data: {
                        labels: labels,
                        datasets: [{
                            label: 'Energy (Wh)',
                            data: values,
                            backgroundColor: colors,
                            borderWidth: 0
                        }]
                    },
                    options: baseOptions()
                });
            })
            .catch(function() {});
    }

    /* ── Hourly load bar chart ───────────────────────────────── */
    function loadHourlyLoadChart(hours) {
        fetch('/api/charts/hourly-load?hours=' + hours)
            .then(function(r) { return r.ok ? r.json() : null; })
            .then(function(data) {
                if (!data || !data.data || !data.data.length) return;
                var labels = data.data.map(function(p) { return p.hour; });
                var values = data.data.map(function(p) { return p.avg_power_w; });
                renderChart('hourlyLoadChart', {
                    type: 'bar',
                    data: {
                        labels: labels,
                        datasets: [{
                            label: 'Avg Power (W)',
                            data: values,
                            backgroundColor: '#48c78e',
                            borderWidth: 0
                        }]
                    },
                    options: baseOptions()
                });
            })
            .catch(function() {});
    }

    /* ── Load all charts for a given period ──────────────────── */
    function loadAllCharts(hours) {
        loadPvPowerChart(hours);
        loadBattSocChart(hours);
        loadDeviceEnergyChart();
        loadHourlyLoadChart(hours);
    }

    /* ── Wire up time period buttons ─────────────────────────── */
    function setupPeriodButtons() {
        var btns = document.querySelectorAll('.dm-range-btn');
        btns.forEach(function(btn) {
            btn.addEventListener('click', function() {
                var hours = parseInt(btn.getAttribute('data-period'), 10);
                if (!hours) return;
                btns.forEach(function(b) { b.classList.remove('active'); });
                btn.classList.add('active');
                loadAllCharts(hours);
            });
        });
    }

    document.addEventListener('DOMContentLoaded', function() {
        setupPeriodButtons();
        loadAllCharts(24);
    });
})();

/* ── Weather Charts ─────────────────────────────────────── */
function loadWeatherCharts(hours) {
    if (typeof Chart === 'undefined') return;
    fetch('/api/charts/weather?hours=' + (hours || 24))
        .then(function(r) { return r.ok ? r.json() : null; })
        .then(function(data) {
            if (!data || !data.data || !data.data.length) return;
            var labels = data.data.map(function(d) {
                return new Date(d.time).toLocaleTimeString([], {hour:'2-digit', minute:'2-digit'});
            });
            var temps = data.data.map(function(d) { return d.temp; });
            var hums = data.data.map(function(d) { return d.humidity; });
            var chartOpts = {
                responsive: true,
                maintainAspectRatio: false,
                plugins: { legend: { display: false } },
                scales: {
                    x: { ticks: { color: '#8b949e', maxTicksLimit: 8 }, grid: { color: '#21262d' } },
                    y: { ticks: { color: '#8b949e' }, grid: { color: '#21262d' }, beginAtZero: false }
                }
            };
            // Temperature chart
            var tc = document.getElementById('tempChart');
            if (tc) {
                if (window._charts && window._charts.temp) window._charts.temp.destroy();
                if (!window._charts) window._charts = {};
                window._charts.temp = new Chart(tc.getContext('2d'), {
                    type: 'line',
                    data: {
                        labels: labels,
                        datasets: [{ data: temps, borderColor: '#ff6b6b',
                            backgroundColor: 'rgba(255,107,107,0.1)',
                            borderWidth: 2, pointRadius: 0, tension: 0.4, fill: true }]
                    },
                    options: Object.assign({}, chartOpts)
                });
            }
            // Humidity chart
            var hc = document.getElementById('humidityChart');
            if (hc) {
                if (window._charts && window._charts.humidity) window._charts.humidity.destroy();
                window._charts.humidity = new Chart(hc.getContext('2d'), {
                    type: 'line',
                    data: {
                        labels: labels,
                        datasets: [{ data: hums, borderColor: '#a78bfa',
                            backgroundColor: 'rgba(167,139,250,0.1)',
                            borderWidth: 2, pointRadius: 0, tension: 0.4, fill: true }]
                    },
                    options: Object.assign({}, chartOpts)
                });
            }
        })
        .catch(function() {});
}

document.addEventListener('DOMContentLoaded', function() {
    loadWeatherCharts(24);
});
