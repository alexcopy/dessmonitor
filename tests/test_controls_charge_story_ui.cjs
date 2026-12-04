'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const root = path.resolve(__dirname, '..');
const js = fs.readFileSync(path.join(root,'app/web/static/controls.js'),'utf8');
const html = fs.readFileSync(path.join(root,'app/web/templates/controls.html'),'utf8');
const start = js.indexOf('/* BEGIN CHARGE_STORY_V2:');
const end = js.indexOf('/* END CHARGE_STORY_V2 */',start);
assert.ok(start >= 0 && end > start, 'v2 renderer must be embedded in working controls.js');
const src = js.slice(start,end+'/* END CHARGE_STORY_V2 */'.length);
const now = Date.now();
function obs(minutes, extra={}) {
    return {time:new Date(now-minutes*60000).toISOString(), charger_priority:'solar_only',
        working_mode:'Line Mode', output_priority_raw:null, battery_voltage:25.7, battery_soc:80,
        battery_current_chg:0, ac_input_voltage:230,pv_power_w:0,output_power_w:240,...extra};
}
function fakeElement(tag) {
    return {tag,style:{},className:'',children:[],textContent:'',title:'',appendChild(child){this.children.push(child);},
        replaceChildren(){this.children=[];this.textContent='';}};
}
function harness(includeCharts=true) {
    const names=['charge-range-label','charge-current-source','charge-current-amps','charge-current-evidence',
      'charge-current-voltage','charge-current-soc','charge-current-priority','charge-priority-note',
      'charge-events-body','charge-events-count','charge-priority-track','charge-working-track',
      'charge-axis-left','charge-axis-middle','charge-axis-right','charge-mode-evidence','charge-modes-body','charge-ui-status'];
    if(includeCharts) names.push('sourceChart','outputChart','pvChart');
    const elements=Object.fromEntries(names.map(id=>[id,fakeElement(id)]));
    const charts=[];
    const context={console,Date,Math,Number,String,Object,Array,
        document:{getElementById(id){return elements[id]||null;},createElement(tag){return fakeElement(tag);}},
        updateChart(k,canvas,config){charts.push({key:k,canvas,config});}};
    if(includeCharts) context.Chart=function(){};
    vm.runInNewContext(src,context,{filename:'embedded_charge_story.js'});
    return {api:context.chargeStory,charts,elements};
}

test('embedded renderer is actually called by the existing history code, not an optional external script',()=>{
    assert.match(js,/chargeStory\.render\(\{observations:allObservations, days:days, gaps:gaps\}\)/);
    assert.doesNotMatch(html,/<script[^>]+controls_power_insights\.js/);
    for(const id of ['sourceChart','outputChart','pvChart','charge-events-body','charge-modes-body','charge-priority-track']) {
        assert.equal((html.match(new RegExp(`id="${id}"`,'g'))||[]).length,1,id);
    }
    assert.match(html,/controls\.js\?v=charge-story-20261204/);
});

test('grid charging enabled event includes first saved time and voltage evidence',()=>{
    const h=harness(false);
    const list=h.api._test.events([
      obs(20,{charger_priority:'solar_only',battery_voltage:25.2,battery_current_chg:0}),
      obs(15,{charger_priority:'solar_and_mains',battery_voltage:25.5,battery_soc:62,battery_current_chg:0}),
      obs(10,{charger_priority:'solar_and_mains',battery_voltage:26.0,battery_current_chg:12}),
      obs(5,{charger_priority:'solar_only',battery_voltage:26.2,battery_current_chg:0})
    ],1,now);
    assert.equal(list.filter(x=>x.title.includes('PERMITTED')).length,1);
    assert.equal(list.filter(x=>x.title.includes('DISABLED')).length,1);
    assert.equal(list.filter(x=>x.title.includes('OBSERVED')).length,1);
    assert.equal(list.find(x=>x.title.includes('PERMITTED')).row.battery_voltage,25.5);
    assert.equal(list.find(x=>x.title.includes('OBSERVED')).row.battery_voltage,26.0);
});

test('solar only is not interpreted as solar powering the AC load',()=>{
    const h=harness(false);
    assert.equal(h.api._test.charger('solar_only'),'solar_only');
    assert.equal(h.api._test.priority('solar_only'),'unknown');
    assert.equal(h.api._test.priority('Line Mode'),'unknown');
    assert.equal(h.api._test.priority('SBU'),'sbu');
    assert.equal(h.api._test.priority('UTI'),'utility');
    assert.equal(h.api._test.priority('SOL'),'solar');
});

test('unknown historical priority remains unknown; Utility/SBU/Solar each get a row',()=>{
    const h=harness(false);
    const groups=h.api._test.modeSummary([obs(10,{working_mode:'Line Mode'}),obs(5,{working_mode:'Line Mode'})]);
    assert.equal(groups.length,4);
    assert.equal(groups.find(g=>g.key==='unknown').samples,2);
    assert.equal(groups.find(g=>g.key==='utility').samples,0);
    assert.equal(groups.find(g=>g.key==='sbu').samples,0);
    assert.equal(groups.find(g=>g.key==='solar').samples,0);
});

test('history includes SBU and Solar rows only when saved output priority explicitly says so',()=>{
    const h=harness(false);
    const groups=h.api._test.modeSummary([obs(10,{output_priority_raw:'SBU',working_mode:'Invert Mode',output_power_w:900}),
        obs(5,{output_priority_raw:'SOL',output_power_w:350})]);
    assert.equal(groups.find(g=>g.key==='sbu').loadPeak,900);
    assert.equal(groups.find(g=>g.key==='sbu').invert,1);
    assert.equal(groups.find(g=>g.key==='solar').loadPeak,350);
});

test('large storage gaps never invent a continuous state or voltage trend',()=>{
    const h=harness(false);
    const arr=[obs(50),obs(5)];
    assert.equal(h.api._test.segments(arr,1,now,r=>h.api._test.priority(r.output_priority_raw)).length,0);
    const points=h.api._test.plot(arr,r=>r.battery_voltage);
    assert.equal(points.length,3);
    assert.equal(points[1].y,null);
});

test('full render populates charger current, event table, mode table and the three visible charts',()=>{
    const h=harness();
    h.api.render({days:1,gaps:[],observations:[obs(20),obs(15,{charger_priority:'solar_and_mains',battery_current_chg:0,battery_voltage:25.4}),
        obs(10,{charger_priority:'solar_and_mains',battery_current_chg:15,battery_voltage:26.1}),
        obs(5,{charger_priority:'solar_only',battery_current_chg:0,battery_voltage:26.3})]});
    assert.equal(h.elements['charge-current-source'].textContent,'Solar only');
    assert.equal(h.elements['charge-current-voltage'].textContent,'26.3 V');
    assert.equal(h.charts.length,3);
    assert.deepEqual(h.charts.map(c=>c.key),['output','pv','source']);
    assert.match(h.elements['charge-events-count'].textContent,/observed changes/);
    assert.ok(h.elements['charge-events-body'].children.length>=3);
    assert.equal(h.elements['charge-events-body'].children[0].children[3].textContent,'Line Mode');
    assert.equal(h.elements['charge-modes-body'].children.length,4);
    assert.equal(h.elements['charge-ui-status'].textContent,'');
    const config=h.charts.find(c=>c.key==='output').config;
    assert.equal(config.data.datasets[0].label,'Battery voltage (V)');
    assert.equal(config.data.datasets[1].label,'Battery charge (A)');
    assert.ok(config.data.datasets[2].data.length>=1,'voltage/time markers for charger setting changes');
});

test('missing Chart.js still produces event and output-mode tables, with visible warning',()=>{
    const h=harness(false);
    h.api.render({days:1,observations:[obs(10),obs(5,{charger_priority:'solar_and_mains',battery_voltage:25.8})]});
    assert.match(h.elements['charge-ui-status'].textContent,/Chart\.js did not load/);
    assert.ok(h.elements['charge-events-body'].children.length>0);
    assert.equal(h.elements['charge-modes-body'].children.length,4);
});

test('existing /control/state snapshot populates live output priority, never backfills absent history',()=>{
    const h=harness(false);
    h.api.live({inverter:[{output_priority:'SBU',sbu_trial_enabled:false}],winter_diagnostics:{}});
    assert.equal(h.elements['charge-current-priority'].textContent,'SBU');
    assert.match(h.elements['charge-priority-note'].textContent,/SBU trials OFF/);
    h.api.render({days:1,observations:[obs(5)]});
    assert.equal(h.elements['charge-modes-body'].children[1].children[1].textContent,'0');
    assert.match(h.elements['charge-mode-evidence'].textContent,/not recorded/);
});
