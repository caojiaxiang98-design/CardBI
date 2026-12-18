"""Actual Node controller contracts; synthetic DTOs, no browser/server/source."""

from datetime import UTC, datetime
from pathlib import Path
import json
import shutil
import subprocess

import pytest

from cardbi.contracts.report_input import CapabilityState, DependencyVersion
from cardbi.contracts.report_metrics import MetricValue
from cardbi.contracts.report_models import (
    ChapterView,
    CoverageResult,
    CoverageCell,
    ModuleView,
    ModuleCapability,
    MetricReference,
    DimensionRow,
    Conclusion,
    ConclusionKind,
)
from cardbi.contracts.batch import BatchIdentity
from cardbi.local_validation.dashboard.contracts import (
    DashboardQuery,
    DashboardScope,
    DashboardSelection,
    DashboardView,
    ChartModel,
    ChartSeries,
    query_sha256,
)
from cardbi.local_validation.dashboard.serialization import to_json
from cardbi.local_validation.dashboard.request_models import decode_query
from cardbi.local_validation.dashboard.table_contracts import DashboardTable, DashboardTableRow
from cardbi.local_validation.contracts import LocalMerchantKey
from tests.helpers.local_validation import AUB, SWIFTPASS, WINDOW

SCRIPT = Path(__file__).resolve().parents[2] / "src/cardbi/web/static/dashboard-controller.js"
CHARTS = (
    "chartDay chartHistAmt chartHistRate chartGrpAmt chartGrpPie chartGrpRate chartMerch "
    "chartCountry chartIssuer chartIssuerAvg chartIssuerHour chartFailPie chartFailBar "
    "chartHour chartAmtBucket"
).split()


@pytest.fixture
def payload():
    selection = DashboardSelection(
        DashboardScope(WINDOW, None, (SWIFTPASS, AUB)),
        payment_channel_ids=("02", "01", "02"),
        merchant_keys=(
            LocalMerchantKey(AUB, "0003/分店"),
            LocalMerchantKey(SWIFTPASS, "0003/分店"),
        ),
        currencies=("PHP",),
    )
    query = DashboardQuery("a" * 64, selection)
    metric = MetricValue(
        "consumption.terminal_count", "v1", 2, None, 2, None, CapabilityState.AVAILABLE, ()
    )
    ref = MetricReference(metric.metric_id, metric.version)
    module = ModuleView(
        "summary",
        ModuleCapability("summary", CapabilityState.AVAILABLE, (), ()),
        (ref,),
        (DimensionRow(WINDOW, (), None, (metric,)),),
    )
    view = DashboardView(
        query.snapshot_id,
        "d" * 64,
        query_sha256(query),
        selection.scope,
        CoverageResult(
            tuple(
                CoverageCell(
                    BatchIdentity("card_order2.v1", institution, day),
                    "e" * 64,
                    CapabilityState.AVAILABLE,
                    (),
                )
                for institution in (AUB, SWIFTPASS)
                for day in (WINDOW.start, WINDOW.end)
            ),
            True,
            False,
            True,
            (),
        ),
        datetime(2026, 10, 27, tzinfo=UTC),
        (DependencyVersion("metric:" + metric.metric_id, "v1", "f" * 64),),
        (metric,),
        tuple(ChapterView(i, f"chapter {i}", (module,) if i == 1 else ()) for i in range(1, 9)),
        tuple(
            ChartModel(
                chart,
                "bar",
                CapabilityState.AVAILABLE,
                (),
                ("PHP",),
                (ChartSeries("count", "Count", metric.metric_id, "v1", None, ("2",)),),
            )
            for chart in CHARTS
        ),
        (Conclusion("observed", ConclusionKind.FACT, (ref,), WINDOW, ()),),
        (
            DashboardTable(
                "summary-table",
                "summary",
                ("currency",),
                (DashboardTableRow(WINDOW, ("PHP",), (metric,)),),
            ),
        ),
    )
    wire = json.loads(to_json(query))
    for value in (wire, wire["selection"], wire["selection"]["scope"]):
        value.pop("version")
    # Unicode astral vs BMP ordering differs between JS UTF-16 sort and Python.
    unicode_wire = json.loads(json.dumps(wire))
    unicode_wire["selection"]["payment_channel_ids"] = ["😀", "\ue000", "0001", "😀"]
    unicode_wire["selection"]["merchant_keys"] = [
        {"institution_id": AUB, "merchant_id": "0003/😀分店"},
        {"institution_id": SWIFTPASS, "merchant_id": "0003/😀分店"},
        {"institution_id": AUB, "merchant_id": "0003/\ue000"},
        {"institution_id": AUB, "merchant_id": " 0003/分店 "},
    ]
    minimal = {
        "snapshot_id": "a" * 64,
        "selection": {
            "scope": {
                "window": {"start": "2026-10-01", "end": "2026-10-31"},
                "institution_ids": [AUB],
            }
        },
    }
    return dict(
        query=wire,
        view=json.loads(to_json(view)),
        unicode_query=unicode_wire,
        unicode_sha=query_sha256(decode_query(json.dumps(unicode_wire).encode())),
        minimal=minimal,
        minimal_sha=query_sha256(decode_query(json.dumps(minimal).encode())),
    )


def run_js(payload, body):
    assert SCRIPT.is_file(), "Task6a controller missing"
    harness = (
        "const assert=require('node:assert/strict');\n"
        f"const f={json.dumps(payload, ensure_ascii=True)};\n"
        "const clone=x=>structuredClone(x);\n"
        "global.fetch=()=>{throw Error('unexpected HTTP')};\n"
        "for(const name of ['document','localStorage','sessionStorage','location'])"
        "Object.defineProperty(global,name,{get(){throw Error('unexpected browser access')}});\n"
        "const {createDashboardController,querySHA256}=require(process.argv[2]);\n"
        "const deferred=()=>{let resolve,reject;const promise=new Promise((a,b)=>{resolve=a;reject=b});"
        "return {resolve,reject,promise}};\n"
        "const tick=()=>new Promise(r=>setImmediate(r));\n"
        "const response=()=>({view:clone(f.view),correlation_id:'synthetic'});\n"
        "const page=(q=f.query)=>({page:{version:'cardbi.dashboard-options.v1',"
        "snapshot_id:q.snapshot_id,dataset_sha256:'d'.repeat(64),query_sha256:f.view.query_sha256,"
        "dimension:'payment_channel_id',options:[{value:'03',merchant_key:null,label:'Third'}],"
        "selected:[{value:'01',merchant_key:null,label:'First'},{value:'02',merchant_key:null,label:'Second'}],"
        "next_cursor:'opaque/cursor+=='},correlation_id:'synthetic'});\n"
        "(async()=>{\n" + body + "\n})().then(()=>process.stdout.write('CONTROLLER_CONTRACT_OK'))"
        ".catch(e=>{console.error(e);process.exitCode=1});"
    )
    result = subprocess.run(
        [shutil.which("node"), "-", str(SCRIPT)],
        input=harness,
        text=True,
        encoding="utf-8",
        capture_output=True,
        check=False,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == "CONTROLLER_CONTRACT_OK", "Node exited before async contract completed"


def test_python_canonical_sha_and_exact_wire(payload):
    run_js(
        payload,
        r"""
assert.equal(await querySHA256(f.unicode_query),f.unicode_sha);
assert.equal(await querySHA256(f.minimal),f.minimal_sha);
const calls=[], accepted=[];
const c=createDashboardController(async(path,request)=>{calls.push({path,...request});return response()},
 {onView:x=>accepted.push(x)});
await c.query(f.query);
assert.equal(calls[0].path,'/api/v1/local-validation/dashboard/query');
assert.equal(calls[0].method,'POST');
assert.deepEqual(calls[0].body,f.query);
assert.ok(calls[0].signal instanceof AbortSignal);
assert.equal(accepted.length,1);assert.deepEqual(accepted[0].view,f.view);
assert.deepEqual(accepted[0].selection,f.query.selection);
""",
    )


def test_slow_query_ignoring_abort_cannot_replace_newer_view(payload):
    run_js(
        payload,
        r"""
const calls=[], accepted=[],firstStarted=deferred(),secondStarted=deferred();
const c=createDashboardController((path,req)=>{const d=deferred();calls.push({req,...d});
 (calls.length===1?firstStarted:secondStarted).resolve();return d.promise},
 {onView:x=>accepted.push(x)});
const a=c.query(f.query);await firstStarted.promise;
const newer=clone(f.query);newer.selection.payment_channel_ids=['02'];
const b=c.query(newer);await secondStarted.promise;
assert.equal(calls[0].req.signal.aborted,true);
const v=response();v.view.query_sha256=await querySHA256(newer);
calls[1].resolve(v);await b;calls[0].resolve(response());await a;
assert.equal(accepted.length,1);assert.deepEqual(c.getState().acceptedSelection,newer.selection);
""",
    )


def test_error_retains_accepted_scope_and_safe_callbacks(payload):
    run_js(
        payload,
        r"""
const accepted=[],errors=[],pending=[];let fail=false;
const c=createDashboardController(async()=>{if(fail)throw {code:'UNKNOWN_DIMENSION',message:'<secret>'};return response()},
 {onView:x=>accepted.push(x),onError:x=>errors.push(x),onPending:x=>pending.push(x)});
await c.query(f.query);fail=true;
const q=clone(f.query);q.selection.payment_channel_ids=['unseen'];await c.query(q);
assert.equal(accepted.length,1);assert.deepEqual(c.getState().acceptedSelection,f.query.selection);
assert.deepEqual(c.getState().requestedSelection,q.selection);
assert.equal(errors[0].code,'UNKNOWN_DIMENSION');assert.ok(!JSON.stringify(errors).includes('secret'));
assert.equal(pending.at(-1).pending,false);
""",
    )


def test_options_cursor_selected_labels_and_stale_page(payload):
    run_js(
        payload,
        r"""
const pages=[],calls=[],optionsStarted=deferred();let hold=null;
const c=createDashboardController(async(path,req)=>{calls.push({path,req});
 if(path.endsWith('/query'))return response();if(hold){optionsStarted.resolve();return hold.promise}return page()},
 {onOptions:x=>pages.push(x)});
await c.query(f.query);await c.options('payment_channel_id');
assert.equal(pages[0].page.selected[0].label,'First');
await c.options('payment_channel_id','opaque/cursor+==');
assert.equal(calls.at(-1).req.body.after,'opaque/cursor+==');
assert.deepEqual(calls.at(-1).req.body.query,f.query);
hold=deferred();const old=c.options('payment_channel_id');await optionsStarted.promise;
const q=clone(f.query);q.selection.currencies=['USD'];const fresh=c.query(q);await fresh;
hold.resolve(page());await old;assert.equal(pages.length,2);
""",
    )


@pytest.mark.parametrize(
    "mutation",
    [
        "v.query_sha256='0'.repeat(64)",
        "v.snapshot_id='b'.repeat(64)",
        "v.dataset_sha256='bad'",
        "v.charts[0].state='zero'",
        "v.charts.pop()",
        "v.charts[1].chart_id=v.charts[0].chart_id",
        "v.charts[0].series[0].points=['NaN']",
        "v.kpis[0].value=NaN",
        "v.extra='forged'",
        "v.chapters.pop()",
        "v.tables[0].rows[0].extra='forged'",
        "v.chapters[0].modules[0].rows[0].dimensions={raw:'secret'}",
        "v.charts[0].series[0].points=['1', '2']",
        "delete v.conclusions",
        "v.kpis.push(clone(v.kpis[0]))",
        "v.metric_versions[0].version='v2'",
        "v.chapters[0].modules[0].capability.state='invented'",
        "v.tables[0].rows[0].metrics[0].value=3",
        "v.tables[0].label_fields=['raw_card']",
        "v.conclusions[0].kind='prediction'",
        "v.coverage.cells.push(clone(v.coverage.cells[0]))",
        "v.coverage.cells.pop()",
        "v.charts[0].state='degraded';v.charts[0].reasons=['FORGED_REASON']",
        "v.charts[0].series[0].series_id='<forged>'",
    ],
)
def test_partial_or_forged_view_never_reaches_atomic_callback(payload, mutation):
    run_js(
        payload,
        """
let accepted=0;const errors=[];
const c=createDashboardController(async()=>{const v=clone(f.view);MUTATION;return {view:v,correlation_id:'x'}},
 {onView:()=>accepted++,onError:x=>errors.push(x)});
await c.query(f.query);assert.equal(accepted,0);assert.equal(errors.length,1);
assert.equal(c.getState().acceptedView,null);
""".replace("MUTATION", mutation),
    )


def test_dataset_pin_and_published_snapshot_require_explicit_query(payload):
    run_js(
        payload,
        r"""
let calls=0,corrupt=false;const accepted=[],announced=[];
const c=createDashboardController(async(path,req)=>{calls++;const r=response();
 r.view.snapshot_id=req.body.snapshot_id;r.view.query_sha256=await querySHA256(req.body);
 if(corrupt)r.view.dataset_sha256='c'.repeat(64);return r},
 {onView:x=>accepted.push(x),onSnapshot:x=>announced.push(x)});
await c.query(f.query);corrupt=true;await c.query(f.query);assert.equal(accepted.length,1);
c.acceptPublished('b'.repeat(64));assert.equal(calls,2);assert.equal(announced.length,1);
assert.equal(c.getState().acceptedView.snapshot_id,'a'.repeat(64));
assert.deepEqual(c.getState().requestedSelection,f.query.selection);
await c.query(f.query.selection,'b'.repeat(64));assert.equal(accepted.length,2);
assert.equal(c.getState().pendingSnapshot,null);
""",
    )


def test_import_refresh_reset_never_dispatch_or_collect_and_inputs_bounded(payload):
    run_js(
        payload,
        r"""
global.fetch=()=>{throw Error('unexpected HTTP')};let calls=0;
const c=createDashboardController(async()=>{calls++;return response()},{initialQuery:f.query});
assert.equal(calls,0);assert.equal(c.collect,undefined);assert.equal(c.refresh,undefined);
c.reset();assert.equal(calls,0);assert.deepEqual(c.getState().requestedSelection.currencies,[]);
const q=clone(f.query);q.selection.card_types=Array(101).fill('x');await c.query(q);assert.equal(calls,0);
await c.options('raw_card');assert.equal(calls,0);
""",
    )


def test_options_same_dimension_race_and_invalid_bindings(payload):
    run_js(
        payload,
        r"""
const waiting=[],started=[deferred(),deferred()],pages=[],errors=[];
const c=createDashboardController((path,req)=>{
 if(path.endsWith('/query'))return Promise.resolve(response());
 const d=deferred();waiting.push({req,...d});started[waiting.length-1].resolve();return d.promise},
 {onOptions:x=>pages.push(x),onError:x=>errors.push(x)});
await c.query(f.query);
const a=c.options('payment_channel_id');await started[0].promise;
const b=c.options('payment_channel_id');await started[1].promise;
assert.equal(waiting[0].req.signal.aborted,true);
waiting[1].resolve(page());await b;waiting[0].reject(Error('<private>'));await a;
assert.equal(pages.length,1);assert.equal(errors.length,0);
""",
    )


@pytest.mark.parametrize(
    "mutation",
    [
        "p.query_sha256='0'.repeat(64)",
        "p.snapshot_id='b'.repeat(64)",
        "p.dataset_sha256='c'.repeat(64)",
        "p.dimension='card_type'",
        "p.selected=[]",
        "p.options[0].extra='forged'",
        "p.next_cursor=12",
    ],
)
def test_options_rejects_wrong_query_dataset_and_malformed_page(payload, mutation):
    run_js(
        payload,
        """
let pages=0;const errors=[];
const c=createDashboardController(async(path)=>{if(path.endsWith('/query'))return response();
 const r=page(),p=r.page;MUTATION;return r},
 {onOptions:()=>pages++,onError:x=>errors.push(x)});
await c.query(f.query);await c.options('payment_channel_id');
assert.equal(pages,0);assert.equal(errors.length,1);
assert.deepEqual(c.getState().acceptedView,f.view);
""".replace("MUTATION", mutation),
    )


def test_reset_and_new_snapshot_error_preserve_accepted_filters(payload):
    run_js(
        payload,
        r"""
let count=0,fail=false;const published=[],accepted=[];
const c=createDashboardController(async()=>{count++;if(fail)throw {code:'UNKNOWN_DIMENSION'};return response()},
 {onView:x=>accepted.push(x),onSnapshot:x=>published.push(x)});
await c.query(f.query);c.acceptPublished('b'.repeat(64));fail=true;
await c.query(f.query.selection,'b'.repeat(64));
assert.equal(c.getState().pendingSnapshot,'b'.repeat(64));
assert.deepEqual(c.getState().acceptedSelection,f.query.selection);
c.reset();assert.equal(count,2);assert.deepEqual(c.getState().acceptedView,f.view);
assert.deepEqual(c.getState().requestedSelection.payment_channel_ids,[]);
assert.equal(accepted.length,1);assert.equal(published.length,1);
""",
    )


def test_callbacks_cannot_mutate_accepted_backend_evidence(payload):
    run_js(
        payload,
        r"""
let transportResponse;
const c=createDashboardController(async()=>{transportResponse=response();return transportResponse},
 {onView:x=>{assert.ok(Object.isFrozen(x.view.tables[0].rows[0]));
 assert.throws(()=>Object.defineProperty(x.selection,'currencies',{value:['USD']}))}});
await c.query(f.query);transportResponse.view.kpis[0].value=999;
assert.equal(c.getState().acceptedView.kpis[0].value,2);
""",
    )


def test_reset_cancels_pending_indicators_and_drops_inflight_results(payload):
    run_js(
        payload,
        r"""
const started=deferred(),waiting=deferred(),pending=[];let accepted=0;
const c=createDashboardController(()=>{started.resolve();return waiting.promise},
 {onView:()=>accepted++,onPending:x=>pending.push(x)});
const request=c.query(f.query);await started.promise;c.reset();
assert.equal(pending.at(-1).pending,false);
waiting.resolve(response());await request;assert.equal(accepted,0);
""",
    )


def test_callback_failure_does_not_relabel_old_accepted_data(payload):
    run_js(
        payload,
        r"""
let fail=false;const errors=[];
const c=createDashboardController(async(path,req)=>{const r=response();
 r.view.query_sha256=await querySHA256(req.body);return r},
 {onView:()=>{if(fail)throw Error('<private render detail>')},onError:x=>errors.push(x)});
await c.query(f.query);fail=true;
const q=clone(f.query);q.selection.payment_channel_ids=['02'];await c.query(q);
assert.deepEqual(c.getState().acceptedSelection,f.query.selection);
assert.equal(errors[0].code,'REQUEST_FAILED');
""",
    )


def test_previously_pinned_dataset_is_not_forgotten_after_many_snapshots(payload):
    run_js(
        payload,
        r"""
let accepted=0,corrupt=false;
const c=createDashboardController(async(path,req)=>{const r=response();r.view.snapshot_id=req.body.snapshot_id;
 r.view.query_sha256=await querySHA256(req.body);if(corrupt)r.view.dataset_sha256='c'.repeat(64);return r},
 {onView:()=>accepted++});
await c.query(f.query);
for(let i=1;i<=33;i++)await c.query(f.query.selection,i.toString(16).padStart(64,'0'));
corrupt=true;await c.query(f.query);assert.equal(accepted,34);
""",
    )


def test_snapshot_pin_budget_fails_closed_without_erasing_prior_pins(payload):
    run_js(
        payload,
        r"""
let accepted=0;const errors=[];
const c=createDashboardController(async(path,req)=>{const r=response();r.view.snapshot_id=req.body.snapshot_id;
 r.view.query_sha256=await querySHA256(req.body);return r},
 {onView:()=>accepted++,onError:x=>errors.push(x)});
for(let i=0;i<129;i++)await c.query(f.query.selection,i.toString(16).padStart(64,'0'));
assert.equal(accepted,128);assert.equal(errors.at(-1).code,'LIMIT_EXCEEDED');
await c.query(f.query.selection,'0'.repeat(64));assert.equal(accepted,129);
""",
    )


def test_composite_merchant_options_and_opaque_labels_are_retained(payload):
    run_js(
        payload,
        r"""
const selected=f.query.selection.merchant_keys.map(key=>({value:null,merchant_key:key,label:'0003/分店'}));
const c=createDashboardController(async(path)=>{if(path.endsWith('/query'))return response();
 const r=page();Object.assign(r.page,{dimension:'merchant',selected,options:[],next_cursor:null});return r});
await c.query(f.query);const result=await c.options('merchant');
assert.deepEqual(result.page.selected,selected);
assert.notEqual(result.page.selected[0].merchant_key.institution_id,result.page.selected[1].merchant_key.institution_id);
""",
    )


def test_renderer_can_verify_only_exact_frozen_controller_payload(payload):
    run_js(
        payload,
        r"""
const {verifiedPayload}=require(process.argv[2]);let packet;
const c=createDashboardController(async()=>response(),{onView:x=>{packet=x;assert.equal(verifiedPayload(x),x)}});
await c.query(f.query);assert.ok(packet);
assert.throws(()=>verifiedPayload(clone(packet)),/INVALID_CONTRACT/);
assert.throws(()=>verifiedPayload({view:f.view}),/INVALID_CONTRACT/);
""",
    )
