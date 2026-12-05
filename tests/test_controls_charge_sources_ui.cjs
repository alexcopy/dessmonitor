'use strict';
const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const path=require('node:path');
const root=path.resolve(__dirname,'..');
const js=fs.readFileSync(path.join(root,'app/web/static/controls.js'),'utf8');
const html=fs.readFileSync(path.join(root,'app/web/templates/controls.html'),'utf8');
const css=fs.readFileSync(path.join(root,'app/web/static/controls_power_insights.css'),'utf8');
const start=js.indexOf('/* BEGIN CHARGE_STORY_V2:');
const end=js.indexOf('/* END CHARGE_STORY_V2 */',start);
assert.ok(start>0&&end>start, 'renderer embedded in actual controls.js');
const fragment=js.slice(start,end+'/* END CHARGE_STORY_V2 */'.length);
function element(name){return {name,children:[],textContent:'',style:{},title:'',appendChild(c){this.children.push(c);},replaceChildren(){this.children=[];this.textContent='';}}}
function harness(){
 const ids=['charge-range-label','charge-current-source','charge-current-amps','charge-current-evidence',
 'charge-current-voltage','charge-current-soc','charge-current-priority','charge-priority-note',
 'charge-events-body','charge-events-count','charge-priority-track','charge-working-track',
 'charge-axis-left','charge-axis-middle','charge-axis-right','charge-mode-evidence','charge-modes-body',
 'charge-ui-status','charge-sources-evidence','sourceChart','outputChart','pvChart'];
 const els=Object.fromEntries(ids.map(id=>[id,element(id)])); const charts=[];
 const context={Date,Number,Object,String,Math,Array,console,Chart:function(){},
  document:{getElementById:id=>els[id]||null,createElement:element},
  updateChart:(key,canvas,config)=>charts.push({key,canvas,config})};
 vm.runInNewContext(fragment,context,{filename:'charge_story_v4.js'});
 return {api:context.chargeStory,charts,els};
}
const now=Date.now();
function row(minutes,props={}){return {time:new Date(now-minutes*60000).toISOString(),
 working_mode:'Line Mode',charger_priority:'solar_only',output_priority_raw:'Utility',
 battery_current_chg:0,battery_voltage:25.6,battery_soc:70,pv_power_w:0,
 output_power_w:280,ac_input_voltage:230,...props};}
function chartOf(h,key){return h.charts.find(c=>c.key===key).config;}
function points(c,n){return [...c.data.datasets[n].data].map(p=>p.y);}

test('primary card presents separate pink Utility, thin Solar and unknown measured current with clear source caveat',()=>{
 assert.match(html,/Charging current · Utility \/ Solar/);
 assert.match(html,/id="charge-sources-evidence"/);
 assert.match(css,/#ff39b9/);
 assert.match(css,/#ffd36a/);
 assert.match(html,/inferences, not separately measured currents/i);
 assert.ok(!html.includes('battery charging current from Utility (mains) and Solar separately'));
});

test('utility is inferred only with grid-enabled charger, near-zero PV, grid voltage and Line Mode',()=>{
 const h=harness(),a=h.api._test;
 assert.equal(a.chargeOrigin(row(50,{charger_priority:'solar_and_mains',battery_current_chg:18,pv_power_w:0})),'utility');
 assert.equal(a.chargeOrigin(row(49,{charger_priority:'solar_and_mains',battery_current_chg:18,pv_power_w:2})),'utility');
 for (const props of [
  {pv_power_w:35}, {pv_power_w:null}, {ac_input_voltage:null}, {ac_input_voltage:0},
  {working_mode:'Invert Mode'}, {charger_priority:'solar_priority'}, {charger_priority:'solar_only'}
 ]){
  assert.notEqual(a.chargeOrigin(row(48,{charger_priority:'solar_and_mains',battery_current_chg:18,pv_power_w:0,...props})),'utility',JSON.stringify(props));
 }
});

test('solar-only with positive PV is labelled Solar; impossible solar-at-night data remains unattributed',()=>{
 const a=harness().api._test;
 assert.equal(a.chargeOrigin(row(50,{battery_current_chg:6,pv_power_w:140})),'solar');
 assert.equal(a.chargeOrigin(row(50,{battery_current_chg:6,pv_power_w:0})),'unknown');
 assert.equal(a.chargeOrigin(row(50,{battery_current_chg:6,pv_power_w:null})),'unknown');
});

test('mix of PV and mains is never allocated twice or falsely split into two source currents',()=>{
 const a=harness().api._test;
 const r=row(20,{charger_priority:'solar_and_mains',battery_current_chg:18,pv_power_w:120});
 assert.equal(a.chargeOrigin(r),'unknown');
 assert.equal(a.sourceCurrent(r,'utility'),null);
 assert.equal(a.sourceCurrent(r,'solar'),null);
 assert.equal(a.sourceCurrent(r,'unknown'),18);
});

test('0 A is a real zero on both curves, missing currents and corrupt currents never turn into zeros',()=>{
 const a=harness().api._test;
 const zero=row(10,{battery_current_chg:0});
 assert.equal(a.sourceCurrent(zero,'utility'),0);
 assert.equal(a.sourceCurrent(zero,'solar'),0);
 const missing=row(10,{battery_current_chg:null});
 assert.equal(a.sourceCurrent(missing,'utility'),null);
 assert.equal(a.sourceCurrent(missing,'solar'),null);
 const negative=row(10,{battery_current_chg:-3});
 assert.equal(a.sourceCurrent(negative,'utility'),null);
 assert.equal(a.sourceCurrent(negative,'solar'),null);
});

test('the drawn curves show utility start-stop, solar charge and unknown mixed source without invented amps',()=>{
 const h=harness();
 const observations=[
  row(50,{battery_current_chg:0,pv_power_w:0}),
  row(45,{charger_priority:'solar_and_mains',battery_current_chg:0,pv_power_w:0}),
  row(40,{charger_priority:'solar_and_mains',battery_current_chg:14,pv_power_w:0}),
  row(35,{charger_priority:'solar_and_mains',battery_current_chg:14,pv_power_w:0}),
  row(30,{charger_priority:'solar_and_mains',battery_current_chg:0,pv_power_w:0}),
  row(25,{charger_priority:'solar_only',battery_current_chg:4,pv_power_w:80}),
  row(20,{charger_priority:'solar_only',battery_current_chg:5,pv_power_w:130}),
  row(15,{charger_priority:'solar_and_mains',battery_current_chg:6,pv_power_w:110}),
  row(10,{charger_priority:'solar_and_mains',battery_current_chg:0,pv_power_w:0})
 ];
 h.api.render({observations,days:3,gaps:[]});
 const chart=chartOf(h,'source');
 assert.equal(chart.data.datasets.length,3);
 assert.deepEqual(points(chart,0),[0,0,14,14,0,0,0,null,0]);
 assert.deepEqual(points(chart,1),[0,0,0,0,0,4,5,null,0]);
 assert.deepEqual(points(chart,2),[null,null,null,null,null,null,null,6,null]);
 assert.equal(chart.options.scales.y.min,0);
 assert.equal(chart.options.scales.y.beginAtZero,true);
 assert.equal(chart.data.datasets[0].stepped,'after');
 assert.equal(chart.data.datasets[1].borderWidth<chart.data.datasets[0].borderWidth,true);
 assert.equal(chartOf(h,'output').options.scales.x.min,chart.options.scales.x.min);
 assert.equal(chartOf(h,'output').options.scales.x.max,chart.options.scales.x.max);
 assert.match(h.els['charge-sources-evidence'].textContent,/likely Utility: 2/);
 assert.match(h.els['charge-sources-evidence'].textContent,/likely Solar: 2/);
 assert.match(h.els['charge-sources-evidence'].textContent,/source unknown: 1/);
});

test('storage gaps break all three curves instead of extending fictitious source evidence',()=>{
 const h=harness();
 h.api.render({days:3,gaps:[],observations:[
  row(90,{battery_current_chg:10,charger_priority:'solar_and_mains'}),
  row(5,{battery_current_chg:10,charger_priority:'solar_and_mains'})
 ]});
 const c=chartOf(h,'source');
 assert.ok(c.data.datasets.every(d=>d.data.some(p=>p.y===null)));
 assert.equal(c.plugins.some(p=>p.id==='mainsPermissionBands'),true);
 assert.equal(c.plugins.some(p=>p.id==='chargeGaps'),true);
});

test('no additional fetch, DB changes, or actuation: charts remain on existing controls.js load path',()=>{
 assert.match(js,/chargeStory\.render\(\{observations:allObservations, days:days, gaps:gaps\}\)/);
 assert.equal((html.match(/id="sourceChart"/g)||[]).length,1);
 assert.equal((html.match(/id="outputChart"/g)||[]).length,1);
 assert.equal((html.match(/id="pvChart"/g)||[]).length,1);
});

test('for each known charging source the other coloured curve is exactly zero; unknown remains unattributed',()=>{
 const a=harness().api._test;
 for(const cfg of ['solar_only','solar_and_mains','solar_priority','unknown']){
  for(const pv of [null,0,1,2,50,120]){
   for(const amps of [0,1,10,20]){
    const r=row(4,{charger_priority:cfg,pv_power_w:pv,battery_current_chg:amps});
    const utility=a.sourceCurrent(r,'utility'),solar=a.sourceCurrent(r,'solar');
    const unknown=a.sourceCurrent(r,'unknown');
    assert.ok(!(utility>0&&solar>0),JSON.stringify({cfg,pv,amps,utility,solar}));
    if(utility>0) assert.equal(solar,0,'Utility nonzero => Solar zero');
    if(solar>0) assert.equal(utility,0,'Solar nonzero => Utility zero');
    if(amps>0&&a.chargeOrigin(r)==='unknown'){
     assert.equal(unknown,amps);
     assert.equal(utility,null);
     assert.equal(solar,null);
    }
   }
  }
 }
});

// Adaptive visual gap tolerance (display only).
test('idle Utility samples allow 30, 45 and 60 min on plots, but not over 60 min',()=>{
 const h=harness(), quiet={battery_voltage:26.0};
 for(const interval of [15,20,30,45,60,61]){
  const left=row(5+interval,quiet),right=row(5,quiet);
  assert.equal(h.api.isPlotGap(left,right),interval>60,String(interval));
  const points=h.api._test.plot([left,right],r=>r.battery_voltage);
  assert.equal(points.length,interval>60?3:2);
 }
});
test('active, low-voltage, unknown and changing endpoints keep the original 20 min limit',()=>{
 const h=harness(),left=row(40,{battery_voltage:26.0});
 for(const change of [{battery_current_chg:2},{pv_power_w:100},{pv_power_w:null},
  {battery_current_chg:null},{battery_voltage:25.4},{working_mode:'Invert Mode'},
  {output_priority_raw:'SBU'},{output_priority_raw:null},{charger_priority:'solar_and_mains'}]){
  const right=row(10,{battery_voltage:26.0,...change});
  assert.equal(h.api.isPlotGap(left,right),true,JSON.stringify(change));
  assert.equal(h.api.isPlotGap(right,left),false,'negative intervals are not gaps');
 }
 assert.equal(h.api.isPlotGap(left,row(20,{battery_current_chg:1,battery_voltage:26.0})),false);
});
test('relaxed idle gap joins all plot tracks but does not extend inferred setting spans',()=>{
 const h=harness();
 const rows=[row(50,{battery_voltage:26.0}),row(10,{battery_voltage:25.9})];
 h.api.render({days:3,observations:rows,gaps:[]});
 assert.equal(h.charts.length,3);
 for(const key of ['source','output','pv']){
  const c=chartOf(h,key);
  assert.equal(c.data.datasets[0].data.length,2,key);
  assert.ok(c.data.datasets[0].data.every(p=>p.y!==null),key);
 }
 assert.equal(h.api._test.segments(rows,3,now,r=>r.output_priority_raw).length,0,
  'no continuous mode claim across a long idle interval');
});
