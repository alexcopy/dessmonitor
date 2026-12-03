'use strict';

// Regressions for the operator UI defect pass (dev-environment acceptance findings):
//  1. offline/unavailable Tuya loads are never shown as a green ON or counted as active
//  2. control-pipeline "degraded" is separated from telemetry/device health, with operator labels
//  5. summary card and Sensors panel share one water-temperature selection rule

const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');

const source = fs.readFileSync(path.join(__dirname, '..', 'app/web/static/dashboard.js'), 'utf8');

function element() {
    const classes = new Set();
    const el = {
        children: [], textContent: '', className: '', style: {}, dataset: {}, title: '',
        classList: {
            add(name) { classes.add(name); },
            remove(name) { classes.delete(name); },
            toggle(name, force) {
                const on = force === undefined ? !classes.has(name) : !!force;
                if (on) { classes.add(name); } else { classes.delete(name); }
                return on;
            },
            contains(name) { return classes.has(name); }
        },
        appendChild(child) { this.children.push(child); return child; },
        setAttribute(name, value) { this[name] = value; }, addEventListener() {}
    };
    Object.defineProperty(el, 'textContent', {
        get() { return el._text || ''; },
        set(value) { el._text = String(value); el.children = []; }
    });
    return el;
}

function textOf(node) {
    return String(node.textContent || '') + ((node.children && node.children.length)
        ? node.children.map(textOf).join('') : '');
}

function findAll(node, predicate, out = []) {
    if (predicate(node)) { out.push(node); }
    (node.children || []).forEach(child => findAll(child, predicate, out));
    return out;
}

const NOW = Date.parse('2026-12-03T12:00:00Z');
class FixedDate extends Date {
    constructor(...args) { super(...(args.length ? args : [NOW])); }
    static now() { return NOW; }
}

async function render(data) {
    const elements = {};
    let ready;
    const get = id => elements[id] || (elements[id] = element());
    const document = {
        readyState: 'loading', hidden: false, getElementById: get,
        createElement: () => element(),
        createTextNode: value => ({children: [], textContent: String(value)}),
        addEventListener(name, callback) { if (name === 'DOMContentLoaded') ready = callback; }
    };
    const window = {addEventListener() {}, location: {}, dmNavHealth: {update() { elements['nav-status-badge'].textContent = 'API OK'; }}};
    const context = {
        document, window,
        fetch: async () => ({status: 200, ok: true, json: async () => data}),
        AbortController: class { abort() {} },
        setTimeout: () => ({}), clearTimeout() {},
        Date: FixedDate, Math, Number, String, JSON, isNaN, console, Infinity
    };
    vm.runInNewContext(source, context);
    if (data !== undefined) {
        ready();
        await new Promise(resolve => setImmediate(resolve));
        await new Promise(resolve => setImmediate(resolve));
    }
    return {elements, model: window.dessmonitorDashboardModel};
}

const fresh = '2026-12-03T11:59:30Z';
const old = '2026-12-03T11:35:00Z';

function load(overrides) {
    return Object.assign({
        load_id: 'l', display_name: 'Load', configured_load_watts: 1000, observed_power_w: 900,
        currently_on: true, status: 'healthy', freshness: 'fresh', observed_at: fresh,
        communication_status: 'online', roles: ['switch']
    }, overrides);
}

function snapshotData(loads, extra = {}) {
    return Object.assign({
        status: 'degraded', warnings: ['control-state-snapshot-degraded'],
        snapshot: Object.assign({
            created_at: fresh, loads, sensors: [],
            inverter: [{received_at: fresh, observed_at: null, working_mode: 'Line Mode'}],
            warnings: ['missing-policy-decision', 'missing-command-proposal',
                'missing-safety-gate-result', 'missing-execution-eligibility']
        }, extra)
    });
}

/* ---- 1. offline Tuya loads ------------------------------------------------ */

test('effective load state: offline or unavailable is never ON; unknown is never OFF', async () => {
    const {model} = await render();
    const eff = model.effectiveLoadState;
    assert.equal(eff(load({})).state, 'on');
    assert.equal(eff(load({currently_on: false})).state, 'off');
    const offline = eff(load({communication_status: 'offline', status: 'unavailable', freshness: 'unavailable',
        observed_at: old}));
    assert.equal(offline.state, 'offline');
    assert.equal(offline.lastKnown, 'on');
    assert.equal(offline.lastKnownAt, old);
    assert.equal(eff(load({freshness: 'unavailable'})).state, 'unknown');
    assert.equal(eff(load({status: 'unavailable'})).state, 'unknown');
    assert.equal(eff(load({currently_on: null})).state, 'unknown');
    assert.equal(eff(load({currently_on: false, freshness: 'unavailable'})).state, 'unknown');
    assert.equal(eff(load({freshness: 'stale'})).state, 'on', 'stale-but-communicating keeps its state');
});

test('offline loads render OFFLINE with last-known state and are excluded from ON counts and totals', async () => {
    const loads = [
        load({load_id: 'a', display_name: 'Boiler', observed_power_w: 1395}),
        load({load_id: 'b', display_name: 'Pump', communication_status: 'offline', status: 'unavailable',
            freshness: 'unavailable', observed_power_w: null, configured_load_watts: 180, observed_at: old}),
        load({load_id: 'c', display_name: 'Lights', currently_on: null, freshness: 'unavailable',
            observed_power_w: null, observed_at: null}),
        load({load_id: 'd', display_name: 'Heater', currently_on: false, observed_power_w: 0})
    ];
    const {elements} = await render(snapshotData(loads));
    const rows = elements['loads-table-body'].children;
    assert.equal(rows.length, 4);
    const stateText = rows.map(r => textOf(r.children[1]));
    assert.match(stateText[0], /^ON/);
    assert.match(stateText[1], /^OFFLINE/);
    assert.match(stateText[1], /last known ON · 25m ago/);
    assert.match(stateText[2], /^UNKNOWN/);
    assert.match(stateText[3], /^OFF/);
    const greenOn = findAll(rows[1], n => n.className === 'dm-state-on');
    assert.equal(greenOn.length, 0, 'offline row must not carry the green ON pill');
    assert.equal(findAll(rows[1], n => n.className === 'dm-state-unknown').length, 1);
    assert.equal(rows[1].dataset.currentState, 'unknown');
    assert.equal(elements['loads-on-badge'].textContent, '1 ON');
    assert.equal(elements['loads-off-badge'].textContent, '1 OFF');
    assert.equal(elements['loads-unknown-badge'].textContent, '2 UNK');
    assert.equal(elements['total-load-watts'].textContent, '1395 W', 'offline cached watts excluded');
    assert.equal(elements['mini-loads'].textContent, '1 / 4');
});

/* ---- 2. control pipeline vs telemetry vs device health --------------------- */

test('pipeline not attached alone is reported as monitoring-only, not as a failure', async () => {
    const {model} = await render();
    const health = model.classifySystemHealth(snapshotData([load({})]));
    assert.equal(health.pipeline, 'not-attached');
    assert.equal(health.inverter, 'fresh');
    assert.deepEqual({...health.badge}, {label: 'OK', cls: 'ok'});
    assert.match(health.lines[2].text, /^Control pipeline: not attached — monitoring only/);
    assert.match(health.lines[2].text, /no safety-gate result/);
});

test('real failures keep a warning or error badge', async () => {
    const {model} = await render();
    const blocked = model.classifySystemHealth(snapshotData([load({})], {
        warnings: ['safety-gate-blocked', 'missing-policy-decision']}));
    assert.deepEqual({...blocked.badge}, {label: 'Blocked', cls: 'error'});
    const review = model.classifySystemHealth(snapshotData([load({})], {warnings: ['review-required']}));
    assert.equal(review.badge.label, 'Degraded');
    const tuya = model.classifySystemHealth(snapshotData([load({communication_status: 'offline'})]));
    assert.equal(tuya.badge.label, 'Degraded');
    assert.match(tuya.lines[1].text, /0 of 1 reporting, 1 offline/);
    const stale = model.classifySystemHealth(snapshotData([load({})], {
        inverter: [{received_at: '2026-12-03T11:46:00Z'}]}));
    assert.equal(stale.badge.label, 'Degraded');
    assert.match(stale.lines[0].text, /stale/);
    const none = model.classifySystemHealth(snapshotData([load({})], {inverter: []}));
    assert.deepEqual({...none.badge}, {label: 'No inverter data', cls: 'error'});
});

test('dashboard shows operator labels instead of raw internal reason codes', async () => {
    const {elements} = await render(snapshotData([load({})]));
    const strip = textOf(elements['warnings-body']);
    assert.doesNotMatch(strip, /control-state-snapshot-degraded|missing-policy-decision/);
    assert.match(strip, /Inverter telemetry: current/);
    assert.match(strip, /Device communication: all 1 devices reporting/);
    assert.match(strip, /Control pipeline: not attached/);
    assert.match(elements['warnings-body'].title, /control-state-snapshot-degraded/, 'raw codes kept for diagnostics');
    assert.equal(elements['nav-status-badge'].textContent, 'API OK');
});

/* ---- 5. shared water-temperature selection ---------------------------------- */

test('fresh valid water reading wins over an earlier cached one; summary and panel agree', async () => {
    const sensors = [
        {sensor_id: 'tank', display_name: 'Tank', metric: 'water_temperature', value: 11.2, unit: 'celsius',
            freshness: 'stale', status: 'cached'},
        {sensor_id: 'pond', display_name: 'Pond', metric: 'water_temperature', value: 7.4, unit: 'celsius',
            freshness: 'fresh', status: 'valid'}
    ];
    const {elements, model} = await render(snapshotData([load({})], {sensors}));
    assert.equal(model.selectWaterTemperatureSensor(sensors).sensor_id, 'pond');
    const rows = elements['sensors-panel'].children;
    const marked = rows.filter(r => r.dataset.summarySource === 'water-temperature');
    assert.equal(marked.length, 1);
    assert.equal(textOf(marked[0].children[2]), '7.4°C');
    assert.equal(elements['mini-watertemp'].textContent, '7.4°C');
});

test('with no usable water reading the summary shows the selected sensor unavailable state', async () => {
    const sensors = [{sensor_id: 'pond', display_name: 'Pond', metric: 'water_temperature', value: null,
        unit: 'celsius', freshness: 'unavailable', status: 'unavailable'}];
    const {elements} = await render(snapshotData([load({})], {sensors}));
    assert.equal(elements['mini-watertemp'].textContent, '—');
    assert.match(elements['mini-watertemp'].className, /neutral/);
    assert.equal(elements['sensors-panel'].children[0].dataset.summarySource, 'water-temperature');
});
