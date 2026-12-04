'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');

const src = fs.readFileSync(path.join(__dirname, '../app/web/static/controls_power_insights.js'), 'utf8');
const sandbox = {window: {}, Date, Number};
vm.runInNewContext(src, sandbox, {filename: 'controls_power_insights.js'});
const insights = sandbox.window.dessmonitorPowerInsights._test;

function row(t, vals = {}) {
    return {time: new Date(t).toISOString(), output_priority_raw:'Utility', working_mode:'Line Mode',
        charger_priority:'solar_only', output_power_w:250, pv_power_w:100, battery_voltage:25.8, ...vals};
}

test('reported output priority is not charger source or working mode', () => {
    assert.equal(insights.classifyPriority('UTI'), 'utility');
    assert.equal(insights.classifyPriority('Grid First'), 'utility');
    assert.equal(insights.classifyPriority('SBU'), 'sbu');
    assert.equal(insights.classifyPriority('SOL'), 'solar');
    assert.equal(insights.classifyPriority('priority-1'), 'unknown');
    assert.equal(insights.classifyPriority('Solar only'), 'unknown', 'charger source is not output priority');
    assert.equal(insights.classifyMode('Line Mode'), 'line');
    assert.equal(insights.classifyMode('Invert Mode'), 'invert');
    assert.equal(insights.classifyCharger('solar_only'), 'solar_only');
});

test('stored Utility priority with Solar-only charging never becomes Solar power to load', () => {
    const now = Date.now();
    const series = [row(now - 10 * 60000), row(now - 5 * 60000, {output_power_w:400, pv_power_w:0})];
    const result = insights.summaryByPriority(series, 1, now);
    const utility = result.find(x => x.priority === 'utility');
    assert.equal(utility.samples, 2);
    assert.equal(utility.mode, 'line');
    assert.equal(utility.loadSum / utility.loadSamples, 325);
    assert.equal(utility.loadPeak, 400);
    assert.equal(result.find(x => x.priority === 'sbu').samples, 0);
    assert.equal(result.find(x => x.priority === 'solar').samples, 0);
});

test('SBU and Solar modes are shown only from explicit reported output-priority values', () => {
    const now = Date.now();
    const series = [row(now - 10*60000, {output_priority_raw:'SBU', working_mode:'Invert Mode', output_power_w:800}),
        row(now - 5*60000, {output_priority_raw:'Solar', working_mode:'Line Mode', output_power_w:300}),
        row(now - 2*60000, {output_priority_raw:'priority-1', working_mode:'Line Mode', output_power_w:null})];
    const result = insights.summaryByPriority(series, 1, now);
    assert.equal(result.find(x => x.priority === 'sbu').loadPeak, 800);
    assert.equal(result.find(x => x.priority === 'solar').loadPeak, 300);
    const unknown = result.find(x => x.priority === 'unknown');
    assert.equal(unknown.samples, 1);
    assert.equal(unknown.loadSamples, 0);
    assert.equal(unknown.loadPeak, null);
});

test('20+ minute storage gap remains UNKNOWN; no painted fake mode interval', () => {
    const now = Date.now();
    const series = [row(now - 50*60000), row(now - 5*60000)];
    const result = insights.segmentsFor(series, 1, now, r => insights.classifyMode(r.working_mode));
    assert.equal(result.segments.length, 0);
    assert.equal(result.longGaps, 1);
    const plot = insights.chartPoints(series, 1, now, 'battery_voltage');
    assert.equal(plot.length, 3);
    assert.equal(plot[1].y, null);
});

test('short adjacent samples permit a labelled *indicative* timeline span', () => {
    const now = Date.now();
    const series = [row(now - 15*60000), row(now - 10*60000),
        row(now - 5*60000, {working_mode:'Invert Mode'})];
    const result = insights.segmentsFor(series, 1, now, r => insights.classifyMode(r.working_mode));
    assert.equal(result.segments.length, 1);
    assert.equal(result.segments[0].key, 'line');
    assert.equal(result.segments[0].end - result.segments[0].start, 10*60000);
});

test('voltage trend retains zeros where valid and rejects null or corrupt power', () => {
    const now = Date.now();
    const series = [row(now - 10*60000, {output_power_w:0}),
        row(now - 5*60000, {output_power_w:-30})];
    const points = insights.chartPoints(series, 1, now, 'output_power_w');
    assert.equal(points[0].y, 0);
    assert.equal(points[1].y, null);
});

test('complete operator panel renders separate priority/mode/load with no duplicate fetch', () => {
    const ids = ['power-priority-value','power-operating-value','power-load-value','power-pv-value',
        'power-charger-value','power-last-value','power-receipt-caveat','power-load-percent',
        'power-lane-operating','power-lane-priority','power-lane-charger',
        'power-mode-gap-note','power-priority-gap-note','power-charger-gap-note',
        'power-range-start','power-range-mid','power-range-end','power-load-by-priority',
        'power-sample-count','powerVoltageChart','powerWattsChart','power-chart-fallback'];
    function element() {return {style:{},children:[],replaceChildren(){this.children=[];},
        appendChild(child){this.children.push(child);},textContent:'',className:''};}
    const elems = Object.fromEntries(ids.map(id => [id,element()]));
    let created = 0;
    sandbox.document = {getElementById(id){return elems[id] || null;},createElement(){return element();}};
    sandbox.window.Chart = function (_canvas, config) {created++; this.data = config.data; this.options = config.options;};
    const now = Date.now();
    sandbox.window.dessmonitorPowerInsights.render({days:1,observations:[
        row(now - 10*60000,{output_priority_raw:'SBU',working_mode:'Invert Mode',output_power_w:350,pv_power_w:100}),
        row(now - 5*60000,{output_priority_raw:'SBU',working_mode:'Invert Mode',output_power_w:475,pv_power_w:230})
    ]});
    assert.equal(elems['power-priority-value'].textContent,'SBU');
    assert.equal(elems['power-operating-value'].textContent,'Invert Mode');
    assert.equal(elems['power-load-value'].textContent,'475 W');
    assert.equal(elems['power-load-percent'].textContent,'Rated-load percentage: not reported');
    assert.equal(elems['power-pv-value'].textContent,'230 W');
    assert.equal(elems['power-charger-value'].textContent,'Solar only');
    assert.equal(created,2,'only two readable power charts; no hidden legacy charts');
    assert.equal(elems['power-lane-priority'].children[0].className,'dm-power-segment dm-power-segment--sbu');
    assert.ok(elems['power-load-by-priority'].children.length >= 3);
});
