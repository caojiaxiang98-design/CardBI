const test=require('node:test'), assert=require('node:assert/strict'),vm=require('node:vm'),fs=require('node:fs');
const source=()=>fs.readFileSync('src/cardbi/web/static/observed-reports.js','utf8');
function setup(fetch){
 class E{constructor(){this.children=[];this.textContent='';this.disabled=false;this.events={};}append(x){this.children.push(x)}replaceChildren(...x){this.children=x}addEventListener(n,f){this.events[n]=f}}
 const ids=Object.fromEntries(['observed-reports-load','observed-reports-status','observed-reports-list'].map(x=>[x,new E()]));
 const doc={readyState:'loading',getElementById:id=>ids[id],createElement:()=>new E(),addEventListener(n,f){this[n]=f}};
 vm.runInNewContext(source(),{document:doc,fetch});assert.equal(ids['observed-reports-load'].events.click,undefined);doc.DOMContentLoaded();return ids;
}
test('manual GET only, deduplicated loading, validated links and safe text',async()=>{
 let calls=[],finish;const pending=new Promise(r=>finish=r);
 const ids=setup((...args)=>{calls.push(args);return pending});assert.equal(calls.length,0);
 const click=ids['observed-reports-load'].events.click;const first=click();await click();assert.equal(calls.length,1);
 assert.equal(calls[0][0],'/api/v1/local-validation/dashboard/observed-reports');assert.equal(calls[0][1].credentials,'same-origin');assert.equal(calls[0][1].method,'GET');
 finish({ok:true,json:async()=>({reports:[{report_id:'a'.repeat(64),business_date:'2026-11-01',institution_id:'AUB',coverage:'unverified',title:'<img onerror=secret>'}],correlation_id:'test'})});await first;
 const link=ids['observed-reports-list'].children[0].children[0];assert.equal(link.href,'/api/v1/local-validation/dashboard/observed-reports/'+ 'a'.repeat(64)+'/html');assert.match(link.textContent,/非正式.*全天完整性未核实/);assert.match(link.textContent,/<img/);assert.equal(ids['observed-reports-load'].disabled,false);
 await click();assert.equal(calls.length,2);
});
test('bad IDs and server text never enter DOM; manual retry remains possible',async()=>{
 const ids=setup(async()=>({ok:true,json:async()=>({reports:[{report_id:'../../secret',business_date:'2026-11-01',institution_id:'AUB',coverage:'unverified',title:'SECRET'}],correlation_id:'test'})}));
 await ids['observed-reports-load'].events.click();assert.equal(ids['observed-reports-list'].children.length,0);assert.doesNotMatch(ids['observed-reports-status'].textContent,/SECRET/);assert.equal(ids['observed-reports-load'].disabled,false);
});
test('HTTP errors use fixed safe wording',async()=>{
 const ids=setup(async()=>({ok:false,status:401,json:async()=>{throw Error('SECRET')}}));await ids['observed-reports-load'].events.click();assert.doesNotMatch(ids['observed-reports-status'].textContent,/SECRET/);assert.match(ids['observed-reports-status'].textContent,/登录/);
});
