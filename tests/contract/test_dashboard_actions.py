"""Actual source-free actions JavaScript; injected HTTP/timers, no services."""

import json
from pathlib import Path
import shutil
import subprocess

import pytest
from tests.contract.test_dashboard_renderer import DOM, fixture as fixture
from tests.contract.test_dashboard_controller import payload as payload

STATIC = Path(__file__).resolve().parents[2] / "src/cardbi/web/static"


def test_actions_are_initially_collapsed_under_native_accessible_summary():
    from html.parser import HTMLParser
    from tests.contract.test_local_pages import mounted, UI

    class ActionsParser(HTMLParser):
        def __init__(self):
            super().__init__()
            self.inside = False
            self.summary = False
            self.summary_text = ""
            self.panel = None
            self.contained = set()

        def handle_starttag(self, tag, attrs):
            values = dict(attrs)
            if tag == "details" and values.get("id") == "dashboard-actions-panel":
                self.panel = values
                self.inside = True
            if self.inside:
                if values.get("id"):
                    self.contained.add(values["id"])
                if tag == "summary":
                    self.summary = True
                    assert values.get("tabindex", "0") != "-1"

        def handle_endtag(self, tag):
            if tag == "summary":
                self.summary = False
            if tag == "details":
                self.inside = False

        def handle_data(self, data):
            if self.summary:
                self.summary_text += data

    test, ports, _ = mounted()
    parsed = ActionsParser()
    parsed.feed(test.get(UI + "/dashboard").text)
    assert parsed.panel is not None and "open" not in parsed.panel
    assert parsed.summary_text.strip() == "使用已有数据构建 / 保存当前看板为HTML"
    assert {
        "dashboard-build-form",
        "dashboard-build-status",
        "dashboard-archive",
        "dashboard-archive-status",
        "dashboard-archive-download",
    } <= parsed.contained
    assert "dashboard-report" not in parsed.contained
    assert ports.calls == [] and ports.source_calls == 0


HARNESS = r"""
form.id='dashboard-build-form';form.replaceChildren();form.elements={};const fieldset=new Element('fieldset',doc);form.append(fieldset);
Element.prototype.addEventListener=function(n,fn){this.events??=new Map();if(!this.events.has(n))this.events.set(n,new Set());this.events.get(n).add(fn)};
Element.prototype.removeEventListener=function(n,fn){this.events?.get(n)?.delete(fn)};
Element.prototype.fire=async function(n){await Promise.all([...(this.events?.get(n)||[])].map(fn=>fn({preventDefault(){}})))};
for(const name of ['start','end','comparison_start','comparison_end','comparison_enabled','institution_ids']){
 const e=new Element(name==='institution_ids'?'select':'input',doc);e.value='';e.checked=false;form.elements[name]=e;form.append(e);
}
Object.defineProperty(Element.prototype,'selectedOptions',{get(){return this.children.filter(o=>o.selected)}});
const choose=(values)=>{form.elements.institution_ids.replaceChildren(...values.map(value=>{const o=new Element('option',doc);o.value=value;o.selected=true;return o}))};
form.elements.start.value='2026-10-01';form.elements.end.value='2026-10-31';choose(['100570000001','101590000109']);
for(const id of ['dashboard-build','dashboard-build-recover','dashboard-build-new','dashboard-build-accept','dashboard-archive','dashboard-archive-recover','dashboard-archive-new','dashboard-build-status','dashboard-archive-status','dashboard-archive-download']){const e=new Element(id.endsWith('download')?'a':'button',doc);e.id=id;root.append(e)}
doc.hidden=false;doc.events=new Map();doc.addEventListener=Element.prototype.addEventListener;doc.removeEventListener=Element.prototype.removeEventListener;doc.fire=Element.prototype.fire;
const controller=require(process.argv[2]);const api=require(process.argv[3]);let writable=true,keyId=0,handler=null,accepted=null,accepts=[];
const calls=[],timers=new Map(),memory={value:null};let timerId=0;
const q={snapshot_id:'a'.repeat(64),selection:{scope:{window:{start:'2026-10-17',end:'2026-10-18'},comparison_window:null,institution_ids:['100570000001','101590000109']},currencies:['PHP'],payment_channel_ids:['01'],owning_channel_ids:[],merchant_keys:[],card_types:[],payment_type_ids:[],three_ds_tags:[]}};
const scope=()=>({window:{start:form.elements.start.value,end:form.elements.end.value},comparison_window:form.elements.comparison_enabled.checked?{start:form.elements.comparison_start.value,end:form.elements.comparison_end.value}:null,institution_ids:form.elements.institution_ids.selectedOptions.map(x=>x.value),version:'cardbi.dashboard.v1'});
const build=(state='queued')=>({build:{build_id:'build-1',state,scope:scope(),expires_at_utc:'2026-10-28T00:00:00Z',snapshot_id:state==='succeeded'?'b'.repeat(64):null,version:'cardbi.dashboard-build-status.v1'},correlation_id:'synthetic'});
const archive=(state='queued')=>({archive:{archive_id:'c'.repeat(64),state,snapshot_id:'a'.repeat(64),query_sha256:accepted.query_sha256,dataset_sha256:'d'.repeat(64),submitted_at:'2026-10-27T00:00:00Z',expires_at:'2026-10-28T00:00:00Z',safe_error:null,version:'cardbi.dashboard-archive-status.v1'},correlation_id:'synthetic'});
async function request(path,options){calls.push({path,options});if(handler){const x=handler(path,options);if(x!==undefined)return await x}return path.includes('analysis-builds')?build():archive()}
const bridge={request,canWrite:()=>writable,controller,memory,capabilities:{analysis_build:true,archives:true},getAcceptedQuery:()=>accepted,acceptSnapshot:async(id,scope)=>{accepts.push({id,scope});return null},newKey:()=> 'key-'+(++keyId),setTimer:(fn,delay)=>{const id=++timerId;timers.set(id,{fn,delay});return id},clearTimer:id=>timers.delete(id)};
const deferred=()=>{let resolve;const promise=new Promise(r=>resolve=r);return{resolve,promise}};
const tick=async()=>{const t=[...timers.entries()][0];timers.delete(t[0]);return t[1].fn()};
"""


def run_js(body):
    script = STATIC / "dashboard-actions.js"
    assert script.exists(), "Task6d actions module missing"
    result = subprocess.run(
        [
            shutil.which("node"),
            "-",
            str(STATIC / "dashboard-controller.js"),
            str(script),
            "unused",
            "{}",
        ],
        input=DOM.split("const controller=require")[0]
        + HARNESS
        + "\n(async()=>{"
        + body
        + "})().then(()=>process.stdout.write('OK')).catch(e=>{console.error(e);process.exitCode=1})",
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == "OK"


def test_offline_no_dataset_explicit_31_day_build_doubleclick_and_no_auto_post():
    run_js(r"""
const actions=api.createDashboardActions(root,bridge);assert.equal(calls.length,0);assert.equal(root.querySelector('#dashboard-build').disabled,false);
await Promise.all([actions.submitBuild(),actions.submitBuild()]);assert.equal(calls.length,1);assert.deepEqual(Object.keys(calls[0].options.body),['scope']);assert.equal(calls[0].options.body.scope.window.end,'2026-10-31');
actions.refresh();assert.equal(calls.length,1);actions.dispose();assert.equal(timers.size,0);
""")


@pytest.mark.parametrize(
    "mode", ["32days", "overlap", "comparison_length", "institutions", "readonly", "capability"]
)
def test_build_limits_credentials_and_capabilities_fail_closed(mode):
    run_js(
        "const mode="
        + json.dumps(mode)
        + r""";
if(mode==='32days')form.elements.end.value='2026-11-01';if(mode==='overlap'||mode==='comparison_length'){form.elements.comparison_enabled.checked=true;form.elements.comparison_start.value=mode==='overlap'?'2026-10-01':'2026-09-01';form.elements.comparison_end.value='2026-09-02'}
if(mode==='institutions')choose([]);if(mode==='readonly')writable=false;if(mode==='capability')bridge.capabilities.analysis_build=false;
const actions=api.createDashboardActions(root,bridge);await actions.submitBuild();assert.equal(calls.length,0);actions.dispose();
"""
    )


def test_build_unknown_exact_key_recovery_and_navigation_memory():
    run_js(r"""
handler=()=>{throw Error('ambiguous')};let actions=api.createDashboardActions(root,bridge);await actions.submitBuild();const original=calls[0];assert.equal(actions.getState().build.state,'unknown');
actions.dispose();actions=api.createDashboardActions(root,bridge);assert.equal(calls.length,1);form.elements.end.value='2026-10-02';
handler=(path)=>{if(path.endsWith('analysis-builds'))return{...build(),build:{...build().build,scope:{...original.options.body.scope,version:'cardbi.dashboard.v1'}}}};
await actions.recoverBuild();assert.equal(calls.length,2);assert.equal(calls[1].options.key,original.options.key);assert.deepEqual(calls[1].options.body,original.options.body);assert.equal(keyId,1);actions.dispose();
""")


def test_build_polls_hidden_terminal_and_explicit_accept_scope_only():
    run_js(r"""
const actions=api.createDashboardActions(root,bridge);await actions.submitBuild();assert.equal([...timers.values()][0].delay,3000);doc.hidden=true;await doc.fire('visibilitychange');assert.equal([...timers.values()][0].delay,15000);
handler=()=>build('succeeded');await tick();assert.equal(timers.size,0);assert.equal(accepts.length,0);await actions.acceptBuild();assert.equal(accepts.length,1);assert.equal(accepts[0].scope.window.end,'2026-10-31');assert.equal(calls.filter(c=>c.options.method==='POST').length,1);actions.dispose();
""")


def test_archive_freezes_last_accepted_not_requested_form_and_safe_download():
    run_js(r"""
accepted={query:q,query_sha256:await controller.querySHA256(q),dataset_sha256:'d'.repeat(64)};
const actions=api.createDashboardActions(root,bridge);const old=structuredClone(accepted);await Promise.all([actions.submitArchive(),actions.submitArchive()]);assert.equal(calls.length,1);assert.deepEqual(calls[0].options.body,old.query);
accepted={...accepted,query:{...q,snapshot_id:'e'.repeat(64)}};handler=()=>({archive:{...archive('ready').archive,query_sha256:old.query_sha256},correlation_id:'synthetic'});await tick();
assert.equal(root.querySelector('#dashboard-archive-download').href,'/api/v1/local-validation/dashboard/archives/'+'c'.repeat(64)+'/download');assert.equal(calls.filter(c=>c.options.method==='POST').length,1);
actions.newArchive();assert.equal(calls.length,2);actions.dispose();
""")


@pytest.mark.parametrize(
    "field", ["path", "state", "query_sha256", "dataset_sha256", "snapshot_id", "time"]
)
def test_archive_response_binding_is_closed(field):
    run_js(
        "const field="
        + json.dumps(field)
        + r""";
accepted={query:q,query_sha256:await controller.querySHA256(q),dataset_sha256:'d'.repeat(64)};
handler=()=>{const v=archive('ready');if(field==='path')v.archive.download_url='https://hostile.invalid';else if(field==='state')v.archive.state='magic';else if(field==='time')v.archive.expires_at='2026-10-29';else v.archive[field]='e'.repeat(64);return v};
const actions=api.createDashboardActions(root,bridge);await actions.submitArchive();assert.equal(actions.getState().archive.state,'unknown');assert.equal(root.querySelector('#dashboard-archive-download').hidden,true);actions.newArchive();assert.equal(keyId,1);actions.dispose();
"""
    )


def test_poll_bounded_errors_disposal_and_no_autoresubmit():
    run_js(r"""
const actions=api.createDashboardActions(root,bridge);await actions.submitBuild();handler=()=>{throw Error('network')};await tick();await tick();await tick();assert.equal(actions.getState().build.state,'unknown');assert.equal(timers.size,0);assert.equal(calls.filter(c=>c.options.method==='POST').length,1);
await actions.recoverBuild();const pending=deferred();let signal;handler=(path,options)=>{signal=options.signal;return pending.promise};const running=tick();actions.dispose();assert.equal(signal.aborted,true);pending.resolve(build('succeeded'));await running;assert.equal(accepts.length,0);assert.equal(timers.size,0);
""")


def test_page_getter_tracks_only_successful_atomic_commit(fixture):
    from tests.contract.test_dashboard_javascript import run_js as page_js

    page_js(
        fixture,
        r"""
assert.equal(page.getAcceptedQuery(),null);await page.mount();const original=page.getAcceptedQuery();assert.ok(Object.isFrozen(original));
assert.equal(await controller.querySHA256(original.query),original.query_sha256);
failAt=created+2;choose(form.elements.payment_channel_ids,['02']);await page.query();assert.deepEqual(page.getAcceptedQuery(),original);failAt=0;
choose(form.elements.payment_channel_ids,['bad']);await page.query();assert.deepEqual(page.getAcceptedQuery(),original);
await page.reset();assert.deepEqual(page.getAcceptedQuery(),original);
choose(form.elements.payment_channel_ids,['01']);
handler=(path,req)=>{if(path==='/dashboard/query')return{view:f.view,correlation_id:'x'}};
await page.acceptBuiltSnapshot('b'.repeat(64),{...f.view.scope,window:{start:'2026-10-19',end:'2026-10-20'}});assert.deepEqual(page.getAcceptedQuery(),original);page.dispose();
const posted=calls.filter(x=>x.path==='/dashboard/query').at(-1).options.body;assert.deepEqual(posted.selection.payment_channel_ids,['01']);assert.equal(posted.selection.scope.window.start,'2026-10-19');
""",
    )


@pytest.mark.parametrize("field", ["id", "state", "scope", "time", "snapshot", "version"])
def test_build_response_closed_scope_and_state_binding(field):
    run_js(
        "const field="
        + json.dumps(field)
        + r""";
handler=()=>{const v=build();if(field==='id')v.build.build_id='../escape';if(field==='state')v.build.state='magic';if(field==='scope')v.build.scope.window.end='2026-10-30';if(field==='time')v.build.expires_at_utc='2026-02-31T00:00:00Z';if(field==='snapshot')v.build.snapshot_id='b'.repeat(64);if(field==='version')v.build.version='future';return v};const actions=api.createDashboardActions(root,bridge);await actions.submitBuild();assert.equal(actions.getState().build.state,'unknown');assert.equal(timers.size,0);actions.newBuild();assert.equal(keyId,1);actions.dispose();
"""
    )


def test_archive_unknown_exact_key_recovery_without_accepted_rebinding():
    run_js(r"""
accepted={query:q,query_sha256:await controller.querySHA256(q),dataset_sha256:'d'.repeat(64)};const old=structuredClone(accepted);handler=()=>{throw Error('ambiguous')};let actions=api.createDashboardActions(root,bridge);await actions.submitArchive();const original=calls[0];actions.dispose();actions=api.createDashboardActions(root,bridge);accepted=null;
handler=()=>({archive:{...archive('ready').archive,query_sha256:old.query_sha256},correlation_id:'x'});
// Keep synthetic status generation independent from the now-unavailable getter.
const ready={archive:{archive_id:'c'.repeat(64),state:'ready',snapshot_id:q.snapshot_id,query_sha256:old.query_sha256,dataset_sha256:old.dataset_sha256,submitted_at:'2026-10-27T00:00:00Z',expires_at:'2026-10-28T00:00:00Z',safe_error:null,version:'cardbi.dashboard-archive-status.v1'},correlation_id:'x'};handler=()=>ready;
await actions.recoverArchive();assert.equal(calls.length,2);assert.equal(calls[1].options.key,original.options.key);assert.deepEqual(calls[1].options.body,original.options.body);assert.equal(actions.getState().archive.state,'ready');actions.dispose();
""")


@pytest.mark.parametrize(
    "reads,builds,archives",
    [
        (False, True, True),
        (True, False, False),
        (True, True, False),
        (True, False, True),
        (True, True, True),
    ],
)
def test_factory_capabilities_follow_only_explicit_read_and_action_injection(
    reads, builds, archives
):
    import re
    from fastapi.testclient import TestClient
    from cardbi.local_validation.app import create_local_app
    from cardbi.local_validation.ports import LocalServices
    from tests.contract.test_local_api import client, settings, _MemoryLoop
    from tests.unit.local_validation.test_console_service import service

    original, ports, sessions = client()
    app = create_local_app(
        LocalServices(sessions, service(ports)[0]),
        settings(),
        dashboard_reads=object() if reads else None,
        dashboard_builds=object() if builds else None,
        dashboard_archives=object() if archives else None,
    )
    test = TestClient(
        app, base_url="http://127.0.0.1:8091", backend_options={"loop_factory": _MemoryLoop}
    )
    test.cookies.update(original.cookies)
    html = test.get("/local-validation/dashboard").text
    match = re.search(
        r'<script type="application/json" id="dashboard-actions-capabilities">(.*?)</script>',
        html,
        re.S,
    )
    assert match and json.loads(match[1]) == {
        "analysis_build": reads and builds,
        "archives": reads and archives,
    }
    assert test.get("/local-validation/assets/dashboard-actions.js").status_code == 200
    assert ports.calls == [] and ports.source_calls == 0
