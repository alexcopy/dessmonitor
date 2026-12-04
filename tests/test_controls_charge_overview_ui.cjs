'use strict';
const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');
const root=path.resolve(__dirname,'..');
const js=fs.readFileSync(path.join(root,'app/web/static/controls.js'),'utf8');
const html=fs.readFileSync(path.join(root,'app/web/templates/controls.html'),'utf8');
const a=js.indexOf('/* BEGIN CHARGE_STORY_V2:');
const b=js.indexOf('/* END CHARGE_STORY_V2 */',a);
assert.ok(a>=0&&b>a,'renderer must remain inside controls.js');
const fragment=js.slice(a,b+'/* END CHARGE_STORY_V2 */'.length);
function element(name){return {name,children:[],textContent:'',style:{},title:'',
 appendChild(c){this.children.push(c)},replaceChildren(){this.children=[];this.textContent='';}}}
const now=Date.now();
function row(minutes,fields={}){return {
 time:new Date(now-minutes*60000).toISOString(),charger_priority:'solar_only',working_mode:'Line Mode',
 output_priority_raw:'Utility',battery_voltage:25.2,battery_current_chg:0,battery_soc:63,
 pv_power_w:0,output_power_w:450,...fields};}
function harness(){
 const ids=['charge-range-label','charge-current-source','charge-current-amps','charge-current-evidence',
  'charge-current-voltage','charge-current-soc','charge-current-priority','charge-priority-note',
  'charge-events-body','charge-events-count','charge-priority-track','charge-working-track',
  'charge-axis-left','charge-axis-middle','charge-axis-right','charge-mode-evidence','charge-modes-body',
  'charge-ui-status','sourceChart','outputChart','pvChart'];
 const els=Object.fromEntries(ids.map(id=>[id,element(id)]));
 const charts=[];
 const context={Date,Number,Object,String,Math,Array,console,Chart:function(){},
  document:{getElementById:id=>els[id]||null,createElement:element},
  updateChart:(key,canvas,config)=>charts.push({key,canvas,config})};
 vm.runInNewContext(fragment,context,{filename:'charge_story_v3.js'});
 return {api:context.chargeStory,charts,els};
}
test('page opens with 72h selected and two charts are immediately before load and event table',()=>{
 assert.match(html,/<button class="dm-range-btn active" data-days="3">72h<\/button>/);
 assert.ok(html.indexOf('id="sourceChart"')<html.indexOf('id="outputChart"'));
 assert.ok(html.indexOf('id="outputChart"')<html.indexOf('id="pvChart"'));
 assert.ok(html.indexOf('id="pvChart"')<html.indexOf('id="significantEventsTable"'));
 assert.ok(html.indexOf('id="significantEventsTable"')<html.indexOf('id="controls-advanced-details"'));
 assert.match(js,/chargeStory\.render\(\{observations:allObservations, days:days, gaps:gaps\}\)/);
 assert.doesNotMatch(html,/<script[^>]*controls_power_insights\.js/);
 assert.match(html,/controls\.js\?v=charge-story-20261204-source-evidence-v4/);
});
test('source-evidence charge traces remain stepped, and voltage shares the 72h axis',()=>{
 const h=harness();
 h.api.render({days:3,gaps:[],observations:[row(220),row(160),row(150,{charger_priority:'solar_and_mains'}),
  row(145,{charger_priority:'solar_and_mains',battery_current_chg:2,battery_voltage:25.6}),
  row(140,{charger_priority:'solar_and_mains',battery_current_chg:2,battery_voltage:26.2}),
  row(135,{battery_current_chg:0,battery_voltage:26.0})]});
 assert.equal(h.charts.length,3);
 const charge=h.charts.find(c=>c.key==='source').config;
 const voltage=h.charts.find(c=>c.key==='output').config;
 assert.equal(charge.data.datasets[0].label,'Utility charge · likely (A)');
 assert.equal(charge.data.datasets[1].label,'Solar charge · likely (A)');
 assert.equal(charge.data.datasets[2].label,'Battery charge · source unknown (A)');
 assert.equal(charge.data.datasets[0].stepped,'after');
 assert.ok(charge.data.datasets[2].data.filter(p=>p.y===2).length>=2,
     'Without corroborating PV / grid data mixed-mode charging stays unattributed');
 assert.ok(charge.data.datasets[0].data.every(p=>p.y===null||p.y===0),
     'Mains current is not fabricated from Solar + mains setting');
 assert.equal(charge.options.scales.x.min,voltage.options.scales.x.min);
 assert.equal(charge.options.scales.x.max,voltage.options.scales.x.max);
 assert.equal(voltage.data.datasets[0].label,'Battery voltage (V)');
 assert.deepEqual([...voltage.data.datasets[0].data.filter(p=>p.y!==null).map(p=>p.y)], [25.2,25.2,25.2,25.6,26.2,26.0]);
 assert.equal(voltage.data.datasets[1].hidden,true,'voltage is not obscured by a redundant current curve');
 assert.equal(h.els['charge-range-label'].textContent,'72h');
 assert.ok(charge.config===undefined);
});
test('AC load and PV use genuine W telemetry, current setting does not invent SBU history',()=>{
 const h=harness();
 h.api.live({inverter:[{output_priority:'SBU',sbu_trial_enabled:false}]});
 h.api.render({days:3,observations:[row(15,{output_priority_raw:null,output_power_w:600,pv_power_w:0}),
  row(10,{output_priority_raw:null,output_power_w:300,pv_power_w:140})],gaps:[]});
 const power=h.charts.find(c=>c.key==='pv').config;
 assert.equal(power.data.datasets[0].label,'PV input (W)');
 assert.equal(power.data.datasets[1].label,'AC output load (W)');
 assert.deepEqual([...power.data.datasets[1].data.map(p=>p.y)],[600,300]);
 assert.equal(h.els['charge-current-priority'].textContent,'SBU');
 assert.equal(h.els['charge-modes-body'].children[1].children[1].textContent,'0');
 assert.match(h.els['charge-mode-evidence'].textContent,/not recorded/i);
});
test('storage gaps are broken, and permission shading plugin is isolated from measured charge',()=>{
 const h=harness();
 h.api.render({days:3,observations:[row(65,{battery_current_chg:0,charger_priority:'solar_and_mains'}),
  row(10,{battery_current_chg:2,charger_priority:'solar_and_mains'})],gaps:[]});
 const charge=h.charts.find(c=>c.key==='source').config;
 assert.ok(charge.data.datasets.every(ds=>ds.data.some(p=>p.y===null)),
     'gap breaks all source traces, not just the first');
 assert.ok(charge.plugins.some(x=>x.id==='mainsPermissionBands'),'permission shading separate from amps');
 assert.equal(charge.options.scales.y.beginAtZero,true);
});
test('charging on/off and mains permission events retain the first saved voltage',()=>{
 const h=harness();
 const list=h.api._test.events([row(25,{battery_voltage:25.0}),
  row(20,{charger_priority:'solar_and_mains',battery_voltage:25.2}),
  row(15,{charger_priority:'solar_and_mains',battery_current_chg:2,battery_voltage:25.7}),
  row(10,{battery_current_chg:0,battery_voltage:26.1})],3,now);
 assert.equal(list.find(x=>x.title.includes('PERMITTED')).row.battery_voltage,25.2);
 assert.equal(list.find(x=>x.title.includes('OBSERVED')).row.battery_voltage,25.7);
 assert.equal(list.find(x=>x.title.includes('stopped')).row.battery_voltage,26.1);
});
test('significant change table now includes real charge current transitions without requiring a new API',()=>{
 assert.match(js,/charging !== null && prev\.charging !== null && charging !== prev\.charging/);
 assert.match(js,/fmtValue\(event\.chargeA, 'A', 1\)/);
 assert.match(html,/<th>AC load<\/th><th>Charge A<\/th>/);
 assert.match(html,/id="significantEventsBody"/);
});
