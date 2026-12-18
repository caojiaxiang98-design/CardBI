"""Actual page/controller/renderer JS, synthetic DOM and injected HTTP only."""

import json
from pathlib import Path
import shutil
import subprocess

import pytest

from tests.contract.test_dashboard_renderer import DOM, fixture as fixture
from tests.contract.test_dashboard_controller import payload as payload

STATIC = Path(__file__).resolve().parents[2] / "src/cardbi/web/static"

PAGE_DOM = r"""
Element.prototype.addEventListener=function(n,fn){this.events??=new Map();if(!this.events.has(n))this.events.set(n,new Set());this.events.get(n).add(fn)};
Element.prototype.removeEventListener=function(n,fn){this.events?.get(n)?.delete(fn)};
Element.prototype.fire=async function(n,target=this){await Promise.all([...(this.events?.get(n)||[])].map(fn=>fn({target,preventDefault(){}})))};
Object.defineProperty(Element.prototype,'options',{get(){return this.children.filter(x=>x.tagName==='OPTION')}});
Object.defineProperty(Element.prototype,'selectedOptions',{get(){return this.options.filter(x=>x.selected)}});
doc.hidden=false;doc.events=new Map();doc.addEventListener=Element.prototype.addEventListener;doc.removeEventListener=Element.prototype.removeEventListener;
const field=(form,name,tag='input')=>{const e=new Element(tag,doc);e.name=name;e.value='';e.checked=false;e.disabled=false;form.elements[name]=e;form.append(e);return e};
form.elements={};const analysis=form,af=new Element('fieldset',doc);af.disabled=true;form.append(af);
for(const name of ['start','end','comparison_start','comparison_end','comparison_enabled'])field(form,name);
const dimensions={payment_channel_id:'payment_channel_ids',owning_channel_id:'owning_channel_ids',merchant:'merchant_keys',currency:'currencies',card_type:'card_types',payment_type_id:'payment_type_ids',three_ds_tag:'three_ds_tags'};
const choose=(select,values)=>{select.replaceChildren(...values.map(value=>{const o=new Element('option',doc);o.value=value;o.textContent=value;o.selected=true;return o}))};
field(form,'institution_ids','select');
for(const name of Object.values(dimensions))field(form,name,'select');
const collectionForm=new Element('form',doc);collectionForm.id='dashboard-collection-form';collectionForm.elements={};
const cf=new Element('fieldset',doc);cf.disabled=true;collectionForm.append(cf);root.append(collectionForm);
for(const name of ['collection_start','collection_end','collection_consent'])field(collectionForm,name);
field(collectionForm,'collection_institution_ids','select');
for(const id of ['analysis-note','collection-note','dashboard-collection-status','dashboard-previous-collection','dashboard-snapshot-note']){
 const e=new Element('p',doc);e.id=id;root.append(e);
}
for(const id of ['dashboard-query','dashboard-refresh-status','dashboard-accept-snapshot','collect-dashboard','dashboard-new-collection','dashboard-recover-collection','formal-collection']){
 const e=new Element('button',doc);e.id=id;e.disabled=true;e.hidden=false;root.append(e);
}
for(const dimension of Object.keys(dimensions)){const e=new Element('button',doc);e.id='dashboard-more-'+dimension;e.disabled=true;e.hidden=false;root.append(e)}
const status=(snapshot='a'.repeat(64),ready=false)=>({status:{version:'cardbi.dashboard-status.v1',state:'available',reasons:[],snapshot_id:snapshot,dataset_sha256:'d'.repeat(64),scope:structuredClone(f.view.scope),coverage:structuredClone(f.view.coverage),cutoff_utc:f.view.cutoff_utc,worker_ready:ready,source_ready:ready,formal_enabled:false},correlation_id:'synthetic'});
const collection=(state='queued')=>({collection:{version:'cardbi.dashboard.v1',request_id:'request-1',state,submitted_at:'2026-10-27T00:00:00.000000Z',consent_expires_at:'2026-10-27T00:10:00.000000Z',plan_id:null,job_id:null,snapshot_id:null,safe_error:null},correlation_id:'synthetic'});
const deferred=()=>{let resolve,reject;const promise=new Promise((a,b)=>{resolve=a;reject=b});return {resolve,reject,promise}};
const calls=[],timers=new Map(),collectionMemory={value:null};let timerId=0,keyId=0,writable=true,latest=status(),handler=null;
async function request(path,options={}){
 calls.push({path,options});if(handler){const value=handler(path,options);if(value!==undefined)return await value}
 if(path==='/dashboard/status')return structuredClone(latest);
 if(path==='/dashboard/query'){
  if(options.body.selection.payment_channel_ids.includes('bad'))throw Object.assign(Error('UNKNOWN_DIMENSION'),{code:'UNKNOWN_DIMENSION'});
  const v=structuredClone(f.view);v.snapshot_id=options.body.snapshot_id;v.query_sha256=await controller.querySHA256(options.body);
  v.scope={...options.body.selection.scope,version:'cardbi.dashboard.v1'};
  v.coverage.cells=v.coverage.cells.filter(c=>v.scope.institution_ids.includes(c.batch_identity.institution_id));
  return {view:v,correlation_id:'synthetic'};
 }
 if(path==='/dashboard/options'){
  const q=options.body.query,dim=options.body.dimension,name=dimensions[dim];
  const opt=value=>({value:dim==='merchant'?null:value,merchant_key:dim==='merchant'?value:null,label:'Selected '+(typeof value==='string'?value:value.merchant_id)});
  const extra=dim==='merchant'?{institution_id:q.selection.scope.institution_ids[0],merchant_id:'000-next'}:dim==='currency'?'USD':'next';
  return {page:{version:'cardbi.dashboard-options.v1',snapshot_id:q.snapshot_id,dataset_sha256:'d'.repeat(64),query_sha256:await controller.querySHA256(q),dimension:dim,options:[opt(extra)],selected:q.selection[name].map(opt),next_cursor:options.body.after===null?'cursor-'+dim:null},correlation_id:'synthetic'};
 }
 if(path==='/dashboard/collect'||path==='/dashboard/collections/request-1')return collection();
 throw Error('UNEXPECTED_PATH');
}
const pageAPI=require(process.argv[6]);
const page=pageAPI.createDashboardPage(root,{request,canWrite:()=>writable,controller,rendererAPI:api,labels:f.labels,collectionMemory,
 newKey:()=> '00000000-0000-4000-8000-'+String(++keyId).padStart(12,'0'),
 setTimer:(fn,delay)=>{const id=++timerId;timers.set(id,{fn,delay});return id},clearTimer:id=>timers.delete(id)});
const settle=async()=>{for(let i=0;i<20;i++)await new Promise(r=>setImmediate(r))};
const collectReady=()=>{choose(collectionForm.elements.collection_institution_ids,['100570000001']);collectionForm.elements.collection_start.value='2026-10-17';collectionForm.elements.collection_end.value='2026-10-18';collectionForm.elements.collection_consent.checked=true};
"""


def run_js(f, body):
    script = Path(f.get("_page_script", STATIC / "dashboard.js"))
    assert script.is_file(), "Task6c page module missing"
    harness = (
        DOM
        + PAGE_DOM
        + "\n(async()=>{\n"
        + body
        + "\n})().then(()=>process.stdout.write('OK')).catch(e=>{console.error(e);process.exitCode=1});"
    )
    result = subprocess.run(
        [
            shutil.which("node"),
            "-",
            str(STATIC / "dashboard-controller.js"),
            str(STATIC / "dashboard-charts.js"),
            str(STATIC / "dashboard-renderer.js"),
            json.dumps(f, ensure_ascii=True),
            str(script),
        ],
        input=harness,
        text=True,
        encoding="utf-8",
        capture_output=True,
        check=False,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == "OK", "async page contract did not finish"


def test_available_status_initializes_read_query_and_all_seven_options(fixture):
    run_js(
        fixture,
        r"""
assert.equal(calls.length,0);await page.mount();
assert.equal(calls[0].path,'/dashboard/status');assert.equal(calls[0].options.method,'GET');
assert.equal(calls.filter(x=>x.path==='/dashboard/query').length,1);
assert.equal(calls.filter(x=>x.path==='/dashboard/options').length,7);
assert.equal(root.querySelectorAll('[data-chapter]').length,8);assert.notEqual(root.querySelector('#dashboard-report'),old);
assert.equal(af.disabled,false);assert.equal(root.querySelector('#collect-dashboard').disabled,true);
assert.equal(root.querySelector('#formal-collection').disabled,true);assert.equal(calls.filter(x=>x.path==='/dashboard/collect').length,0);
page.dispose();assert.equal(charts.size,0);assert.equal(timers.size,0);
""",
    )


@pytest.mark.parametrize("mode", ["reload", "unavailable", "401", "404"])
def test_readonly_or_unavailable_mount_never_posts_or_enables_collection(fixture, mode):
    fixture["mode"] = mode
    run_js(
        fixture,
        r"""
if(f.mode==='reload')writable=false;
if(f.mode==='unavailable')latest={status:{...latest.status,state:'unavailable',reasons:['MISSING_EVIDENCE'],snapshot_id:null,dataset_sha256:null,scope:null,coverage:null,cutoff_utc:null},correlation_id:'x'};
if(['401','404'].includes(f.mode))handler=path=>{if(path==='/dashboard/status')throw Object.assign(Error('AUTHENTICATION_REQUIRED'),{status:Number(f.mode)})};
await page.mount();assert.equal(calls.length,1);assert.equal(af.disabled,true);assert.equal(cf.disabled,true);
assert.equal(root.querySelector('#collect-dashboard').disabled,true);assert.equal(root.querySelector('#dashboard-report'),old);
page.dispose();
""",
    )


def test_all_option_pages_keep_selected_labels_and_exact_merchant_keys(fixture):
    run_js(
        fixture,
        r"""
await page.mount();choose(form.elements.payment_channel_ids,['01','02']);choose(form.elements.currencies,['PHP']);
choose(form.elements.merchant_keys,[JSON.stringify(f.query.selection.merchant_keys[0])]);await page.query();
for(const [dimension,name] of Object.entries(dimensions)){
 const before=form.elements[name].selectedOptions.map(o=>[o.value,o.textContent]);await page.loadOptions(dimension,true);
 assert.deepEqual(form.elements[name].selectedOptions.map(o=>[o.value,o.textContent]),before);
 const call=calls.filter(x=>x.path==='/dashboard/options'&&x.options.body.dimension===dimension).at(-1);
 assert.equal(call.options.body.after,'cursor-'+dimension);assert.equal(call.options.body.limit,50);
}
const q=calls.filter(x=>x.path==='/dashboard/query').at(-1).options.body;
assert.equal(q.selection.merchant_keys[0].merchant_id,'0003/分店');
assert.equal(calls.filter(x=>x.path==='/dashboard/collect').length,0);page.dispose();
""",
    )


def test_slow_analysis_and_options_cannot_overwrite_newer_forms_or_report(fixture):
    run_js(
        fixture,
        r"""
await page.mount();const waiting=deferred(),started=deferred();let hold=true;
handler=(path,req)=>{if(path==='/dashboard/query'&&req.body.selection.payment_channel_ids.includes('01')&&hold){started.resolve();return waiting.promise}};
choose(form.elements.payment_channel_ids,['01']);const a=page.query();await started.promise;
choose(form.elements.payment_channel_ids,['02']);await page.query();const acceptedRoot=root.querySelector('#dashboard-report'),sha=page.getState().acceptedQuerySHA;
hold=false;const stale=structuredClone(f.view);stale.query_sha256=await controller.querySHA256({snapshot_id:'a'.repeat(64),selection:{...f.query.selection,payment_channel_ids:['01'],currencies:[],merchant_keys:[]}});
waiting.resolve({view:stale,correlation_id:'x'});await a;
assert.equal(root.querySelector('#dashboard-report'),acceptedRoot);assert.equal(page.getState().acceptedQuerySHA,sha);
choose(form.elements.payment_channel_ids,['bad']);await page.query();assert.equal(root.querySelector('#dashboard-report'),acceptedRoot);
assert.ok(root.querySelector('#analysis-note').textContent.includes('旧'));page.dispose();
""",
    )


def test_snapshot_notification_requires_explicit_accept_and_keeps_failed_selection(fixture):
    run_js(
        fixture,
        r"""
await page.mount();choose(form.elements.payment_channel_ids,['02']);await page.query();const before=root.querySelector('#dashboard-report');
latest=status('b'.repeat(64));const n=calls.length;await page.refreshStatus();
assert.equal(calls.length,n+1);assert.equal(root.querySelector('#dashboard-report'),before);
assert.equal(form.elements.payment_channel_ids.selectedOptions[0].value,'02');
handler=(path,req)=>{if(path==='/dashboard/query'&&req.body.snapshot_id==='b'.repeat(64))throw {code:'UNKNOWN_DIMENSION'}};
await page.acceptSnapshot();assert.equal(root.querySelector('#dashboard-report'),before);
assert.equal(page.getState().pendingSnapshot,'b'.repeat(64));assert.equal(calls.filter(x=>x.path==='/dashboard/collect').length,0);
page.dispose();
""",
    )


def test_explicit_consent_click_deduplicates_and_unknown_recovery_reuses_key(fixture):
    run_js(
        fixture,
        r"""
latest=status('a'.repeat(64),true);await page.mount();collectReady();
const wait=deferred(),started=deferred();handler=path=>{if(path==='/dashboard/collect'){started.resolve();return wait.promise}};
const a=page.submitCollection(),b=page.submitCollection();await started.promise;
assert.equal(calls.filter(x=>x.path==='/dashboard/collect').length,1);wait.reject(Error('<private path>'));await Promise.all([a,b]);
assert.equal(page.getState().collection.state,'unknown');assert.equal(timers.size,0);
const first=calls.find(x=>x.path==='/dashboard/collect');handler=null;await page.recoverCollection();
const posts=calls.filter(x=>x.path==='/dashboard/collect');assert.equal(posts.length,2);
assert.equal(posts[1].options.key,first.options.key);assert.deepEqual(posts[1].options.body,first.options.body);
assert.equal(posts[1].options.body.accepted_once,true);assert.equal(keyId,1);
page.dispose();assert.equal(timers.size,0);
""",
    )


def test_collection_requires_readiness_consent_and_budget_scope(fixture):
    run_js(
        fixture,
        r"""
await page.mount();collectReady();await page.submitCollection();assert.equal(calls.filter(x=>x.path==='/dashboard/collect').length,0);
latest=status('a'.repeat(64),true);await page.refreshStatus();collectionForm.elements.collection_consent.checked=false;
await page.submitCollection();assert.equal(calls.filter(x=>x.path==='/dashboard/collect').length,0);
collectReady();collectionForm.elements.collection_start.value='2026-08-01';collectionForm.elements.collection_end.value='2026-08-07';
await page.submitCollection();assert.equal(calls.filter(x=>x.path==='/dashboard/collect').length,0);
collectReady();writable=false;await page.submitCollection();assert.equal(calls.filter(x=>x.path==='/dashboard/collect').length,0);page.dispose();
""",
    )


def test_poll_delays_terminal_stop_and_dispose_abort_pending_reads(fixture):
    run_js(
        fixture,
        r"""
latest=status('a'.repeat(64),true);await page.mount();collectReady();await page.submitCollection();
assert.equal([...timers.values()][0].delay,3000);
doc.hidden=true;const timer=[...timers.entries()][0];timers.delete(timer[0]);await timer[1].fn();
assert.equal([...timers.values()][0].delay,15000);
handler=path=>{if(path==='/dashboard/collections/request-1')return collection('succeeded')};
const final=[...timers.entries()][0];timers.delete(final[0]);await final[1].fn();assert.equal(timers.size,0);
const wait=deferred(),start=deferred();handler=(path,req)=>{if(path==='/dashboard/status'){start.resolve(req.signal);return wait.promise}};
const refresh=page.refreshStatus();const signal=await start.promise;page.dispose();assert.equal(signal.aborted,true);
wait.resolve(latest);await refresh;assert.equal(timers.size,0);assert.equal(charts.size,0);
""",
    )


def test_reset_filter_status_navigation_never_implicitly_collect(fixture):
    run_js(
        fixture,
        r"""
latest=status('a'.repeat(64),true);await page.mount();collectReady();
await page.reset();choose(form.elements.currencies,['PHP']);await form.fire('change',form.elements.currencies);
await page.refreshStatus();await page.loadOptions('currency');await settle();page.dispose();
assert.equal(calls.filter(x=>x.path==='/dashboard/collect').length,0);
assert.equal(timers.size,0);assert.equal(charts.size,0);
""",
    )


def test_late_collection_poll_cannot_resurrect_terminal_request(fixture):
    run_js(
        fixture,
        r"""
latest=status('a'.repeat(64),true);await page.mount();collectReady();await page.submitCollection();
const wait=deferred(),started=deferred();let reads=0;
handler=path=>{if(path==='/dashboard/collections/request-1'){if(++reads===1){started.resolve();return wait.promise}return collection('succeeded')}};
let t=[...timers.entries()][0];timers.delete(t[0]);const oldPoll=t[1].fn();await started.promise;
doc.hidden=true;for(const fn of doc.events.get('visibilitychange'))fn();
t=[...timers.entries()][0];timers.delete(t[0]);await t[1].fn();
assert.equal(page.getState().collection.state,'succeeded');
wait.resolve(collection('queued'));await oldPoll;
assert.equal(page.getState().collection.state,'succeeded');assert.equal(timers.size,0);page.dispose();
""",
    )


def test_malformed_pending_form_cancels_previous_analysis_before_late_reply(fixture):
    run_js(
        fixture,
        r"""
await page.mount();const before=root.querySelector('#dashboard-report'),wait=deferred(),started=deferred();let oldQuery;
handler=(path,req)=>{if(path==='/dashboard/query'){oldQuery=req.body;started.resolve();return wait.promise}};
choose(form.elements.payment_channel_ids,['01']);const pending=page.query();await started.promise;
choose(form.elements.merchant_keys,['{invalid json']);await page.query();
const v=structuredClone(f.view);v.query_sha256=await controller.querySHA256(oldQuery);
wait.resolve({view:v,correlation_id:'x'});await pending;
assert.equal(root.querySelector('#dashboard-report'),before);page.dispose();
""",
    )


def test_dashboard_route_exposes_page_asset_and_closed_initial_controls():
    from tests.contract.test_local_pages import mounted, UI

    test, ports, _ = mounted()
    response = test.get(UI + "/dashboard")
    assert 'src="/local-validation/assets/dashboard.js"' in response.text
    assert test.get(UI + "/assets/dashboard.js").status_code == 200
    for identity in (
        "dashboard-query",
        "dashboard-recover-collection",
        "dashboard-accept-snapshot",
    ):
        assert f'id="{identity}"' in response.text
    assert 'id="collect-dashboard" disabled' in response.text
    assert 'id="formal-collection" disabled' in response.text
    assert ports.source_calls == 0 and ports.calls == []


def test_unknown_budget_reference_survives_page_disposal_in_memory_only(fixture):
    run_js(
        fixture,
        r"""
latest=status('a'.repeat(64),true);await page.mount();collectReady();
handler=path=>{if(path==='/dashboard/collect')throw Error('ambiguous')};await page.submitCollection();
const first=calls.find(x=>x.path==='/dashboard/collect');page.dispose();handler=null;
const next=pageAPI.createDashboardPage(root,{request,canWrite:()=>writable,controller,rendererAPI:api,labels:f.labels,collectionMemory,
 newKey:()=>{keyId++;return 'unexpected-new-key'},setTimer:(fn,delay)=>{const id=++timerId;timers.set(id,{fn,delay});return id},clearTimer:id=>timers.delete(id)});
await next.mount();collectReady();await next.submitCollection();
assert.equal(calls.filter(x=>x.path==='/dashboard/collect').length,1);
await next.recoverCollection();const posts=calls.filter(x=>x.path==='/dashboard/collect');
assert.equal(posts.length,2);assert.equal(posts[1].options.key,first.options.key);assert.equal(keyId,1);next.dispose();
""",
    )


def test_closed_poll_errors_stop_after_three_reads_without_resubmission(fixture):
    run_js(
        fixture,
        r"""
latest=status('a'.repeat(64),true);await page.mount();collectReady();await page.submitCollection();
handler=path=>{if(path==='/dashboard/collections/request-1'){const c=collection();c.collection.safe_error='FORGED_REASON';return c}};
for(let i=0;i<3;i++){const t=[...timers.entries()][0];assert.ok(t);timers.delete(t[0]);await t[1].fn()}
assert.equal(page.getState().collection.state,'unknown');assert.equal(timers.size,0);
assert.equal(calls.filter(x=>x.path==='/dashboard/collect').length,1);page.dispose();
""",
    )


def test_actual_memory_session_bridge_forwards_csrf_abort_and_clears_logout_budget(fixture):
    run_js(
        fixture,
        r"""
page.dispose();root.dataset={view:'login'};
const login=new Element('form',doc),loginButton=new Element('button',doc),input=new Element('input',doc),logout=new Element('button',doc);
login.append(loginButton);input.value='synthetic-bootstrap';logout.id='logout';root.append(logout);
for(const [id,value] of [['dashboard-labels',f.labels],['dashboard-chart-models',[]],['dashboard-actions-capabilities',{analysis_build:true,archives:true}]]){const e=new Element('script',doc);e.id=id;e.textContent=JSON.stringify(value);root.append(e)}
const originalQuery=doc.querySelector;
doc.querySelector=selector=>{
 if(selector==='#local-main')return root;
 if(selector==='#login-form')return root.dataset.view==='login'?login:null;
 if(selector==='#bootstrap-code')return input;
 if(selector==='#logout')return root.dataset.view==='login'?null:logout;
 if(root.dataset.view==='login'&&['#dashboard-labels','#dashboard-chart-models'].includes(selector))return null;
 return root.querySelector(selector);
};
doc.querySelectorAll=selector=>root.querySelectorAll(selector);
doc.importNode=node=>node;doc.head=new Element('head',doc);
doc.head.append=node=>{queueMicrotask(()=>node.onload?.())};
global.location={origin:'http://127.0.0.1:8091',pathname:'/local-validation/login',search:'',hash:'',reload(){throw Error('unexpected reload')}};
global.history={pushState(state,title,url){const u=new URL(url);global.location.pathname=u.pathname;global.location.search=u.search;global.location.hash=u.hash}};
global.DOMParser=class{parseFromString(view){root.dataset.view=view;return{title:view,querySelector:()=>root,body:{className:'',children:[root]}}}};
const mounted=deferred();let live,lastBridge;const network=[];
global.CardBIDashboardController=controller;global.CardBIDashboardRenderer=api;
global.TomSelect=function(){};
global.CardBIDashboardShell={createDashboardShell(){return{dispose(){}}}};
let lastActionsBridge;
global.CardBIDashboardActions={createDashboardActions(host,bridge){lastActionsBridge=bridge;bridge.memory.value={build:{identity:'synthetic-only'}};return{refresh(){},dispose(){bridge.memory.value={build:{identity:'preserved-on-disposal'}}}}}};
global.CardBIDashboardPage={createDashboardPage(host,bridge){lastBridge=bridge;live=pageAPI.createDashboardPage(host,bridge);return{...live,mount:()=>live.mount().then(x=>{mounted.resolve();return x})}}};
global.fetch=async(path,options)=>{
 network.push({path,options});
 if(path.endsWith('/auth/session'))return{ok:true,status:200,json:async()=>({csrf_token:'synthetic-memory-only'})};
 if(path.endsWith('/auth/logout'))return{ok:true,status:200,json:async()=>({})};
 if(path.startsWith('/api/v1/local-validation/dashboard/')){
  const value=await request(path.slice('/api/v1/local-validation'.length),{method:options.method,body:options.body?JSON.parse(options.body):undefined,key:options.headers['Idempotency-Key'],signal:options.signal});
  return{ok:true,status:200,json:async()=>value};
 }
 return{ok:true,url:path,text:async()=>path.endsWith('/login')?'login':'dashboard'};
};
global.window=global;latest=status('a'.repeat(64),true);
require(process.argv[6].replace(/dashboard\.js$/,'local-validation.js'));
await login.fire('submit');await mounted.promise;
const queryHTTP=network.find(x=>x.path.endsWith('/dashboard/query'));
assert.equal(queryHTTP.options.headers['X-CSRF-Token'],'synthetic-memory-only');assert.ok(queryHTTP.options.signal instanceof AbortSignal);
assert.equal(input.value,'');collectReady();handler=path=>{if(path==='/dashboard/collect')throw Error('ambiguous')};
await live.submitCollection();assert.ok(lastBridge.collectionMemory.value);
const waiting=deferred(),started=deferred();handler=(path,req)=>{if(path==='/dashboard/query'){started.resolve(req.signal);return waiting.promise}};
const pending=live.query();const signal=await started.promise;await logout.fire('click');
assert.equal(signal.aborted,true);assert.equal(lastBridge.collectionMemory.value,null);
assert.equal(lastActionsBridge.memory.value,null);
waiting.resolve({view:f.view,correlation_id:'x'});await pending;
assert.equal(root.dataset.view,'login');assert.equal(charts.size,0);assert.equal(timers.size,0);
""",
    )


@pytest.mark.parametrize(
    "state",
    ["succeeded", "expired", "failed", "unknown", "queued", "planning", "confirmed", "running"],
)
def test_new_independent_request_requires_explicit_known_completion(fixture, state):
    fixture["completion"] = state
    run_js(
        fixture,
        r"""
latest=status('a'.repeat(64),true);await page.mount();collectReady();await collectionForm.fire('change',collectionForm.elements.collection_consent);
assert.equal(root.querySelector('#collect-dashboard').disabled,false);
assert.ok(!root.querySelector('#collect-dashboard').textContent.includes('暂不可用'));
handler=path=>{if(path==='/dashboard/collect')return collection(f.completion)};
await Promise.all([page.submitCollection(),page.submitCollection()]);
const before=structuredClone(collectionMemory.value),message=root.querySelector('#dashboard-collection-status').textContent;
const allowed=['succeeded','expired'].includes(f.completion);
assert.equal(root.querySelector('#dashboard-new-collection').hidden,!allowed);
await page.newCollection();assert.equal(calls.filter(x=>x.path==='/dashboard/collect').length,1);
assert.equal(keyId,1);
assert.equal(root.querySelector('#dashboard-collection-status').textContent,message);
if(allowed){
 assert.equal(collectionForm.elements.collection_consent.checked,false);
 assert.equal(page.getState().collection,null);assert.equal(collectionMemory.value.previous.requestId,before.requestId);
 collectReady();collectionForm.elements.collection_start.value='2026-10-19';collectionForm.elements.collection_end.value='2026-10-19';
 await Promise.all([page.submitCollection(),page.submitCollection()]);
 const posts=calls.filter(x=>x.path==='/dashboard/collect');assert.equal(posts.length,2);
 assert.notEqual(posts[0].options.key,posts[1].options.key);assert.notDeepEqual(posts[0].options.body,posts[1].options.body);
 assert.ok(root.querySelector('#dashboard-previous-collection').textContent.includes(before.requestId));
}else{assert.deepEqual(collectionMemory.value,before);assert.equal(page.getState().collection.request_id,before.requestId)}
assert.equal(root.querySelector('#formal-collection').disabled,true);page.dispose();
""",
    )


def test_collect_caption_tracks_readiness_credentials_consent_and_pending(fixture):
    run_js(
        fixture,
        r"""
const button=root.querySelector('#collect-dashboard');button.textContent='一键采集（暂不可用）';
await page.mount();assert.equal(button.disabled,true);assert.ok(button.textContent.includes('暂不可用'));
latest=status('a'.repeat(64),true);await page.refreshStatus();collectReady();await collectionForm.fire('change',collectionForm.elements.collection_consent);
assert.equal(button.disabled,false);assert.equal(button.textContent,'一键采集');
writable=false;await collectionForm.fire('change',collectionForm.elements.collection_consent);assert.equal(button.disabled,true);assert.ok(button.textContent.includes('暂不可用'));
writable=true;await collectionForm.fire('change',collectionForm.elements.collection_consent);await page.submitCollection();
assert.equal(button.disabled,true);assert.equal(button.textContent,'本次采集已提交');assert.equal(root.querySelector('#formal-collection').disabled,true);page.dispose();
""",
    )


def test_scope_denial_does_not_destroy_live_session_or_old_accepted_report(fixture):
    run_js(
        fixture,
        r"""
await page.mount();const oldReport=root.querySelector('#dashboard-report');
handler=(path,req)=>{if(path==='/dashboard/query'&&req.body.selection.payment_channel_ids.includes('denied'))throw {code:'UNAUTHORIZED',status:403}};
choose(form.elements.payment_channel_ids,['denied']);await page.query();
assert.equal(root.querySelector('#dashboard-report'),oldReport);assert.equal(af.disabled,false);
choose(form.elements.payment_channel_ids,['02']);await page.query();assert.notEqual(root.querySelector('#dashboard-report'),oldReport);page.dispose();
""",
    )


@pytest.mark.parametrize("terminal", ["failed", "expired", "unknown", "succeeded"])
def test_terminal_collection_status_stops_polling_without_auto_query_or_submit(fixture, terminal):
    fixture["terminal"] = terminal
    run_js(
        fixture,
        r"""
latest=status('a'.repeat(64),true);await page.mount();collectReady();await page.submitCollection();
const queries=calls.filter(x=>x.path==='/dashboard/query').length;
handler=path=>{if(path==='/dashboard/collections/request-1'){const c=collection(f.terminal);if(f.terminal==='succeeded')c.collection.snapshot_id='b'.repeat(64);return c}};
const t=[...timers.entries()][0];timers.delete(t[0]);await t[1].fn();
assert.equal(page.getState().collection.state,f.terminal);assert.equal(timers.size,0);
assert.equal(calls.filter(x=>x.path==='/dashboard/collect').length,1);
assert.equal(calls.filter(x=>x.path==='/dashboard/query').length,queries);
if(f.terminal==='succeeded')assert.equal(page.getState().pendingSnapshot,'b'.repeat(64));page.dispose();
""",
    )
