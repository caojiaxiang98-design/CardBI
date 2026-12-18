const test=require('node:test'),assert=require('node:assert/strict');
const api=()=>require('../../src/cardbi/web/static/dashboard-local-runs.js');
function setup(){
 class E{constructor(){this.children=[];this.events={};this.checked=false;this.value='';}append(e){this.children.push(e)}replaceChildren(...x){this.children=x}setAttribute(k,v){this[k]=v}addEventListener(k,f){this.events[k]=f}removeEventListener(){} }
 const ids={};for(const id of ['dashboard-collection-form','collect-dashboard','local-runs-retry','local-runs-recover','local-runs-consent','local-runs-refresh','local-runs-status','dashboard-collection-status','local-runs-retry-scope','local-runs-units','local-runs-report','local-runs-history','dashboard-collection-drawer'])ids[id]=new E();
 const form=ids['dashboard-collection-form'];form.elements={collection_start:{value:'2026-11-01'},collection_end:{value:'2026-11-01'},collection_institution_ids:{selectedOptions:[{value:'AUB'}]}};form.querySelector=()=>new E();
 const calls=[],timers=[];let reply;const host={ownerDocument:{createElement:()=>new E()},querySelector:s=>ids[s.slice(1)],events:{},addEventListener(n,f){this.events[n]=f},removeEventListener(n){delete this.events[n]}};
 const bridge={canWrite:()=>true,newKey:()=>String(calls.length),request:async(path,opts)=>{calls.push({path,opts});return typeof reply==='function'?reply(path,opts):reply},setTimer:fn=>{timers.push(fn);return timers.length},clearTimer:()=>{}};
 const controller=api().create(host,bridge);return {ids,calls,timers,controller,bridge,host,set:r=>reply=r};
}
const run=(state='running',id='a'.repeat(32))=>({run:{run_id:id,state,units:[{institution_id:'AUB',business_date:'2026-11-01',state:({queued:'pending',running:'reserved'}[state]||state),safe_error:null}],report_id:state==='ready'?'b'.repeat(64):null,safe_error:null,coverage:'unverified'},correlation_id:'test'});
test('explicit consent, one POST, polling only GET, inline last report retained',async()=>{
 const h=setup();assert.equal(h.calls.length,0);h.set(run());await h.controller.submit();assert.equal(h.calls.length,0);
 h.ids['local-runs-consent'].checked=true;await h.controller.submit();assert.equal(h.calls[0].opts.method,'POST');assert.equal(h.calls[0].opts.body.accepted_once,true);assert.equal(h.ids['local-runs-report'].children.length,0);
 h.set(run('ready'));await h.timers.shift()();const frame=h.ids['local-runs-report'].children[0];assert.equal(frame.sandbox,'allow-scripts');assert.match(frame.src,/\/report$/);
 h.set(run('failed'));h.ids['local-runs-consent'].checked=true;await h.controller.submit();assert.equal(h.ids['local-runs-report'].children[0],frame);h.controller.dispose();
});
test('unknown POST never resends; retry explicit; latest read-only',async()=>{
 const h=setup();h.set(()=>{throw Error('SECRET')});h.ids['local-runs-consent'].checked=true;await h.controller.submit();await h.controller.submit();assert.equal(h.calls.length,1);assert.doesNotMatch(h.ids['local-runs-status'].textContent,/SECRET/);
 h.set({runs:[run('failed').run],correlation_id:'test'});await h.controller.refresh();assert.equal(h.calls[1].opts.method,'GET');assert.equal(h.ids['local-runs-history'].children.length,1);
 h.controller.dispose();
});
test('failed-unit retry requires fresh consent and new key, never auto-retries',async()=>{
 const h=setup();h.set(run('failed'));h.ids['local-runs-consent'].checked=true;await h.controller.submit();await h.controller.submit(true);assert.equal(h.calls.length,1);
 h.ids['local-runs-consent'].checked=true;h.set(run());await h.controller.submit(true);assert.equal(h.calls[1].path,'/dashboard/local-runs/'+ 'a'.repeat(32)+'/retry');assert.deepEqual(h.calls[1].opts.body,{accepted_once:true});assert.notEqual(h.calls[0].opts.key,h.calls[1].opts.key);assert.equal(h.calls.filter(x=>x.opts.method==='POST').length,2);h.controller.dispose();
});
test('malformed ready cannot create iframe or use hostile ID',async()=>{
 const h=setup();const bad=run('ready');bad.run.run_id='../escape';h.set(bad);h.ids['local-runs-consent'].checked=true;await h.controller.submit();assert.equal(h.ids['local-runs-report'].children.length,0);assert.doesNotMatch(h.ids['local-runs-status'].textContent,/escape/);assert.equal(h.timers.length,0);h.controller.dispose();
});

test('read-only session refreshes without writing or auto-submitting',async()=>{
 const h=setup();h.bridge.canWrite=()=>false;h.ids['local-runs-consent'].checked=true;await h.controller.submit();assert.equal(h.calls.length,0);
 h.set({runs:[],correlation_id:'test'});await h.controller.refresh();assert.equal(h.calls.length,1);assert.equal(h.calls[0].opts.method,'GET');h.controller.dispose();
});
test('double submission is blocked while first POST waits',async()=>{
 const h=setup();let finish;h.set(()=>new Promise(r=>finish=r));h.ids['local-runs-consent'].checked=true;const first=h.controller.submit();h.ids['local-runs-consent'].checked=true;await h.controller.submit();assert.equal(h.calls.length,1);finish(run());await first;h.controller.dispose();
});
test('known server unknown permits only explicit freshly consented retry',async()=>{
 const h=setup();h.set(run('unknown'));h.ids['local-runs-consent'].checked=true;await h.controller.submit();assert.equal(h.calls.length,1);
 assert.equal(h.ids['local-runs-retry'].hidden,false);assert.equal(h.ids['local-runs-consent'].disabled,false);
 await h.controller.submit(true);assert.equal(h.calls.length,1);
 h.ids['local-runs-consent'].checked=true;await h.controller.submit();assert.equal(h.calls.length,1);
 h.set(run());await h.controller.submit(true);assert.equal(h.calls.length,2);assert.match(h.calls[1].path,/\/retry$/);h.controller.dispose();
});
test('consent change bubbling through form does not clear consent; scope change does',()=>{
 const h=setup(),consent=h.ids['local-runs-consent'],form=h.ids['dashboard-collection-form'];
 consent.checked=true;consent.events.change({target:consent});form.events.change({target:consent});assert.equal(consent.checked,true);assert.equal(h.ids['collect-dashboard'].disabled,false);
 form.events.change({target:form.elements.collection_start});assert.equal(consent.checked,false);assert.equal(h.ids['collect-dashboard'].disabled,true);h.controller.dispose();
});
test('mount GET restores older ready iframe and latest failed run without POST',async()=>{
 const h=setup();const latest=run('failed').run,ready=run('ready','c'.repeat(32)).run;
 h.bridge.canWrite=()=>false;h.set({runs:[latest,ready],correlation_id:'test'});await h.controller.mount();assert.equal(h.calls.length,1);assert.equal(h.calls[0].opts.method,'GET');assert.match(h.ids['local-runs-report'].children[0].src,new RegExp('c'.repeat(32)+'/report$'));assert.equal(h.ids['local-runs-retry'].hidden,false);assert.equal(h.ids['local-runs-retry'].disabled,true);assert.equal(h.timers.length,0);h.controller.dispose();
});
test('mount restores current pending run; GET failure retains previous report',async()=>{
 const h=setup();h.set({runs:[run().run,run('ready','c'.repeat(32)).run],correlation_id:'test'});await h.controller.mount();const frame=h.ids['local-runs-report'].children[0];assert.equal(h.timers.length,1);
 h.set(()=>{throw Error('PRIVATE')});await h.timers.shift()();assert.equal(h.ids['local-runs-report'].children[0],frame);assert.equal(h.calls.every(x=>x.opts.method==='GET'),true);assert.doesNotMatch(h.ids['local-runs-status'].textContent,/PRIVATE/);h.controller.dispose();
});

test('ambiguous POST only manually recovers exact path body and idempotency key',async()=>{
 const h=setup();h.set(()=>{throw Error('TRANSPORT_SECRET')});h.ids['local-runs-consent'].checked=true;await h.controller.submit();assert.equal(h.calls.length,1);
 const original=h.calls[0];assert.equal(h.ids['local-runs-recover'].hidden,false);await h.controller.submit();assert.equal(h.calls.length,1);
 h.set(run());await h.ids['local-runs-recover'].events.click();assert.equal(h.calls.length,2);assert.equal(h.calls[1].path,original.path);assert.deepEqual(h.calls[1].opts.body,original.opts.body);assert.equal(h.calls[1].opts.key,original.opts.key);assert.equal(h.ids['local-runs-recover'].hidden,true);h.controller.dispose();
});
test('retry transport failure recovers retry path and stays blocked after empty history',async()=>{
 const h=setup();h.set(run('failed'));h.ids['local-runs-consent'].checked=true;await h.controller.submit();
 h.set(()=>{throw Error('TRANSPORT')});h.ids['local-runs-consent'].checked=true;await h.controller.submit(true);const original=h.calls[1];
 h.set({runs:[],correlation_id:'test'});await h.controller.refresh();assert.equal(h.ids['local-runs-recover'].hidden,false);h.ids['local-runs-consent'].checked=true;await h.controller.submit();assert.equal(h.calls.length,3);
 h.set(run());await h.controller.recover();const recovered=h.calls[3];assert.match(recovered.path,/\/retry$/);assert.equal(recovered.path,original.path);assert.equal(recovered.opts.key,original.opts.key);assert.deepEqual(recovered.opts.body,original.opts.body);h.controller.dispose();
});
test('definite 422 INVALID_CONTRACT clears pending and allows editing and new consent',async()=>{
 const h=setup();h.set(run('ready'));h.ids['local-runs-consent'].checked=true;await h.controller.submit();const frame=h.ids['local-runs-report'].children[0];
 h.set(()=>{throw Object.assign(new Error('INVALID_CONTRACT'),{status:422})});h.ids['local-runs-consent'].checked=true;await h.controller.submit();
 assert.equal(h.ids['local-runs-recover'].hidden,true);assert.equal(h.ids['local-runs-consent'].disabled,false);assert.equal(h.ids['local-runs-consent'].checked,false);assert.equal(h.ids['local-runs-report'].children[0],frame);
 h.ids['dashboard-collection-form'].elements.collection_start.value='2026-11-02';h.ids['dashboard-collection-form'].elements.collection_end.value='2026-11-02';h.ids['local-runs-consent'].checked=true;h.set(run());await h.controller.submit();assert.equal(h.calls.length,3);assert.equal(h.calls[2].opts.body.start_date,'2026-11-02');assert.notEqual(h.calls[1].opts.key,h.calls[2].opts.key);h.controller.dispose();
});
test('409 COMMIT_UNKNOWN retains exact pending key for explicit recovery',async()=>{
 const h=setup();h.set(()=>{throw Object.assign(new Error('COMMIT_UNKNOWN'),{status:409})});h.ids['local-runs-consent'].checked=true;await h.controller.submit();assert.equal(h.ids['local-runs-recover'].hidden,false);const first=h.calls[0];
 h.set(run());await h.controller.recover();assert.equal(h.calls[1].opts.key,first.opts.key);assert.deepEqual(h.calls[1].opts.body,first.opts.body);assert.equal(h.calls[1].path,first.path);h.controller.dispose();
});
for(const [status,code] of [[408,'INVALID_CONTRACT'],[409,'CLEANUP_UNKNOWN'],[422,'UNRECOGNIZED'],[500,'PLAN_STALE'],[undefined,'INVALID_CONTRACT']]){
 test('ambiguous error retains key: '+status+' '+code,async()=>{
  const h=setup();h.set(()=>{throw Object.assign(new Error(code),{status})});h.ids['local-runs-consent'].checked=true;await h.controller.submit();assert.equal(h.ids['local-runs-recover'].hidden,false);const first=h.calls[0];h.set(run());await h.controller.recover();assert.equal(h.calls[1].opts.key,first.opts.key);h.controller.dispose();
 });
}
test('reused unit displays its closed unit label',async()=>{
 const h=setup(),response=run('ready');response.run.units[0].state='reused';h.set(response);h.ids['local-runs-consent'].checked=true;await h.controller.submit();assert.match(h.ids['local-runs-units'].children[0].textContent,/已复用/);h.controller.dispose();
});
test('unrecognized unit state cannot enter accepted progress',async()=>{
 const h=setup(),response=run('ready');response.run.units[0].state='forged';h.set(response);h.ids['local-runs-consent'].checked=true;await h.controller.submit();assert.equal(h.ids['local-runs-report'].children.length,0);assert.equal(h.ids['local-runs-recover'].hidden,false);h.controller.dispose();
});

test('run progress mirrors into open collection modal footer',async()=>{
 const h=setup();h.set(run());h.ids['local-runs-consent'].checked=true;await h.controller.submit();assert.equal(h.ids['dashboard-collection-status'].textContent,h.ids['local-runs-status'].textContent);assert.match(h.ids['dashboard-collection-status'].textContent,/执行中/);h.controller.dispose();
});
test('retry displays original units and ignores edited new collection dates',async()=>{
 const h=setup();h.set(run('failed'));h.ids['local-runs-consent'].checked=true;await h.controller.submit();const scope=h.ids['local-runs-retry-scope'];assert.equal(scope.hidden,false);assert.match(scope.textContent,/AUB.*2026-11-01/);assert.match(scope.textContent,/不使用/);
 h.ids['dashboard-collection-form'].elements.collection_start.value='2030-01-01';h.ids['dashboard-collection-form'].elements.collection_end.value='2030-01-02';h.ids['local-runs-consent'].checked=true;h.set(run());await h.controller.submit(true);assert.deepEqual(h.calls[1].opts.body,{accepted_once:true});assert.equal(scope.hidden,true);h.controller.dispose();
});

test('passive delayed mount never closes opened drawer and creates same ready iframe once',async()=>{
 const h=setup();let finish,closes=0,scrolls=0,creates=0;
 h.ids['dashboard-collection-drawer'].close=()=>{closes++;h.ids['dashboard-collection-drawer'].open=false};h.ids['local-runs-report'].scrollIntoView=()=>scrolls++;
 const original=h.ids['local-runs-report'].replaceChildren.bind(h.ids['local-runs-report']);h.ids['local-runs-report'].replaceChildren=(...items)=>{creates++;original(...items)};
 h.set(()=>new Promise(resolve=>finish=resolve));const mounting=h.controller.mount();h.ids['dashboard-collection-drawer'].open=true;
 finish({runs:[run('ready').run],correlation_id:'test'});await mounting;
 assert.equal(h.ids['dashboard-collection-drawer'].open,true);assert.equal(closes,0);assert.equal(scrolls,0);assert.equal(creates,1);h.controller.dispose();
});

test('outer chapter navigation posts only public token to existing opaque frame',async()=>{
 const h=setup(),messages=[];h.set(run('ready'));h.ids['local-runs-consent'].checked=true;await h.controller.submit();const frame=h.ids['local-runs-report'].children[0];frame.contentWindow={postMessage:(...args)=>messages.push(args)};let prevented=0;const before=h.calls.length;
 const anchor={getAttribute:()=> '#chapter-4'};h.host.events.click({target:{closest:()=>anchor},preventDefault(){prevented++}});
 assert.equal(prevented,1);assert.deepEqual(messages,[[{type:'cardbi-observed-navigate',chapter:'chapter-4'},'*']]);assert.equal(h.calls.length,before);assert.equal(h.ids['local-runs-report'].children[0],frame);
 const bad={getAttribute:()=> '#chapter-9'};h.host.events.click({target:{closest:()=>bad},preventDefault(){throw Error('unexpected')}});assert.equal(messages.length,1);h.controller.dispose();
});
test('chapter click without report blocks hidden legacy navigation and explains',()=>{
 const h=setup();let prevented=false;h.host.events.click({target:{closest:()=>({getAttribute:()=> '#chapter-1'})},preventDefault(){prevented=true}});assert.equal(prevented,true);assert.match(h.ids['local-runs-status'].textContent,/先选择或生成报告/);assert.equal(h.calls.length,0);h.controller.dispose();
});
