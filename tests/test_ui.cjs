/* Behaviour checks against the real frontend functions, without third-party packages. */
const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
class Element {
  constructor(tag) { this.tag = tag; this.attrs = {}; this.children = []; this.events = {}; this.style = {}; }
  setAttribute(k, v) { this.attrs[k] = v; }
  addEventListener(k, v) { this.events[k] = v; }
  append(...kids) { this.children.push(...kids); }
  replaceChildren(...kids) { this.children = kids; }
}
const document = {
  querySelector: () => new Element('stub'),
  createElement: (tag) => new Element(tag),
  createElementNS: (_ns, tag) => new Element(tag),
};
let code = fs.readFileSync(require('node:path').join(__dirname, '../web/app.js'), 'utf8');
code = code.slice(0, code.lastIndexOf('\nboot().catch'));
code += `
globalThis.apiUnderTest = { state, drill, csvCell, exportCsv, yRange, barChart, lineChart, fmt, memberColor, healthNote, trustOf };
globalThis.captureFollowUps = () => { followUp = (label, query, dataset) => { globalThis.lastFollowUp = {query, dataset}; }; };
`;
const ctx = { document, console, setInterval(){}, setTimeout(){}, clearInterval(){}, clearTimeout(){}, window:{} };
vm.createContext(ctx); vm.runInContext(code, ctx);
const t = ctx.apiUnderTest;
const modelA = {metrics:[{name:'revenue',label:'Revenue',format:'currency'}],dimensions:[{name:'region',label:'Region',values:['India']},{name:'practice',label:'Practice',values:['Cloud']}]};
const modelB = {metrics:[{name:'hours',label:'Hours',format:'number'}],dimensions:[{name:'department',label:'Department',values:['HR']}]};
t.state.models = {A:modelA,B:modelB};
ctx.captureFollowUps();
t.drill({dataset:'A',model:modelA},{metrics:['revenue'],dimensions:['region'],filters:[]},'region','India');
assert.equal(ctx.lastFollowUp.dataset,'A');
assert.equal(ctx.lastFollowUp.query.dimensions[0],'practice');
let cases = 1;
for(const [values,kind] of [[[-500,100],'currency'],[[-500,-200],'currency'],[[1.2,1.5],'percent'],[[null,undefined],'number']]){
  const [lo,hi]=t.yRange(values,kind); assert(lo < hi); for(const v of values)if(v!=null)assert(lo<=v&&hi>=v);cases++;
}
for(const text of ['=HYPERLINK("bad")','+cmd','@SUM(1)',' -formula']){assert(t.csvCell(text).startsWith('"\''));cases++;}
assert.equal(t.csvCell(-500),'"-500"'); cases++;
assert.equal(t.fmt(123,'currency_EUR'),'€123.00');cases++;
assert.equal(t.fmt(0.680921,'raw'),'0.6809');assert.equal(t.fmt(0.68,'number'),'0.7');cases++; // drafts keep their precision
const res={query:{dimensions:['region']},rows:[{region:'India',revenue:-500},{region:'Europe',revenue:100}]};
const chart=t.barChart(res,'revenue',modelA);
assert(chart.children.filter(n=>n.tag==='path').some(n=>/h-/.test(n.attrs.d)));cases++;
const line=t.lineChart({rows:[{period:'2026-01',revenue:10},{period:'2026-02',revenue:null},{period:'2026-03',revenue:20}]},'revenue',modelA);
const path=line.children.find(n=>n.tag==='path');assert.equal((path.attrs.d.match(/M/g)||[]).length,2);cases++;
assert.equal(t.memberColor('region','India',modelA),'#4453b5');cases++;
assert.equal(t.healthNote({health:{ok:true,errors:0,warnings:0,findings:[]}}),null);cases++;
const broken=t.healthNote({health:{ok:false,errors:1,warnings:1,findings:[{level:'error',message:"Dimension 'industry' no longer runs"},{level:'warning',message:'x'}]}});
assert.equal(broken.level,'error');assert.match(broken.text,/1 definition no longer matches/);assert.deepEqual([...broken.items],["Dimension 'industry' no longer runs"]);cases++;
assert.equal(t.healthNote({health:{ok:true,errors:0,warnings:1,findings:[{level:'warning',message:'new column'}]}}).level,'warning');cases++;
const unknown=t.healthNote({health:{ok:false,status:'unknown',errors:1,warnings:0,findings:[{level:'error',message:"The model health check couldn't run"}]}});
assert.equal(unknown.level,'error');assert.match(unknown.text,/couldn't run/);cases++;
// Exports carry the answer's trust details, ahead of the rows.
const cols=[{name:'ship_mode',label:'Ship mode'},{name:'avg_days',label:'Avg days'}];
const rows=[{ship_mode:'First',avg_days:2}];
const draft=t.exportCsv(cols,rows,{verified:false,label:'Unverified: written by the on-prem model',engine:'local-llm-sql',model:'fake-7b',
  truncated:true,question:'Average shipping delay?',dataset:{id:'superstore',label:'Superstore Retail',source:'SQL'},
  freshness:{checked_at:'2026-12-04T10:00:00+00:00',latest_update:'2026-12-04T09:00:00'},notes:['Showing the first 200 rows.']});
const meta=(csv,key)=>(csv.split('\n').find(l=>l.startsWith(`"${key}",`))||'').split('","')[1];
assert.match(meta(draft,'Status'),/^Unverified/);cases++;
assert.match(meta(draft,'Interpreted by'),/drafted SQL/);assert.equal(meta(draft,'Language model'),'fake-7b"');cases++;
assert.match(meta(draft,'Complete'),/^No/);assert.match(meta(draft,'Answered at'),/2026-12-04T10:00/);assert.match(meta(draft,'Source'),/Superstore Retail \(SQL\)/);cases++;
const lines=draft.split('\n');const blank=lines.indexOf('');assert(blank>0);assert.equal(lines[blank+1],'"Ship mode","Avg days"');assert.equal(lines[blank+2],'"First","2"');cases++;
const governed=t.exportCsv(cols,rows,{engine:'rules',truncated:false,partial:{left_out:['Industry']},definitions:{version:'1.0.0+abc',status:'demo',review_pending:true}});
assert.match(meta(governed,'Definitions'),/1\.0\.0\+abc \(demo, changed since review\)/);cases++;
assert.match(meta(governed,'Status'),/^Governed/);assert.match(meta(governed,'Complete'),/^Yes/);assert.match(meta(governed,'Left out'),/Industry/);cases++;
assert.match(meta(t.exportCsv(cols,rows,undefined),'Status'),/^Unknown/);cases++;  // never success-shaped by default
// QC-26: percentages export as on screen, with the unit in the header
const pctCsv=t.exportCsv([{name:'region',label:'Region'},{name:'utilization',label:'Utilization',format:'percent'}],[{region:'India',utilization:0.770724}],{engine:'rules'});
const pl=pctCsv.split('\n');assert.equal(pl[pl.indexOf('')+1],'"Region","Utilization (%)"');assert.equal(pl[pl.indexOf('')+2],'"India","77.0724"');cases++;
// QC-21: trust is said in words
assert.equal(t.trustOf({type:'result',definitions:{status:'demo'},engine:'rules'}).label,'Governed');
assert.equal(t.trustOf({type:'result',definitions:{status:'draft'}}).label,'Draft definitions');
assert.equal(t.trustOf({type:'draft',verified:false}).label,'Unverified');
assert.equal(t.trustOf({type:'result',definitions:{status:'demo'},engine:'local-llm'}).label,'Governed · read by model');cases++;
console.log('Frontend QC: '+cases+' behaviour checks passed.');
