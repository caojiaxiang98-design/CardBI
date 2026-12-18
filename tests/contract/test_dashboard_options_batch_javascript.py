"""Actual JS batch controller/page, Node fake ports only; no HTTP/server."""

import json
from pathlib import Path
import shutil
import subprocess

import pytest

from tests.contract.test_dashboard_controller import payload as payload, run_js as controller_js
from tests.contract.test_dashboard_renderer import DOM, fixture as fixture
from tests.contract.test_dashboard_javascript import PAGE_DOM

STATIC = Path(__file__).resolve().parents[2] / "src/cardbi/web/static"
HELPERS = r"""
const dims={payment_channel_id:'payment_channel_ids',owning_channel_id:'owning_channel_ids',merchant:'merchant_keys',currency:'currencies',card_type:'card_types',payment_type_id:'payment_type_ids',three_ds_tag:'three_ds_tags'};
async function batchFor(q,limit=50){
 const sha=await querySHA256(q),pages={};
 for(const [dimension,name] of Object.entries(dims)){
  const item=value=>({value:dimension==='merchant'?null:value,merchant_key:dimension==='merchant'?value:null,label:'<b>literal</b> '+(typeof value==='string'?value:value.merchant_id)});
  const extra=dimension==='merchant'?{institution_id:q.selection.scope.institution_ids[0],merchant_id:'000-next'}:dimension==='currency'?'USD':'next';
  pages[dimension]={version:'cardbi.dashboard-options.v1',snapshot_id:q.snapshot_id,dataset_sha256:'d'.repeat(64),query_sha256:sha,dimension,options:[item(extra)].slice(0,limit),selected:(q.selection[name]||[]).map(item),next_cursor:'cursor-'+dimension};
 }
 return {batch:{version:'cardbi.dashboard-options-batch.v1',snapshot_id:q.snapshot_id,dataset_sha256:'d'.repeat(64),query_sha256:sha,pages},correlation_id:'synthetic'};
}
"""


def test_controller_batch_is_one_post_after_accepted_query_and_one_callback(payload):
    controller_js(
        payload,
        HELPERS
        + r"""
const calls=[],batches=[];const c=createDashboardController(async(path,req)=>{calls.push({path,req});return path.endsWith('/query')?response():batchFor(req.body.query,req.body.limit)}, {onOptionsBatch:x=>batches.push(x)});
assert.equal(await c.optionsBatch(),null);assert.equal(calls.length,0);
await c.query(f.query);await c.optionsBatch();
assert.equal(calls.length,2);assert.ok(calls[1].path.endsWith('/options-batch'));
assert.equal(calls[1].req.method,'POST');assert.deepEqual(calls[1].req.body,{query:f.query,limit:50});
assert.equal(batches.length,1);assert.equal(Object.keys(batches[0].batch.pages).length,7);assert.ok(Object.isFrozen(batches[0].batch.pages));
""",
    )


@pytest.mark.parametrize(
    "mutation",
    [
        "delete r.batch.pages.currency",
        "r.batch.pages.extra=r.batch.pages.currency",
        "r.batch.pages.currency.query_sha256='e'.repeat(64)",
        "r.batch.pages.currency.dataset_sha256='e'.repeat(64)",
        "r.batch.pages.currency.snapshot_id='e'.repeat(64)",
        "r.batch.dataset_sha256='e'.repeat(64)",
        "r.batch.pages.currency.dimension='card_type'",
        "r.batch.version='wrong'",
        "r.batch.pages.payment_channel_id.selected=[]",
        "r.batch.pages.currency.options=Array(51).fill(r.batch.pages.currency.options[0])",
    ],
)
def test_controller_rejects_whole_malformed_batch(payload, mutation):
    controller_js(
        payload,
        HELPERS
        + r"""
let accepted=0,errors=[];const c=createDashboardController(async(path,req)=>{if(path.endsWith('/query'))return response();const r=await batchFor(req.body.query);MUTATION;return r},{onOptionsBatch:()=>accepted++,onError:e=>errors.push(e)});
await c.query(f.query);assert.equal(await c.optionsBatch(),null);assert.equal(accepted,0);assert.equal(errors.length,1);assert.ok(c.getState().acceptedView);
""".replace("MUTATION", mutation),
    )


@pytest.mark.parametrize("action", ["reset", "snapshot", "query", "newbatch", "destroy", "401"])
def test_batch_stale_and_auth_responses_never_accept(payload, action):
    payload["action"] = action
    controller_js(
        payload,
        HELPERS
        + r"""
const waiting=deferred(),started=deferred(),batches=[],calls=[];let first=true;
const c=createDashboardController(async(path,req)=>{calls.push({path,req});if(path.endsWith('/query'))return response();if(first){first=false;started.resolve();return waiting.promise}if(path.endsWith('/options-batch'))return batchFor(req.body.query);throw {status:401}}, {onOptionsBatch:x=>batches.push(x)});
await c.query(f.query);const slow=c.optionsBatch();await started.promise;
if(f.action==='reset')c.reset();if(f.action==='snapshot')c.acceptPublished('b'.repeat(64));if(f.action==='query')await c.query(f.query);
if(f.action==='newbatch')await c.optionsBatch();if(f.action==='destroy')c.destroy();if(f.action==='401')await c.options('currency');
waiting.resolve(await batchFor(f.query));await slow;
assert.equal(batches.length,f.action==='newbatch'?1:0);assert.equal(calls[1].req.signal.aborted,true);
""",
    )


PAGE_SETUP = (
    HELPERS.replace("querySHA256(q)", "controller.querySHA256(q)").replace(
        "const dims=", "const dims="
    )
    + r"""
handler=(path,req)=>path==='/dashboard/options-batch'?batchFor(req.body.query,req.body.limit):undefined;
"""
)


def page_js(f, body):
    harness = DOM + PAGE_DOM.replace(
        "const page=pageAPI.createDashboardPage",
        PAGE_SETUP + "\nconst page=pageAPI.createDashboardPage",
    ).replace(
        "{request,canWrite:()=>writable,controller,",
        "{readCapabilities:f.read_capabilities,request,canWrite:()=>writable,controller,",
    )
    result = subprocess.run(
        [
            shutil.which("node"),
            "-",
            str(STATIC / "dashboard-controller.js"),
            str(STATIC / "dashboard-charts.js"),
            str(STATIC / "dashboard-renderer.js"),
            json.dumps(f, ensure_ascii=True),
            str(STATIC / "dashboard.js"),
        ],
        input=harness
        + "\n(async()=>{\n"
        + body
        + "\n})().then(()=>process.stdout.write('OK')).catch(e=>{console.error(e);process.exitCode=1});",
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == "OK"


def test_enabled_page_batch_and_old_more_keep_limit_cursor_labels(fixture):
    fixture["read_capabilities"] = {"options_batch": True}
    page_js(
        fixture,
        r"""
await page.mount();assert.equal(calls.filter(x=>x.path==='/dashboard/query').length,1);
assert.equal(calls.filter(x=>x.path==='/dashboard/options-batch').length,1);assert.equal(calls.filter(x=>x.path==='/dashboard/options').length,0);
for(const [dim,name] of Object.entries(dimensions)){
 assert.ok(form.elements[name].options[0].textContent.startsWith('<b>literal</b> '));
 await page.loadOptions(dim,true);const req=calls.at(-1);assert.equal(req.path,'/dashboard/options');assert.equal(req.options.body.after,'cursor-'+dim);assert.equal(req.options.body.limit,50);
}
assert.equal(root.querySelectorAll('[data-chapter]').length,8);assert.equal(calls.filter(x=>x.path==='/dashboard/collect').length,0);page.dispose();
""",
    )


@pytest.mark.parametrize(
    "bad",
    [
        None,
        {},
        {"options_batch": 1},
        {"options_batch": "true"},
        {"options_batch": True, "extra": False},
    ],
)
def test_present_invalid_page_capabilities_reject_before_any_mount(fixture, bad):
    fixture["bad"] = bad
    page_js(
        fixture,
        r"""
page.dispose();const before=calls.length;
assert.throws(()=>pageAPI.createDashboardPage(root,{request,canWrite:()=>true,controller,rendererAPI:api,labels:f.labels,readCapabilities:f.bad}),/INVALID_CONTRACT/);
assert.equal(calls.length,before);
""",
    )


@pytest.mark.parametrize("limit", [1, 100, 0, 101, True, "50"])
def test_controller_batch_limit_bounds_and_single_more_wire(payload, limit):
    payload["limit"] = limit
    controller_js(
        payload,
        HELPERS
        + r"""
const calls=[];const c=createDashboardController(async(path,req)=>{calls.push({path,req});if(path.endsWith('/query'))return response();if(path.endsWith('/options-batch'))return batchFor(req.body.query,req.body.limit);return page()},{});
await c.query(f.query);const result=await c.optionsBatch(f.limit);const valid=typeof f.limit==='number'&&[1,100].includes(f.limit);
assert.equal(calls.length,valid?2:1);assert.equal(Boolean(result),valid);
if(valid){await c.options('payment_channel_id',result.batch.pages.payment_channel_id.next_cursor,f.limit);assert.equal(calls.at(-1).req.body.limit,f.limit);assert.equal(calls.at(-1).req.body.after,'cursor-payment_channel_id');assert.ok(calls.at(-1).path.endsWith('/options'))}
""",
    )


def test_batch_aggregate_budget_rejects_without_raising_existing_limits(payload):
    controller_js(
        payload,
        HELPERS
        + r"""
let accepted=0;const c=createDashboardController(async(path,req)=>{if(path.endsWith('/query'))return response();const r=await batchFor(req.body.query);for(const [dim,p] of Object.entries(r.batch.pages))p.options=Array.from({length:50},(_,i)=>({value:dim==='merchant'?null:dim==='currency'?String.fromCharCode(65+Math.floor(i/26),65+i%26)+'A':String(i),merchant_key:dim==='merchant'?{institution_id:req.body.query.selection.scope.institution_ids[0],merchant_id:String(i)}:null,label:'界'.repeat(4096)}));return r},{onOptionsBatch:()=>accepted++});
await c.query(f.query);assert.equal(await c.optionsBatch(),null);assert.equal(accepted,0);
""",
    )


def test_failed_new_query_cannot_batch_old_accepted_query(payload):
    controller_js(
        payload,
        HELPERS
        + r"""
const calls=[];let broken=false;const c=createDashboardController(async(path,req)=>{calls.push(path);if(broken)throw {code:'UNKNOWN_DIMENSION'};return response()});
await c.query(f.query);broken=true;const changed=clone(f.query);changed.selection.payment_channel_ids=['different'];await c.query(changed);
const n=calls.length;assert.equal(await c.optionsBatch(),null);assert.equal(calls.length,n);assert.ok(c.getState().acceptedView);
""",
    )


@pytest.mark.parametrize("action", ["query", "reset", "dispose"])
def test_page_drops_late_batch_without_partial_dom_or_more(fixture, action):
    fixture.update(read_capabilities={"options_batch": True}, action=action)
    page_js(
        fixture,
        r"""
await page.mount();const waiting=deferred(),started=deferred();let delayed=true,oldQuery;
handler=(path,req)=>{if(path==='/dashboard/options-batch'){if(delayed){oldQuery=req.body.query;started.resolve(req.signal);return waiting.promise}return batchFor(req.body.query)}};
const work=page.query();const signal=await started.promise;
if(f.action==='query'){delayed=false;await page.query()}if(f.action==='reset')await page.reset();if(f.action==='dispose')page.dispose();
const expected=Object.values(dimensions).map(n=>[...form.elements[n].options]);waiting.resolve(await batchFor(oldQuery));await work;
assert.equal(signal.aborted,true);for(const [i,n]of Object.values(dimensions).entries())assert.deepEqual(form.elements[n].options,expected[i]);page.dispose();
""",
    )


@pytest.mark.parametrize("mode", ["missing", "false", "readonly"])
def test_missing_false_capability_and_readonly_compatibility(fixture, mode):
    fixture["mode"] = mode
    if mode != "missing":
        fixture["read_capabilities"] = {"options_batch": mode == "readonly"}
    page_js(
        fixture,
        r"""
if(f.mode==='readonly')writable=false;await page.mount();assert.equal(calls.filter(x=>x.path==='/dashboard/options-batch').length,0);
assert.equal(calls.filter(x=>x.path==='/dashboard/options').length,f.mode==='readonly'?0:7);page.dispose();
""",
    )


@pytest.mark.parametrize("failure", ["missing", "transport", "prepare", "commit", "401"])
def test_failed_batch_preserves_all_dropdowns_disables_old_more_no_fallback(fixture, failure):
    fixture.update(read_capabilities={"options_batch": True}, failure=failure)
    page_js(
        fixture,
        r"""
await page.mount();const prior=Object.values(dimensions).map(n=>[...form.elements[n].options]);const before=calls.length,oldReport=root.querySelector('#dashboard-report');
handler=(path,req)=>{if(path!=='/dashboard/options-batch')return undefined;return(async()=>{if(f.failure==='transport')throw Error('private');if(f.failure==='401')throw {status:401};const r=await batchFor(req.body.query);if(f.failure==='missing')delete r.batch.pages.three_ds_tag;return r})()};
const create=doc.createElement;let count=0;doc.createElement=function(tag){if(f.failure==='prepare'&&tag==='option'&&++count===7)throw Error('private prepare');return create.call(this,tag)};
const last=form.elements.three_ds_tags,replace=last.replaceChildren;let once=true;
if(f.failure==='commit')last.replaceChildren=function(...nodes){if(once){once=false;throw Error('private commit')}return replace.apply(this,nodes)};
await page.query();doc.createElement=create;last.replaceChildren=replace;
assert.equal(calls.slice(before).filter(x=>x.path==='/dashboard/options').length,0);
for(const [i,name] of Object.values(dimensions).entries())assert.deepEqual(form.elements[name].options,prior[i]);
for(const dim of Object.keys(dimensions))assert.equal(root.querySelector('#dashboard-more-'+dim).disabled,true);
assert.ok(page.getAcceptedQuery());assert.notEqual(root.querySelector('#dashboard-report'),oldReport);if(f.failure==='401')assert.equal(af.disabled,true);page.dispose();
""",
    )


def test_batch_response_after_credential_loss_preserves_old_options(fixture):
    fixture["read_capabilities"] = {"options_batch": True}
    page_js(
        fixture,
        r"""
await page.mount();const prior=Object.values(dimensions).map(n=>[...form.elements[n].options]),waiting=deferred(),started=deferred();let q;
handler=(path,req)=>{if(path==='/dashboard/options-batch'){q=req.body.query;started.resolve();return waiting.promise}};
const work=page.query();await started.promise;writable=false;waiting.resolve(await batchFor(q));await work;
for(const [i,n]of Object.values(dimensions).entries())assert.deepEqual(form.elements[n].options,prior[i]);
const n=calls.length;await page.loadOptions('currency',true);assert.equal(calls.length,n);page.dispose();
""",
    )


@pytest.mark.parametrize("mode", ["missing", "true", "false", "invalid", "malformed"])
def test_actual_local_validation_bridge_reads_static_json_without_http(fixture, mode):
    fixture["bridge_mode"] = mode
    page_js(
        fixture,
        r"""
page.dispose();root.dataset={view:'dashboard'};
for(const [id,value]of [['dashboard-labels',f.labels],['dashboard-chart-models',[]]]){const e=new Element('script',doc);e.id=id;e.textContent=JSON.stringify(value);root.append(e)}
if(f.bridge_mode!=='missing'){const e=new Element('script',doc);e.id='dashboard-read-capabilities';e.textContent=f.bridge_mode==='malformed'?'{bad':JSON.stringify({options_batch:f.bridge_mode==='invalid'?'true':f.bridge_mode==='true'});root.append(e)}
doc.querySelector=s=>s==='#local-main'?root:root.querySelector(s);doc.querySelectorAll=s=>root.querySelectorAll(s);
global.location={origin:'http://127.0.0.1:8091',pathname:'/local-validation/dashboard',search:'',hash:''};
global.CardBIDashboard=chartAPI;global.CardBIDashboardController=controller;global.CardBIDashboardRenderer=api;global.CardBIDashboardActions={};
global.TomSelect=function(){};global.CardBIDashboardShell={createDashboardShell(){return{dispose(){}}}};
let seen,mounts=0,live;
global.CardBIDashboardPage={createDashboardPage(host,bridge){seen=bridge.readCapabilities;live=pageAPI.createDashboardPage(host,bridge);return{...live,mount(){mounts++;return Promise.resolve(null)}}}};
global.fetch=()=>{throw Error('NO_HTTP')};
require(require('node:path').join(require('node:path').dirname(process.argv[6]),'local-validation.js'));await settle();
if(f.bridge_mode==='malformed'){assert.equal(mounts,0);assert.equal(seen,undefined)}
else if(f.bridge_mode==='invalid'){assert.equal(mounts,0);assert.deepEqual(seen,{options_batch:'true'})}
else{assert.equal(mounts,1);assert.deepEqual(seen,f.bridge_mode==='missing'?undefined:{options_batch:f.bridge_mode==='true'})}
live?.dispose();assert.equal(charts.size,0);
""",
    )
