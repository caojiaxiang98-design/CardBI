"""Task9 source-free page contracts; actual app, guards, templates and JS controller."""

from importlib import import_module, util
from pathlib import Path
import shutil
import subprocess

import pytest

from tests.contract.test_local_api import BASE, client, settings

ROOT = Path(__file__).resolve().parents[2]
UI = "/local-validation"


def mounted(logged_in=True):
    test, ports, sessions = client(logged_in)
    module = import_module("cardbi.local_validation.pages")
    from cardbi.local_validation.ports import LocalServices
    from tests.unit.local_validation.test_console_service import service

    if test.get(UI + "/login").status_code == 404:
        test.app.include_router(
            module.router(LocalServices(sessions, service(ports)[0]), settings())
        )
    return test, ports, sessions


def test_ui_entry_exists_before_any_publication():
    test, _, _ = client(False)
    if util.find_spec("cardbi.local_validation.pages"):
        test = mounted(False)[0]
    response = test.get(UI + "/login")
    assert response.status_code == 200, "Task9 login entry is missing"
    assert 'type="password"' in response.text
    assert 'action="/api/v1/local-validation/auth/session"' in response.text
    assert "非正式验证 / 本机个人 CLI" in response.text


@pytest.mark.parametrize("path", ["", "/new", "/jobs/job1", "/reports/snapshot1"])
def test_pages_require_existing_authenticator(path):
    test, ports, _ = mounted(False)
    response = test.get(UI + path, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == UI + "/login"
    assert ports.calls == []


def test_first_empty_workbench_truthful_readiness_disabled_formal_and_safe_headers():
    test, ports, _ = mounted()
    response = test.get(UI)
    assert response.status_code == 200
    for text in ("尚无本地任务", "cardbi-v220", "Worker 状态未知", "来源就绪状态未知"):
        assert text in response.text
    assert 'id="formal-collection" disabled' in response.text
    assert response.headers["cache-control"] == "no-store"
    assert "script-src 'self'" in response.headers["content-security-policy"]
    assert "unsafe-inline" not in response.headers["content-security-policy"]
    assert ports.calls == []


def test_new_has_separate_channels_composite_merchants_explicit_confirmation_no_source():
    test, ports, _ = mounted()
    response = test.get(UI + "/new")
    assert response.status_code == 200
    for name in ("payment_channel_ids", "owning_channel_ids", "merchant_keys"):
        assert f'name="{name}"' in response.text
    for text in ("采集后可选", "各授权 1 次来源启动", "失败停止，不自动重采", "Asia/Shanghai"):
        assert text in response.text
    assert 'id="confirm-plan" type="button" disabled' in response.text
    assert ports.calls == [] and ports.source_calls == 0


def test_job_reload_is_read_only_and_private_fields_never_rendered():
    test, ports, _ = mounted()
    for _ in range(2):
        response = test.get(UI + "/jobs/job1")
        assert response.status_code == 200
        assert "来源执行中，暂无线性进度" in response.text
        assert 'aria-live="polite"' in response.text
        assert "SECRET-owner" not in response.text
        assert "fencing_token" not in response.text
    assert ports.calls == [] and ports.source_calls == 0


def test_report_embeds_same_authenticated_frozen_snapshot_not_render_today(monkeypatch):
    test, ports, _ = mounted()
    from cardbi.local_validation import rendering
    from tests.unit.local_validation.test_report_builder import builder, fixture, spec

    bundle, receipts = fixture(empty=True)
    envelope = builder(bundle).build(receipts, spec())
    frozen = rendering.render_local_html(envelope)

    def resolve(identity, actor):
        ports.authorized(actor)
        assert identity == envelope.snapshot_id
        return envelope

    def html(identity, actor):
        resolve(identity, actor)
        return frozen

    ports.resolve = resolve
    ports.resolve_html = html

    def forbidden(*args, **kwargs):
        raise AssertionError("Page must never render historical HTML again")

    monkeypatch.setattr(rendering, "render_local_html", forbidden)
    path = "/reports/" + envelope.snapshot_id
    response = test.get(UI + path)
    assert response.status_code == 200
    assert 'sandbox=""' in response.text
    assert f'src="{BASE}{path}/preview"' in response.text
    assert f'href="{BASE}{path}/html"' in response.text
    assert envelope.snapshot_id in response.text
    assert '"payment_channel_ids"' in response.text
    assert "object at 0x" not in response.text
    for chapter in range(1, 9):
        assert f'data-chapter="{chapter}"' in response.text
    assert test.get(BASE + path + "/preview").content == frozen
    assert test.get(BASE + path + "/html").content == frozen
    assert "consumption.terminal_count</td><td>0</td>" in frozen.decode()
    assert "暂不可用" in frozen.decode()
    assert ports.source_calls == 0 and ports.calls == []


@pytest.mark.parametrize(
    "headers", [{"Host": "evil"}, {"Origin": "http://evil"}, {"Sec-Fetch-Site": "cross-site"}]
)
def test_pages_and_assets_keep_host_origin_guards(headers):
    test, _, _ = mounted()
    for path in (UI, UI + "/login", UI + "/assets/local-validation.js"):
        assert test.get(path, headers=headers).status_code == 403


def test_queries_never_echo_bootstrap_or_allow_path_selection():
    test, ports, _ = mounted()
    for path in ("/login?bootstrap_code=SECRET", "/new?profile=SECRET", "/assets/unknown.css"):
        response = test.get(UI + path)
        assert response.status_code in (404, 422)
        assert "SECRET" not in response.text
    assert ports.calls == []


def test_only_owned_assets_and_existing_css_are_served():
    test, ports, _ = mounted(False)
    for asset in ("app.css", "local-validation.css", "local-validation.js"):
        response = test.get(UI + "/assets/" + asset)
        assert response.status_code == 200
        assert response.headers["x-content-type-options"] == "nosniff"
    assert test.get(UI + "/assets/app.js").status_code == 404
    assert ports.calls == []


def test_page_scope_denial_and_duplicate_cookie_do_not_render_job():
    from dataclasses import replace

    test, ports, _ = mounted()
    ports.plan = replace(ports.plan, actor_ref="different-actor")
    response = test.get(UI + "/jobs/job1")
    assert response.status_code == 403
    assert "SECRET-owner" not in response.text
    response = test.get(UI, headers={"Cookie": "cardbi_local_session=a; cardbi_local_session=b"})
    assert response.status_code == 403


def test_new_page_escapes_authorized_ids():
    """The real session authority accepts bounded string IDs; HTML must still escape."""
    from cardbi.local_validation.ports import LocalServices
    from cardbi.local_validation.security import LocalSessionAuthenticator
    from cardbi.local_validation.app import create_local_app
    from fastapi.testclient import TestClient
    from tests.contract.test_local_api import WRITE, _MemoryLoop
    from tests.unit.local_validation.test_console_service import service

    hostile = "0001<img/src=x/onerror=alert(1)>"
    sessions = LocalSessionAuthenticator(
        actor_ref="synthetic", institution_ids=(hostile,), allowed_institution_ids=(hostile,)
    )
    services = LocalServices(sessions, service()[0])
    app = create_local_app(services, settings())
    test = TestClient(
        app, base_url="http://127.0.0.1:8091", backend_options={"loop_factory": _MemoryLoop}
    )
    if test.get(UI + "/login").status_code == 404:
        app.include_router(
            import_module("cardbi.local_validation.pages").router(services, settings())
        )
    test.headers.update(WRITE)
    assert (
        test.post(
            BASE + "/auth/session", data={"bootstrap_code": sessions.take_bootstrap_for_terminal()}
        ).status_code
        == 200
    )
    response = test.get(UI + "/new")
    assert response.status_code == 200
    assert hostile not in response.text
    assert "&lt;img/src=x/onerror=alert(1)&gt;" in response.text


def test_parent_synthetic_browser_fixture_is_mounted_and_source_sql_poisoned(monkeypatch):
    import socket
    from fastapi.testclient import TestClient
    from sqlalchemy.engine import Engine
    from tests.contract.test_local_api import WRITE, _MemoryLoop, plan_body
    from tests.e2e.test_local_console import synthetic_app

    def forbidden(*args, **kwargs):
        raise AssertionError("No SQL or network allowed in Task9")

    monkeypatch.setattr(Engine, "connect", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    app, bootstrap, ports = synthetic_app()
    test = TestClient(
        app, base_url="http://127.0.0.1:8091", backend_options={"loop_factory": _MemoryLoop}
    )
    test.headers.update(WRITE)
    assert test.get(UI + "/login").status_code == 200
    login = test.post(BASE + "/auth/session", data={"bootstrap_code": bootstrap})
    test.headers["X-CSRF-Token"] = login.json()["csrf_token"]
    test.headers["Idempotency-Key"] = "browser-plan-1"
    reply = test.post(BASE + "/plans", json=plan_body())
    assert reply.status_code == 503
    request_id = reply.json()["detail"]["request_id"]
    for _ in range(4):
        control = test.get(BASE + "/control-requests/" + request_id).json()["control"]
        if control["state"] == "completed":
            break
    plan = test.post(BASE + "/plans", json=plan_body()).json()
    assert "source_unit_count" in plan, plan
    assert plan["source_unit_count"] == 0
    dimensions = test.get(BASE + "/dimensions?plan_id=" + plan["plan_id"]).json()
    assert dimensions["options"]["items"][0]["dimension"] == "payment_channel_id"
    assert len(dimensions["options"]["items"]) == 25
    assert dimensions["options"]["has_more"] is True
    later = test.get(BASE + "/dimensions?plan_id=" + plan["plan_id"] + "&limit=25&offset=25").json()
    assert any(
        option["dimension"] == "payment_channel_id" and option["value"] == "pc1"
        for option in later["options"]["items"]
    )
    body = {"plan_id": plan["plan_id"], "digest": plan["digest"], "confirmation": True}
    test.headers["Idempotency-Key"] = "browser-confirm-1"
    for _ in range(2):
        assert test.post(BASE + "/jobs", json=body).json()["job_id"] == "job1"
    assert ports.confirm_count == 1
    assert test.post(BASE + "/jobs/job1/cancel", json={}).json()["state"] == "cancelled"
    selected = {
        **plan_body(),
        "filters": {"payment_channel_ids": ["pc1"], "owning_channel_ids": ["oc1"]},
    }
    test.headers["Idempotency-Key"] = "browser-plan-2"
    plan = test.post(BASE + "/plans", json=selected).json()
    assert plan["source_unit_count"] == 0
    test.headers["Idempotency-Key"] = "browser-confirm-2"
    assert (
        test.post(
            BASE + "/jobs",
            json={"plan_id": plan["plan_id"], "digest": plan["digest"], "confirmation": True},
        ).status_code
        == 202
    )
    job = test.get(BASE + "/jobs/job2").json()
    assert job["state"] == "succeeded"
    from cardbi.local_validation import rendering

    monkeypatch.setattr(rendering, "render_local_html", forbidden)
    path = "/reports/" + job["snapshot_id"]
    assert test.get(UI + path).status_code == 200
    assert test.get(BASE + path + "/html").content == test.get(BASE + path + "/preview").content
    assert ports.source_calls == 0


def test_actual_javascript_controller_idempotency_pending_dimensions_states_and_polling():
    """Removing in-flight guards/stable keys or retrying unknown must break this test."""
    node = shutil.which("node")
    assert node, "Existing node is required for socket-free JS behavior checks"
    script = ROOT / "src/cardbi/web/static/local-validation.js"
    assert script.exists(), "Task9 browser controller is missing"
    harness = r"""
const assert = require('node:assert/strict');
const {createController, stateText, pollDelay, dimensionOption, workbenchState} = require(process.argv[2]);
(async () => {
 let calls=[], release, pending=true;
 const plan={plan_id:'plan1',digest:'d'.repeat(64),units:[],source_unit_count:0};
 const request=async (path, options={}) => {
   calls.push([path,options]);
   if(path==='/plans') return pending ? {detail:{code:'CONTROL_PENDING',request_id:'req1'}} : plan;
   if(path==='/control-requests/req1') return {control:{state:'completed',plan_id:'plan1'}};
   if(path==='/jobs') {await new Promise(r=>release=r); return {job_id:'job1'};}
   if(path.startsWith('/dimensions')) return {plan_id:'plan1',options:{items:[],has_more:false},complete:false};
   return {control:{state:'queued',request_id:'control1'}};
 };
 let n=0; const c=createController(request,()=>`key-${++n}`);
 await c.preview({window:{start:'2026-10-17',end:'2026-10-18'},institution_ids:['0001']});
 assert.equal(c.pendingId,'req1');
 await assert.rejects(()=>c.preview({different:true}),/CONTROL_PENDING/);
 pending=false; await c.resolvePending();
 assert.equal(c.plan.plan_id,'plan1');
 const previews=calls.filter(x=>x[0]==='/plans');
 assert.equal(previews.length,2); assert.equal(previews[0][1].key,previews[1][1].key);
 const a=c.confirm(), b=c.confirm();
 await Promise.resolve(); release(); await Promise.all([a,b]);
 assert.equal(calls.filter(x=>x[0]==='/jobs').length,1);
 assert.equal(calls.find(x=>x[0]==='/jobs')[1].body.confirmation,true);
 await c.confirm();
 assert.equal(calls.filter(x=>x[0]==='/jobs').length,1);
 await c.dimensions(0); await c.dimensions(25);
 const dims=calls.filter(x=>x[0].startsWith('/dimensions'));
 assert.equal(dims[0][1].key,dims[1][1].key);
 assert.match(dims[0][0],/plan_id=plan1/); assert.match(dims[1][0],/offset=25/);
 await assert.rejects(()=>c.retry({attempt_id:'unknown1',state:'unknown'},'OPERATOR_REVIEWED',true),/UNKNOWN/);
 assert.equal(calls.filter(x=>x[0].includes('retry-plans')).length,0);
 assert.notEqual(stateText('failed'),stateText('unknown'));
 assert.notEqual(stateText('timed_out'),stateText('failed'));
 assert.equal(pollDelay(false,'running'),3000); assert.equal(pollDelay(true,'running'),15000);
 for (const s of ['failed','unknown','succeeded','cancelled']) assert.equal(pollDelay(false,s),null);
 assert.deepEqual(dimensionOption({dimension:'payment_channel_id',value:'00001'}),{name:'payment_channel_ids',value:'00001',text:'00001'});
 assert.deepEqual(dimensionOption({dimension:'owning_channel_id',value:'00002'}),{name:'owning_channel_ids',value:'00002',text:'00002'});
 const merchant=dimensionOption({dimension:'merchant',value:'001',merchant_key:{institution_id:'0001',merchant_id:'001'}});
 assert.equal(merchant.name,'merchant_keys');
 assert.deepEqual(JSON.parse(merchant.value),{institution_id:'0001',merchant_id:'001'});
 assert.equal(dimensionOption({dimension:'payment_type_id',value:'001'}).name,'payment_type_ids');
 assert.equal(dimensionOption({dimension:'three_ds_tag',value:'non 3DS'}).name,'three_ds_tags');
 assert.equal(dimensionOption({dimension:'issuer',value:'unsupported'}),null);
 // Same request after expiry can yield a different frozen plan; never replay the old job.
 let planNumber=0, jobs=[];
 const changed=createController(async(path,opts)=> {
   if(path==='/plans') return {...plan,plan_id:'plan'+(++planNumber)};
   if(path==='/jobs') {jobs.push(opts); return {job_id:'job'+jobs.length};}
 },()=>`next-${++n}`);
 await changed.preview({scope:'same'}); await changed.confirm();
 await changed.preview({scope:'same'}); await changed.confirm();
 assert.equal(jobs.length,2); assert.equal(jobs[1].body.plan_id,'plan2');
 assert.notEqual(jobs[0].key,jobs[1].key);
 const previewKeys=[];
 const explicit=createController(async(path,opts)=>{previewKeys.push(opts.key);return plan;},()=>`explicit-${++n}`);
 await explicit.preview({scope:'same'}); await explicit.preview({scope:'same'});
 assert.notEqual(previewKeys[0],previewKeys[1]);
 assert.equal(pollDelay(false,workbenchState([{state:'running'},{state:'failed'}])),3000);
 assert.equal(pollDelay(true,workbenchState([{state:'queued'}])),15000);
 assert.equal(pollDelay(false,workbenchState([{state:'unknown'},{state:'succeeded'}])),null);
 assert.equal(pollDelay(false,workbenchState([])),null);
 let uncertainCalls=[], uncertainty=true;
 const uncertain=createController(async(path,opts)=>{
   if(path==='/plans') return plan;
   uncertainCalls.push(opts);
   if(uncertainty) {uncertainty=false;throw new Error('SOURCE_INCOMPLETE');}
   return {job_id:'durable-job'};
 },()=>`uncertain-${++n}`);
 await uncertain.preview({scope:'fixed'});
 await assert.rejects(()=>uncertain.confirm(),/SOURCE_INCOMPLETE/);
 await uncertain.confirm();
 assert.equal(uncertainCalls[0].key,uncertainCalls[1].key);
 let reconcileCalls=[];
 const recovery=createController(async(path,opts)=>{
   reconcileCalls.push([path,opts]);
   if(path.includes('reconcile-local')) return {control:{request_id:'proof1',state:'queued'}};
   if(path==='/control-requests/proof1') return {control:{state:'reconciled',completion_recorded:true}};
   if(path.includes('retry-plans')) return plan;
   return {control:{request_id:'resume1',state:'completed'}};
 },()=>`recovery-${++n}`);
 const unknown={attempt_id:'unknown1',state:'unknown'};
 assert.equal(recovery.canRetry(unknown),false);
 await recovery.control('/attempts/unknown1/reconcile-local','unknown1');
 assert.equal(recovery.canRetry(unknown),false);
 await recovery.resolvePending(); assert.equal(recovery.canRetry(unknown),true);
 await recovery.retry(unknown,'OPERATOR_REVIEWED',true);
 const retry=reconcileCalls.find(x=>x[0].includes('retry-plans'));
 assert.deepEqual(retry[1].body,{reason:'OPERATOR_REVIEWED',remote_risk_accepted:true,confirmation:true});
 await recovery.control('/jobs/job1/resume-offline');
 assert.deepEqual(reconcileCalls.at(-1)[1].body,{});
 const failedControl=createController(async()=>({control:{state:'failed',safe_error:null}}),()=>`failed-${++n}`);
 await assert.rejects(()=>failedControl.control('/jobs/job1/resume-offline'),/CONTROL_FAILED/);
 console.log('controller behaviors passed');
})().catch(e=>{console.error(e);process.exitCode=1});
"""
    result = subprocess.run(
        [node, "-", str(script)], input=harness, text=True, capture_output=True, timeout=10
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "controller behaviors passed" in result.stdout


def run_dom_js(harness):
    """Run actual production presentation functions with DOM-interface test doubles."""
    node = shutil.which("node")
    assert node
    result = subprocess.run(
        [node, "-", str(ROOT / "src/cardbi/web/static/local-validation.js")],
        input=harness,
        text=True,
        capture_output=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_dom_page_two_selection_remains_visible_and_serialized_after_repreviews():
    run_dom_js(r"""
const assert=require('node:assert/strict');
const {retainDimensionSelections,renderDimensionOptions,planFormBody}=require(process.argv[2]);
class Select {
 constructor(name){this.name=name;this.options=[];this.disabled=false;}
 get selectedOptions(){return this.options.filter(option=>option.selected);}
 replaceChildren(...nodes){this.options=nodes;}
 append(option){this.options.push(option);}
}
const makeOption=text=>({textContent:text,value:'',selected:false});
const names=['payment_channel_ids','owning_channel_ids','merchant_keys','currencies','card_types','payment_type_ids','three_ds_tags'];
const selects=names.map(name=>new Select(name));
const pc=selects[0], oc=selects[1];
const elements=Object.fromEntries(selects.map(select=>[select.name,select]));
elements.start={value:'2026-10-17'};elements.end={value:'2026-10-18'};
const form={elements,querySelectorAll:()=>[{value:'0001'}]};
const page1=Array.from({length:25},(_,i)=>({dimension:'payment_channel_id',value:`pc${String(i).padStart(2,'0')}`}));
const page2=[{dimension:'payment_channel_id',value:'pc25'},{dimension:'owning_channel_id',value:'oc1'}];
renderDimensionOptions(selects,page1,makeOption);
renderDimensionOptions(selects,page2,makeOption);
pc.options.find(option=>option.value==='pc25').selected=true;
assert.deepEqual(planFormBody(form,false).filters.payment_channel_ids,['pc25']);
// Actual refresh path retains selected DOM nodes, then loads only offset0 again.
retainDimensionSelections(selects);
renderDimensionOptions(selects,page1,makeOption);
assert.equal(pc.selectedOptions[0].textContent,'pc25');
assert.deepEqual(planFormBody(form,false).filters.payment_channel_ids,['pc25']);
renderDimensionOptions(selects,page2,makeOption);
assert.equal(pc.options.filter(option=>option.value==='pc25').length,1);
oc.options.find(option=>option.value==='oc1').selected=true;
retainDimensionSelections(selects);renderDimensionOptions(selects,page1,makeOption);
const subsequent=planFormBody(form,false);
assert.deepEqual(subsequent.filters.payment_channel_ids,['pc25']);
assert.deepEqual(subsequent.filters.owning_channel_ids,['oc1']);
assert.equal(oc.selectedOptions[0].textContent,'oc1');
// Same scope remains authoritative; changing scope clears selected nodes as in the UI.
for(const select of selects) select.replaceChildren();
assert.deepEqual(planFormBody(form,false).filters.payment_channel_ids,[]);
""")


@pytest.mark.parametrize(
    "surface,hidden", [("job", False), ("job", True), ("workbench", False), ("workbench", True)]
)
@pytest.mark.parametrize("failure", ["transport", "server", "json"])
def test_actual_read_poller_recovers_with_fake_fetch_timer_and_no_job_submit(
    surface, hidden, failure
):
    run_dom_js(
        r"""
const assert=require('node:assert/strict');
const {pollRead,pollDelay,workbenchState}=require(process.argv[2]);
(async()=>{
const surface=SURFACE,hidden=HIDDEN,failure=FAILURE;
let calls=[],timers=[],rendered=[],attempt=0,current=true,errors=[];
const path=surface==='job'?'/api/v1/local-validation/jobs/job-fixed':'/api/v1/local-validation/jobs?limit=25&offset=25';
const fetch=async(url,options)=>{
 calls.push([url,options.method]);attempt++;
 if(attempt===1){
  if(failure==='transport')throw new TypeError('synthetic transport failure');
  if(failure==='server')throw Object.assign(new Error('SOURCE_INCOMPLETE'),{status:503});
  return {json:async()=>{throw new SyntaxError('synthetic malformed JSON');}};
 }
 return {json:async()=>surface==='job'?{job_id:'job-fixed',state:attempt===2?'running':'succeeded'}:{items:[{state:attempt===2?'running':'succeeded'}]}};
};
let state='running';
const schedule=(action,s)=>{const delay=pollDelay(hidden,s);if(delay!==null)timers.push({action,delay});};
const tick=()=>pollRead({read:async()=> (await fetch(path,{method:'GET'})).json(),render:value=>{rendered.push(value);state=surface==='job'?value.state:workbenchState(value.items);},
 state:value=>surface==='job'?value.state:workbenchState(value.items),lastState:state,
 isCurrent:()=>current,onError:error=>errors.push(error),schedule,next:tick});
await tick(); assert.equal(timers.length,1,'failed GET must schedule recovery');
assert.equal(timers[0].delay,hidden?15000:3000);
await timers.shift().action();assert.equal(rendered.length,1);
assert.equal(timers[0].delay,hidden?15000:3000);
await timers.shift().action();assert.equal(rendered.length,2);assert.equal(timers.length,0,'terminal stops');
assert.equal(errors.length,1);assert.equal(calls.length,3);
assert(calls.every(([url,method])=>url===path&&method==='GET'));
assert.equal(calls.filter(([url,method])=>url.endsWith('/jobs')&&method==='POST').length,0);
// Late navigation must suppress rendering AND rescheduling.
let release;const pending=pollRead({read:()=>new Promise(resolve=>release=resolve),render:()=>assert.fail('stale render'),state:()=> 'running',lastState:'running',isCurrent:()=>current,onError:()=>assert.fail('stale error'),schedule:()=>assert.fail('stale timer'),next:tick});
current=false;release({state:'running'});await pending;
for(const error of [Object.assign(new Error('AUTHENTICATION_REQUIRED'),{status:401}),Object.assign(new Error('UNAUTHORIZED'),{status:403}),new Error('REQUEST_REJECTED'),Object.assign(new SyntaxError('invalid body'),{status:401}),Object.assign(new Error('INVALID_ID'),{status:404})]){
 await pollRead({read:async()=>{throw error;},render:()=>assert.fail(),state:()=> 'running',lastState:'running',isCurrent:()=>true,onError:()=>{},schedule:()=>assert.fail('auth must stop'),next:tick});
}
await pollRead({read:async()=>{throw new TypeError('late terminal read');},render:()=>assert.fail(),state:()=> 'running',lastState:'succeeded',isCurrent:()=>true,onError:()=>{},schedule:()=>assert.fail('known terminal must stop'),next:tick});
})().catch(error=>{console.error(error);process.exitCode=1;});
""".replace("SURFACE", repr(surface))
        .replace("HIDDEN", str(hidden).lower())
        .replace("FAILURE", repr(failure))
    )
