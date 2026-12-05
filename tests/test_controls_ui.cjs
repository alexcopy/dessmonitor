'use strict';

const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const root = path.resolve(__dirname, '..');
const source = fs.readFileSync(path.join(root, 'app/web/static/controls.js'), 'utf8');

function element(tag) {
    return {
        tag, children: [], style: {}, className: '', _text: '',
        set textContent(value) { this._text = String(value); this.children = []; },
        get textContent() { return this._text + this.children.map(child => child.textContent).join(''); },
        appendChild(child) {
            if (child.tag === '#fragment') this.children.push(...child.children);
            else this.children.push(child);
            return child;
        },
        replaceChildren(...children) { this._text = ''; this.children = children; }
    };
}

function setup(fetchImpl, initialStore = {}, withCharts = false) {
    const handlers = {};
    const timers = [];
    const values = { ...initialStore };
    const elements = {};
    for (const id of ['loadStatus', 'sourceChangesCount', 'solarRangeLabel', 'gridRangeLabel', 'sourceRangeLabel', 'kpi-mode', 'kpi-mode-changes']) {
        elements[id] = { textContent: '', style: {} };
    }
    elements.telemetryGapSummary = { textContent: '' };
    elements.telemetryGapDetails = { hidden: true };
    elements.telemetryGapList = element('ul');
    const chartInstances = [];
    if (withCharts) {
        for (const id of ['outputChart', 'pvChart', 'sourceChart']) elements[id] = element('canvas');
    }
    for (const id of ['eventsBody', 'significantEventsBody', 'events-count', 'significant-events-count']) {
        elements[id] = element(id);
    }
    const buttons = [1, 2, 7].map(days => {
        const classes = new Set();
        return {
            dataset: { days: String(days) }, classes,
            classList: {
                add: value => classes.add(value), remove: value => classes.delete(value),
                toggle: (value, enabled) => enabled ? classes.add(value) : classes.delete(value)
            },
            addEventListener: (_event, fn) => { buttons.find(b => b.dataset.days === String(days)).click = fn; }
        };
    });
    const document = {
        hidden: false,
        getElementById: id => elements[id] || null,
        createElement: tag => element(tag),
        createDocumentFragment: () => element('#fragment'),
        querySelectorAll: () => buttons,
        addEventListener: (event, fn) => { handlers[event] = fn; }
    };
    const context = {
        document, fetch: fetchImpl, Date, Number, Array, String, Object, parseInt,
        AbortController, setTimeout, clearTimeout,
        sessionStorage: { getItem: k => values[k] ?? null, setItem: (k, v) => { values[k] = v; } },
        setInterval: (fn, ms) => { timers.push({ fn, ms }); },
    };
    if (withCharts) {
        context.Chart = function (canvas, config) {
            this.canvas = canvas; this.data = config.data; this.options = config.options; this.config = config;
            this.updates = 0; this.destroys = 0; chartInstances.push(this);
        };
        context.Chart.prototype.update = function () { this.updates++; };
        context.Chart.prototype.destroy = function () { this.destroys++; };
    }
    vm.runInNewContext(source, context);
    handlers.DOMContentLoaded();
    return { handlers, timers, elements, buttons, values, document, chartInstances };
}
const tick = () => new Promise(resolve => setImmediate(resolve));
const payload = () => ({ observations: [{ time: new Date().toISOString(), working_mode: 'Line Mode' }], transitions: [], summary_24h: {} });
const response = data => ({ ok: true, json: async () => data });

test('initial request is 24h and selected range is requested on change and refresh', async () => {
    const calls = [];
    const fetcher = async url => { calls.push(url); return response(payload()); };
    const ui = setup(fetcher);
    await tick();
    assert.equal(calls[0], '/api/charge/history?days=1');
    assert.equal(ui.timers[0].ms, 60000);
    ui.buttons[1].click(); await tick();
    assert.equal(calls[1], '/api/charge/history?days=2');
    assert.equal(ui.values['controls.days'], '2');
    ui.buttons[2].click(); await tick();
    assert.equal(calls[2], '/api/charge/history?days=7');
    assert.equal(ui.values['controls.days'], '7');
    assert.equal(ui.elements.solarRangeLabel.textContent, '7 days');
    ui.timers[0].fn();
    await tick();
    assert.equal(calls[3], '/api/charge/history?days=7');
    assert.equal(ui.elements.solarRangeLabel.textContent, '7 days');
    assert.match(ui.elements.loadStatus.textContent, /Updated/);
    const reloaded = setup(fetcher, ui.values);
    await tick();
    assert.ok(reloaded.buttons[2].classes.has('active'));
    assert.equal(reloaded.elements.solarRangeLabel.textContent, '7 days');
    assert.equal(calls[4], '/api/charge/history?days=7');
});

test('24-hour summary remains fixed when the selected observation range changes', async () => {
    const calls = [];
    const fetcher = async url => {
        calls.push(url);
        const days = Number(url.split('=')[1]);
        const observations = Array.from({length: days * 2}, (_, index) => row(5 + index));
        return response({observations, transitions: [], summary_24h: {
            output_mode_changes: 6, line_to_invert: 3, invert_to_line: 3,
            charger_source_changes: 2, shortest_observed_dwell: 60, median_observed_dwell: 120
        }});
    };
    const ui = setup(fetcher);
    await tick();
    assert.equal(ui.elements['kpi-mode-changes'].textContent, 6);
    ui.buttons[2].click(); await tick();
    assert.equal(calls[1], '/api/charge/history?days=7');
    assert.equal(ui.elements['kpi-mode-changes'].textContent, 6);
});

test('failures and malformed responses retain data and show a retry message', async () => {
    let calls = 0;
    const ui = setup(async () => {
        calls++;
        if (calls === 2) throw new Error('private details');
        if (calls === 3) return response({ observations: 'bad', transitions: [], summary_24h: {} });
        return response(payload());
    });
    await tick();
    assert.equal(ui.elements['kpi-mode'].textContent, 'Line Mode');
    ui.timers[0].fn(); await tick();
    assert.match(ui.elements.loadStatus.textContent, /last successful results/);
    assert.doesNotMatch(ui.elements.loadStatus.textContent, /private details/);
    assert.equal(ui.elements['kpi-mode'].textContent, 'Line Mode');
    ui.timers[0].fn(); await tick();
    assert.match(ui.elements.loadStatus.textContent, /Refresh failed/);
    ui.timers[0].fn(); await tick();
    assert.match(ui.elements.loadStatus.textContent, /Updated/);
});

test('slow requests do not overlap; hidden pages refresh when visible', async () => {
    let finish, calls = 0;
    const ui = setup(() => {
        calls++;
        return calls === 1 ? new Promise(resolve => { finish = resolve; }) : Promise.resolve(response(payload()));
    });
    ui.timers[0].fn();
    assert.equal(calls, 1);
    finish(response(payload())); await tick();
    ui.document.hidden = true; ui.timers[0].fn();
    assert.equal(calls, 1);
    ui.document.hidden = false; ui.handlers.visibilitychange(); await tick();
    assert.equal(calls, 2);
});

test('changing range during a request aborts and queues one request for the latest range', async () => {
    let active = 0, maxActive = 0;
    const calls = [];
    const ui = setup((url, options) => {
        calls.push(url); active++; maxActive = Math.max(maxActive, active);
        if (calls.length === 1) return new Promise((resolve, reject) => {
            options.signal.addEventListener('abort', () => { active--; reject(new Error('aborted')); }, {once:true});
        });
        active--;
        return Promise.resolve(response(payload()));
    });
    ui.buttons[1].click();
    await tick(); await tick();
    assert.deepEqual(calls, ['/api/charge/history?days=1', '/api/charge/history?days=2']);
    assert.equal(maxActive, 1);
});

test('charts update in place instead of being destroyed and recreated', async () => {
    const ui = setup(async () => response(payload()), {}, true);
    await tick();
    assert.equal(ui.chartInstances.length, 3);
    assert.ok(ui.chartInstances.every(chart => chart.updates === 0));
    ui.timers[0].fn(); await tick();
    assert.equal(ui.chartInstances.length, 3);
    assert.ok(ui.chartInstances.every(chart => chart.updates === 1 && chart.destroys === 0));
});

test('one telemetry gap breaks all chart tracks and preserves genuine zero PV', async () => {
    const t0 = Date.now() - 35 * 60000;
    const observations = [
        row(20, {time: new Date(t0).toISOString(), pv_power_w: 120, working_mode: 'Line Mode'}),
        row(19, {time: new Date(t0 + 60000).toISOString(), pv_power_w: 80, working_mode: 'Line Mode'}),
        row(3, {time: new Date(t0 + 26 * 60000).toISOString(), pv_power_w: 0, working_mode: 'Invert Mode'})
    ];
    const ui = setup(async () => response(history(observations)), {}, true);
    await tick();
    assert.equal(ui.chartInstances.length, 3);
    const breakX = t0 + 60001;
    const [output, pv, source] = ui.chartInstances;
    for (const dataset of output.data.datasets.slice(0, 2)) {
        assert.ok(dataset.data.some(point => point.x === breakX && point.y === null));
    }
    assert.ok(pv.data.datasets[0].data.some(point => point.x === breakX && point.y === null));
    assert.ok(source.data.datasets[0].data.some(point => point.x === breakX && point.y === null));
    assert.ok(pv.data.datasets[0].data.some(point => point.x === t0 + 26 * 60000 && point.y === 0),
        'a measured zero remains distinguishable from a missing-data null');
    const chartGaps = ui.chartInstances.map(chart => chart.options.plugins.telemetryGaps.gaps);
    assert.deepEqual(chartGaps[0], chartGaps[1]);
    assert.deepEqual(chartGaps[1], chartGaps[2]);
    assert.match(ui.elements.telemetryGapSummary.textContent, /1 interval/);
    assert.equal(ui.elements.telemetryGapDetails.hidden, false);
    assert.match(ui.elements.telemetryGapList.children[0].textContent, /No saved samples/);
    assert.match(ui.elements.telemetryGapList.children[0].textContent, /Connection status unknown/);
    assert.match(ui.elements.telemetryGapList.children[0].textContent, /25 min 0 s/);
    const html = fs.readFileSync(path.join(root, 'app/web/templates/controls.html'), 'utf8');
    assert.match(html, /href="\/controls\/decisions#operational-events"/);
});

test('routine 5 and 15 minute checkpoint spacing is not marked as telemetry loss', async () => {
    const t0 = Date.now() - 30 * 60000;
    const observations = [
        row(30, {time: new Date(t0).toISOString(), pv_power_w: 120, working_mode: 'Line Mode'}),
        row(25, {time: new Date(t0 + 5 * 60000).toISOString(), pv_power_w: 100, working_mode: 'Invert Mode'}),
        row(10, {time: new Date(t0 + 20 * 60000).toISOString(), pv_power_w: 0, working_mode: 'Line Mode'}),
        row(5, {time: new Date(t0 + 25 * 60000).toISOString(), pv_power_w: 0, working_mode: 'Invert Mode'})
    ];
    const ui = setup(async () => response(history(observations)), {}, true);
    await tick();
    assert.equal(ui.chartInstances[0].options.plugins.telemetryGaps.gaps.length, 0);
    assert.match(ui.elements.telemetryGapSummary.textContent, /No long gaps/);
    assert.equal(ui.elements.telemetryGapDetails.hidden, true);
});

test('wide transition table has a keyboard accessible horizontal scroll region', () => {
    const html = fs.readFileSync(path.join(root, 'app/web/templates/controls.html'), 'utf8');
    const css = fs.readFileSync(path.join(root, 'app/web/static/controls.css'), 'utf8');
    assert.match(html, /dm-events-scroll[^>]*tabindex="0"[^>]*role="region"/);
    assert.match(css, /\.dm-events-scroll\s*\{[^}]*overflow-x:\s*auto/s);
    assert.match(css, /\.dm-events-scroll \.dm-table\s*\{[^}]*width:\s*max-content/s);
});

function row(minutesAgo, fields = {}) {
    return { time: new Date(Date.now() - minutesAgo * 60000).toISOString(),
        charger_priority: 'solar_only', working_mode: 'Line Mode', battery_soc: 50,
        battery_voltage: 25.4, pv_power_w: 100, output_power_w: 300, ...fields };
}
const history = observations => ({ observations, transitions: [], summary_24h: {} });
const cell = (ui, table, rowIndex, cellIndex) => ui.elements[table].children[rowIndex].children[cellIndex].textContent;

test('historical source, mode, SOC and voltage thresholds create independent significant events', async () => {
    const rows = [row(100), row(90, {charger_priority: 'solar_priority'}),
        row(80, {charger_priority: 'solar_priority', working_mode: 'Invert Mode'}),
        row(70, {charger_priority: 'solar_priority', working_mode: 'Invert Mode', battery_soc: 55}),
        row(60, {charger_priority: 'solar_priority', working_mode: 'Invert Mode', battery_soc: 55, battery_voltage: 25.7})];
    const ui = setup(async () => response(history(rows)));
    await tick();
    assert.equal(ui.elements['significant-events-count'].textContent, '5 events');
    assert.equal(ui.elements['events-count'].textContent, '1 transition');
    assert.equal(cell(ui, 'significantEventsBody', 0, 4), '25.7 V');
    assert.equal(cell(ui, 'significantEventsBody', 1, 3), '55%');
    assert.equal(cell(ui, 'significantEventsBody', 2, 2), 'Invert Mode');
    assert.equal(cell(ui, 'significantEventsBody', 3, 1), 'Solar priority');
    assert.equal(ui.elements.significantEventsBody.children[3].children[1].children[0].style.color, '#ffca28');
    assert.equal(ui.elements.significantEventsBody.children[1].children[3].style.color, 'var(--amber)');
    assert.equal(cell(ui, 'eventsBody', 0, 1), 'Line Mode → Invert Mode');
});

test('small and PV-only changes accumulate against the last event with exact decimal boundary', async () => {
    const rows = [row(80), row(70, {battery_soc: 52, battery_voltage: 25.5, pv_power_w: 900}),
        row(60, {battery_soc: 54, battery_voltage: 25.6, pv_power_w: 5}),
        row(50, {battery_soc: 54, battery_voltage: 25.7, pv_power_w: 12})];
    const ui = setup(async () => response(history(rows)));
    await tick();
    assert.equal(ui.elements['significant-events-count'].textContent, '2 events');
    assert.equal(cell(ui, 'significantEventsBody', 0, 4), '25.7 V');
    assert.equal(cell(ui, 'significantEventsBody', 0, 5), '12 W');
    assert.equal(cell(ui, 'significantEventsBody', 0, 6), '…');
    assert.equal(cell(ui, 'significantEventsBody', 1, 6), '30 min');
    assert.equal(cell(ui, 'eventsBody', 0, 0), 'No observed output-mode transitions in this period.');
});

test('missing or malformed SOC and voltage do not fabricate events', async () => {
    const rows = [row(30), row(20, {battery_soc: null, battery_voltage: null}),
        row(10, {battery_soc: 'bad', battery_voltage: 'bad'}), row(5)];
    const ui = setup(async () => response(history(rows)));
    await tick();
    assert.equal(ui.elements['significant-events-count'].textContent, '1 event');
    assert.equal(cell(ui, 'significantEventsBody', 0, 3), '50%');
});

test('rounded values determine significance and missing readings remain unknown after a mode change', async () => {
    const rows = [row(40, {battery_soc: 50.4, battery_voltage: 25.41}),
        row(30, {battery_soc: 54.4, battery_voltage: 25.64}),
        row(20, {battery_soc: 54.6, battery_voltage: 25.64}),
        row(10, {working_mode: 'Invert Mode', battery_soc: null, battery_voltage: null})];
    const ui = setup(async () => response(history(rows)));
    await tick();
    assert.equal(ui.elements['significant-events-count'].textContent, '3 events');
    assert.equal(cell(ui, 'significantEventsBody', 0, 3), '—');
    assert.equal(cell(ui, 'significantEventsBody', 0, 4), '—');
    assert.equal(cell(ui, 'significantEventsBody', 1, 3), '55%');
    assert.equal(cell(ui, 'significantEventsBody', 1, 4), '25.6 V');
});

test('both tables filter the selected range and refresh without duplicate rows', async () => {
    let rows = [row(1800), row(1790, {working_mode:'Invert Mode'}), row(60, {working_mode:'Invert Mode'}),
        row(50, {working_mode:'Line Mode', battery_soc:55})];
    const ui = setup(async () => response(history(rows)));
    await tick();
    assert.equal(ui.elements['significant-events-count'].textContent, '2 events');
    assert.equal(ui.elements['events-count'].textContent, '1 transition');
    ui.buttons[1].click();
    await tick();
    assert.equal(ui.elements['significant-events-count'].textContent, '3 events');
    assert.equal(ui.elements['events-count'].textContent, '2 transitions');
    rows = [...rows, row(10, {working_mode:'Invert Mode', battery_soc:55})];
    ui.timers[0].fn(); await tick();
    assert.equal(ui.elements['significant-events-count'].textContent, '4 events');
    assert.equal(ui.elements['events-count'].textContent, '3 transitions');
    ui.timers[0].fn(); await tick();
    assert.equal(ui.elements.significantEventsBody.children.length, 4);
    assert.equal(ui.elements.eventsBody.children.length, 3);
});

test('failed refresh retains both tables and empty history shows both empty states', async () => {
    let calls = 0;
    const ui = setup(async () => {
        calls++;
        if (calls === 2) throw Error('offline');
        return response(history(calls === 1 ? [row(20), row(10, {working_mode:'Invert Mode'})] : []));
    });
    await tick();
    const before = [ui.elements.eventsBody.textContent, ui.elements.significantEventsBody.textContent];
    ui.timers[0].fn(); await tick();
    assert.deepEqual([ui.elements.eventsBody.textContent, ui.elements.significantEventsBody.textContent], before);
    ui.timers[0].fn(); await tick();
    assert.equal(ui.elements['significant-events-count'].textContent, '0 events');
    assert.equal(ui.elements.significantEventsBody.textContent, 'No significant changes in this period.');
    assert.equal(ui.elements.eventsBody.textContent, 'No observed output-mode transitions in this period.');
});

test('compact template shows changes before advanced transitions, with unique table IDs', () => {
    const html = fs.readFileSync(path.join(root, 'app/web/templates/controls.html'), 'utf8');
    assert.ok(html.indexOf('id="significantEventsTable"') < html.indexOf('id="controls-advanced-details"'));
    assert.ok(html.indexOf('id="controls-advanced-details"') < html.indexOf('id="eventsTable"'));
    for (const id of ['eventsTable', 'eventsBody', 'events-count', 'significantEventsTable', 'significantEventsBody', 'significant-events-count']) {
        assert.equal((html.match(new RegExp(`id="${id}"`, 'g')) || []).length, 1);
    }
});

// Real page load path: plot shading and the gap summary must agree.
test('idle-like intervals up to 60 min do not show a storage gap, but active and longer gaps do', async () => {
    const idle = {output_priority_raw:'Utility', battery_voltage:26.0, battery_current_chg:0, pv_power_w:0};
    for (const [interval, change, expected] of [[30, {}, 0], [60, {}, 0], [61, {}, 1], [30, {battery_current_chg:2}, 1]]) {
        const now = Date.now();
        const rows = [row(0, {...idle, time:new Date(now-(interval+2)*60000).toISOString()}),
            row(0, {...idle, ...change, time:new Date(now-2*60000).toISOString()})];
        const ui = setup(async () => response(history(rows)), {}, true);
        await tick();
        assert.equal(ui.chartInstances.length, 3);
        assert.ok(ui.chartInstances.every(c=>c.options.plugins.telemetryGaps.gaps.length===expected));
        assert.equal(ui.elements.telemetryGapDetails.hidden, expected===0);
        assert.equal(ui.chartInstances[0].data.datasets[0].data.length, expected ? 3 : 2);
    }
});
