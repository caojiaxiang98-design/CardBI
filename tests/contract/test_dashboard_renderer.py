"""Actual renderer/chart JS with injected DOM; native browser gate is separate."""

from decimal import Decimal
import json
from pathlib import Path
import shutil
import subprocess

import pytest

from cardbi.contracts.report_input import CapabilityState
from cardbi.contracts.report_metrics import MetricValue
from cardbi.local_validation.dashboard.labels import (
    CHART_LABELS,
    MODULE_LABELS,
    METRIC_LABELS,
    FIELD_LABELS,
)
from cardbi.local_validation.dashboard.serialization import to_json
from cardbi.metrics.definitions import METRIC_DEFINITIONS_V1
from cardbi.web.presentation import metric_text, reason_label
from cardbi.contracts.report_input import SafeCode
from tests.contract.test_dashboard_controller import payload as payload

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "src/cardbi/web/static"
SLOTS = [
    ["chartDay"],
    ["chartHistAmt", "chartHistRate"],
    ["chartGrpAmt", "chartGrpPie", "chartGrpRate"],
    ["chartMerch", "chartCountry"],
    ["chartIssuer", "chartIssuerAvg", "chartIssuerHour"],
    ["chartFailPie", "chartFailBar"],
    ["chartHour", "chartAmtBucket"],
    [],
]


@pytest.fixture
def fixture(payload):
    f = payload
    f["labels"] = dict(
        charts=CHART_LABELS,
        modules=MODULE_LABELS,
        metrics=METRIC_LABELS,
        fields=FIELD_LABELS,
        reasons={code.value: reason_label(code.value) for code in SafeCode},
        units={f"{m.metric_id}@{m.version}": m.unit for m in METRIC_DEFINITIONS_V1},
        chapters=[{"title": f"第{i + 1}章分析", "charts": slot} for i, slot in enumerate(SLOTS)],
        filters={
            "payment_channel_ids": "支付通道",
            "owning_channel_ids": "所属通道",
            "merchant_keys": "商户",
            "currencies": "币种",
            "card_types": "卡类型",
            "payment_type_ids": "支付类型",
            "three_ds_tags": "3DS 标签",
        },
    )
    f["formats"] = []
    for identity, value, currency, state in [
        ("dimension.share", "0.12505", None, CapabilityState.AVAILABLE),
        ("dimension.share", "0.12515", None, CapabilityState.AVAILABLE),
        ("consumption.terminal_success_rate", "0." + "3" * 80, None, CapabilityState.AVAILABLE),
        ("dimension.share", "0", None, CapabilityState.AVAILABLE),
        ("dimension.share", "-0.00001", None, CapabilityState.AVAILABLE),
        ("consumption.success_amount", "9" * 63 + ".99", "USD", CapabilityState.AVAILABLE),
        ("consumption.success_amount", "0.00", "PHP", CapabilityState.AVAILABLE),
        ("consumption.terminal_count", 1234567, None, CapabilityState.AVAILABLE),
        ("consumption.terminal_count", 0, None, CapabilityState.AVAILABLE),
        ("consumption.terminal_success_rate", None, None, CapabilityState.UNAVAILABLE),
        ("legacy.custom_rate", "0.12345", None, CapabilityState.AVAILABLE),
        ("legacy.value", "12.345", None, CapabilityState.AVAILABLE),
    ]:
        metric = MetricValue(
            identity,
            "v1",
            None,
            None,
            Decimal(value) if isinstance(value, str) else value,
            currency,
            state,
            ("MISSING_EVIDENCE",) if value is None else (),
        )
        f["formats"].append({"metric": json.loads(to_json(metric)), "text": metric_text(metric)})
    return f


DOM = r"""
const assert=require('node:assert/strict'),f=JSON.parse(process.argv[5]);
global.fetch=()=>{throw Error('NO_HTTP')};
const listeners=new Set(),motionListeners=new Set(),observers=new Set(),charts=new Set(),renderedOptions=[];
let failAt=0,created=0,disposeFailure=false,disposeCalls=0;
global.addEventListener=(name,fn)=>listeners.add(fn);
global.removeEventListener=(name,fn)=>listeners.delete(fn);
global.matchMedia=()=>({matches:true,addEventListener(name,fn){motionListeners.add(fn)},removeEventListener(name,fn){motionListeners.delete(fn)}});
global.ResizeObserver=class{constructor(){observers.add(this)}observe(){}disconnect(){observers.delete(this)}};
global.echarts={init(element,theme,opts){
 assert.equal(opts.renderer,'canvas');assert.ok(element.isConnected);
 const stage=element.closest('.dashboard-report-stage');assert.ok(stage,'canvas must prepare inside attached stage');
 assert.equal(stage.inert,true);assert.equal(stage.getAttribute('aria-hidden'),'true');assert.ok(element.clientWidth>0);
 const id=++created;
 const chart={setOption(option){assert.equal(option.tooltip.renderMode,'richText');renderedOptions.push({element,option});
  if(failAt===id)throw Error('synthetic canvas prepare failure')},resize(){},
  dispose(){disposeCalls++;charts.delete(chart);if(disposeFailure){disposeFailure=false;throw Error('synthetic cleanup')}}};
 charts.add(chart);return chart;
}};
class Element {
 constructor(tag,doc){this.tagName=tag.toUpperCase();this.ownerDocument=doc;this.children=[];this.parentNode=null;
  this.attributes={};this.className='';this._text='';this.inert=false;this.hidden=false;}
 get id(){return this.attributes.id||''}set id(x){this.attributes.id=x}
 set innerHTML(x){throw Error('INNER_HTML_FORBIDDEN')}
 set textContent(x){this.replaceChildren();this._text=String(x)}
 get textContent(){return this._text+this.children.map(c=>c.textContent).join('')}
 setAttribute(k,v){assert.notEqual(k,'style');assert.ok(!k.startsWith('on'));this.attributes[k]=String(v)}
 getAttribute(k){return this.attributes[k]??null}removeAttribute(k){delete this.attributes[k]}
 append(...nodes){for(const node of nodes){node.remove();node.parentNode=this;this.children.push(node)}}
 replaceChildren(...nodes){for(const c of this.children)c.parentNode=null;this.children=[];this._text='';this.append(...nodes)}
 remove(){if(this.parentNode){const p=this.parentNode;p.children.splice(p.children.indexOf(this),1);this.parentNode=null}}
 replaceWith(node){assert.ok(this.parentNode);const p=this.parentNode;node.remove();
  const i=p.children.indexOf(this);p.children[i]=node;node.parentNode=p;this.parentNode=null}
 contains(node){return node===this||this.children.some(c=>c.contains(node))}
 get isConnected(){return this===doc.body||!!this.parentNode?.isConnected}
 matches(s){if(s.startsWith('#'))return this.id===s.slice(1);if(s.startsWith('.'))return this.className.split(' ').includes(s.slice(1));
  if(s==='[data-chapter]')return Object.hasOwn(this.attributes,'data-chapter');return this.tagName===s.toUpperCase()}
 querySelectorAll(s){return this.children.flatMap(c=>[...(c.matches(s)?[c]:[]),...c.querySelectorAll(s)])}
 querySelector(s){return this.querySelectorAll(s)[0]||null}
 closest(s){return this.matches(s)?this:this.parentNode?.closest(s)||null}
 get clientWidth(){return 1200}get clientHeight(){return 380}
}
const doc={createElement(tag){assert.ok(!['script','svg','iframe','style','img'].includes(tag));return new Element(tag,doc)}};
doc.body=new Element('body',doc);global.document=doc;
const root=new Element('main',doc),old=new Element('div',doc);old.id='dashboard-report';old.textContent='OLD ACCEPTED SCOPE';
const form=new Element('form',doc);form.id='dashboard-analysis-form';form.disabled=true;
doc.body.append(root);root.append(form,old);
const controller=require(process.argv[2]);const chartAPI=require(process.argv[3]);
const api=require(process.argv[4]);
const accepted=async(q=f.query,v=f.view)=>{
 let payload;const c=controller.createDashboardController(async()=>({view:v,correlation_id:'synthetic'}),{onView:x=>payload=x});
 await c.query(q);assert.ok(payload,'synthetic DTO must pass approved controller validation');return payload;
};
"""


def run_js(f, body):
    script = STATIC / "dashboard-renderer.js"
    assert script.is_file(), "Task6b renderer missing"
    harness = (
        DOM + "\n(async()=>{\n" + body + "\n})().then(()=>process.stdout.write('OK'))"
        ".catch(e=>{console.error(e);process.exitCode=1});"
    )
    result = subprocess.run(
        [
            shutil.which("node"),
            "-",
            str(STATIC / "dashboard-controller.js"),
            str(STATIC / "dashboard-charts.js"),
            str(script),
            json.dumps(f, ensure_ascii=True),
        ],
        input=harness,
        text=True,
        encoding="utf-8",
        capture_output=True,
        check=False,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == "OK", "unfinished async renderer test"


def test_formatter_matches_actual_python_fixture_strings(fixture):
    run_js(
        fixture,
        r"""
for(const example of f.formats)assert.equal(api.formatMetric(example.metric,f.labels),example.text);
""",
    )


def test_complete_human_report_is_one_scoped_commit_without_http(fixture):
    run_js(
        fixture,
        r"""
const r=api.createDashboardRenderer(root,{labels:f.labels,charts:chartAPI});
assert.equal(root.querySelector('#dashboard-report'),old);assert.equal(created,0);
const p=await accepted();const next=r.render(p);
assert.notEqual(next,old);assert.equal(root.querySelector('#dashboard-report'),next);
assert.equal(next.querySelectorAll('[data-chapter]').length,8);
for(const id of Object.keys(f.labels.charts))assert.ok(next.querySelector('#'+id));
for(const heading of next.querySelectorAll('h3'))assert.ok(!/chartDay|summary-table|consumption\./.test(heading.textContent));
assert.equal(next.querySelectorAll('.kpi').length,4);assert.equal(charts.size,15);
assert.equal(root.querySelector('#dashboard-analysis-form'),form);assert.equal(form.disabled,true);
assert.equal(root.querySelector('.dashboard-report-stage'),null);
assert.ok(next.querySelector('#dashboard-accepted-selection').textContent.includes('0003/分店'));
assert.ok(next.querySelector('details').textContent.includes(f.view.dataset_sha256));
assert.ok(next.textContent.includes('Asia/Shanghai'));assert.ok(next.textContent.includes('BIN6'));
r.dispose();assert.equal(charts.size,0);assert.equal(listeners.size,0);assert.equal(observers.size,0);
""",
    )


def test_canvas_prepare_failure_keeps_previous_report_and_chart_instances(fixture):
    run_js(
        fixture,
        r"""
const r=api.createDashboardRenderer(root,{labels:f.labels,charts:chartAPI});
const p=await accepted();const first=r.render(p),previous=new Set(charts);failAt=created+3;
assert.throws(()=>r.render(p),/RENDER_PREPARE_FAILED/);
assert.equal(root.querySelector('#dashboard-report'),first);assert.deepEqual(charts,previous);
assert.equal(listeners.size,15);assert.equal(observers.size,15);
assert.equal(root.querySelector('.dashboard-report-stage'),null);
r.dispose();assert.equal(charts.size,0);assert.equal(listeners.size,0);
""",
    )


def test_swap_failure_rolls_back_and_cleanup_failure_cannot_uncommit(fixture):
    run_js(
        fixture,
        r"""
const errors=[],r=api.createDashboardRenderer(root,{labels:f.labels,charts:chartAPI,onCleanupError:x=>errors.push(x)});
const p=await accepted();const first=r.render(p),replace=first.replaceWith;
first.replaceWith=()=>{throw Error('synthetic DOM failure')};
assert.throws(()=>r.render(p),/RENDER_PREPARE_FAILED/);assert.equal(root.querySelector('#dashboard-report'),first);
assert.equal(charts.size,15);first.replaceWith=replace;disposeFailure=true;
const second=r.render(p);assert.equal(root.querySelector('#dashboard-report'),second);
assert.equal(charts.size,15);assert.equal(errors[0].code,'RENDER_CLEANUP_FAILED');
r.dispose();assert.equal(charts.size,0);assert.equal(observers.size,0);
""",
    )


def test_unverified_partial_payload_and_hostile_text_never_become_markup(fixture):
    run_js(
        fixture,
        r"""
const r=api.createDashboardRenderer(root,{labels:f.labels,charts:chartAPI});
assert.throws(()=>r.render({view:f.view,selection:f.query.selection,query_sha256:f.view.query_sha256}),/INVALID_CONTRACT/);
assert.equal(root.querySelector('#dashboard-report'),old);
const q=structuredClone(f.query),v=structuredClone(f.view),hostile='<img src=x onerror=alert(1)>';
q.selection.merchant_keys[0].merchant_id=hostile;v.query_sha256=await controller.querySHA256(q);
v.tables[0].rows[0].labels[0]=hostile;v.charts[0].categories[0]=hostile;
const next=r.render(await accepted(q,v));assert.ok(next.textContent.includes(hostile));
assert.equal(next.querySelector('img'),null);assert.equal(next.querySelector('script'),null);
api.disposeWithin(root);assert.equal(charts.size,0);assert.equal(listeners.size,0);
assert.throws(()=>r.render({}),/RENDERER_DISPOSED/);
""",
    )


def test_repeated_updates_and_empty_unavailable_chart_states_do_not_leak(fixture):
    run_js(
        fixture,
        r"""
const r=api.createDashboardRenderer(root,{labels:f.labels,charts:chartAPI}),p=await accepted();
for(let i=0;i<4;i++){r.render(p);assert.equal(charts.size,15);assert.equal(listeners.size,15)}
const v=structuredClone(f.view);v.charts=v.charts.map(c=>({...c,state:'unavailable',reasons:['MISSING_EVIDENCE'],categories:[],series:[]}));
const next=r.render(await accepted(f.query,v));assert.equal(charts.size,0);
assert.ok(next.textContent.includes('暂不可用'));assert.equal(listeners.size,0);
r.dispose();r.dispose();assert.equal(root.querySelector('.dashboard-report-stage'),null);
""",
    )


def test_primary_currency_card_does_not_sum_and_empty_table_invents_no_zero(fixture):
    run_js(
        fixture,
        r"""
const v=structuredClone(f.view),usd=f.formats.find(x=>x.metric.currency==='USD'),php=f.formats.find(x=>x.metric.currency==='PHP');
v.kpis.push(usd.metric,php.metric);v.metric_versions.push({kind:'metric:consumption.success_amount',version:'v1',sha256:'a'.repeat(64)});
v.tables[0].rows=[];
const r=api.createDashboardRenderer(root,{labels:f.labels,charts:chartAPI});const next=r.render(await accepted(f.query,v));
const cards=next.querySelectorAll('.kpi');assert.equal(cards.length,4);
assert.ok(cards[3].textContent.includes(usd.text));assert.ok(cards[3].textContent.includes(php.text));
assert.ok(next.querySelector('tbody').textContent.includes('未生成虚构分组'));
assert.equal(next.querySelector('tbody').textContent.includes('0.00'),false);
r.dispose();
""",
    )


def test_invalid_slot_labels_cannot_silently_drop_a_verified_chart(fixture):
    run_js(
        fixture,
        r"""
const labels=structuredClone(f.labels);labels.chapters[0].charts=[];
assert.throws(()=>api.createDashboardRenderer(root,{labels,charts:chartAPI}),/INVALID_RENDERER/);
assert.equal(root.querySelector('#dashboard-report'),old);assert.equal(created,0);
""",
    )


def test_dispose_throw_does_not_retain_detached_report_in_real_adapter(fixture):
    run_js(
        fixture,
        r"""
const errors=[],r=api.createDashboardRenderer(root,{labels:f.labels,charts:chartAPI,onCleanupError:x=>{errors.push(x);throw Error('synthetic cleanup reporter failure')}});
const p=await accepted(),first=r.render(p);disposeFailure=true;
const second=r.render(p);assert.equal(root.querySelector('#dashboard-report'),second);
assert.equal(errors.length,1);assert.equal(errors[0].code,'RENDER_CLEANUP_FAILED');
const afterCommit=disposeCalls;chartAPI.disposeCharts(first);
assert.equal(disposeCalls,afterCommit,'detached charts must no longer be registered');
api.disposeWithin(root);const afterNavigation=disposeCalls;
chartAPI.disposeCharts(first);chartAPI.disposeCharts(second);r.dispose();
assert.equal(disposeCalls,afterNavigation);assert.equal(charts.size,0);
assert.equal(listeners.size,0);assert.equal(motionListeners.size,0);assert.equal(observers.size,0);
""",
    )


def test_stage_dispose_throw_does_not_retain_failed_preparation_registry(fixture):
    run_js(
        fixture,
        r"""
let prepared;const errors=[],adapter={renderCharts(scope,models){prepared=scope;chartAPI.renderCharts(scope,models)},disposeCharts:chartAPI.disposeCharts};
const r=api.createDashboardRenderer(root,{labels:f.labels,charts:adapter,onCleanupError:x=>errors.push(x)});
const p=await accepted(),first=r.render(p);failAt=created+3;disposeFailure=true;
assert.throws(()=>r.render(p),/RENDER_PREPARE_FAILED/);
assert.equal(root.querySelector('#dashboard-report'),first);assert.equal(charts.size,15);
assert.equal(errors.length,1);const afterRollback=disposeCalls;
chartAPI.disposeCharts(prepared);assert.equal(disposeCalls,afterRollback,'failed stage registration must be gone');
assert.equal(root.querySelector('.dashboard-report-stage'),null);
r.dispose();assert.equal(charts.size,0);assert.equal(listeners.size,0);assert.equal(motionListeners.size,0);assert.equal(observers.size,0);
""",
    )


def test_adapter_cleanup_attempts_all_resources_and_deletes_registry_on_error(fixture):
    run_js(
        fixture,
        r"""
const r=api.createDashboardRenderer(root,{labels:f.labels,charts:chartAPI}),first=r.render(await accepted());
const observer=observers.values().next().value,disconnect=observer.disconnect.bind(observer);
observer.disconnect=()=>{disconnect();throw Error('synthetic observer cleanup')};
assert.throws(()=>chartAPI.disposeCharts(first),/synthetic observer cleanup/);
assert.equal(charts.size,0);assert.equal(listeners.size,0);assert.equal(motionListeners.size,0);assert.equal(observers.size,0);
const before=disposeCalls;chartAPI.disposeCharts(first);r.dispose();assert.equal(disposeCalls,before);
""",
    )


@pytest.mark.parametrize("label_assertion", ["technical", "currency"])
def test_series_display_copies_use_human_names_without_rewriting_source_labels(
    fixture, label_assertion
):
    fixture["label_assertion"] = label_assertion
    run_js(
        fixture,
        r"""
const v=structuredClone(f.view),human=f.labels.metrics['consumption.success_amount'];
v.metric_versions.push({kind:'metric:consumption.success_amount',version:'v1',sha256:'b'.repeat(64)});
v.charts[0].series[0].label=v.charts[0].series[0].metric_id;
v.charts[7].series[0].label=v.charts[7].series[0].metric_id;
Object.assign(v.charts[1].series[0],{metric_id:'consumption.success_amount',label:human+' PHP',currency:'PHP'});
const custom='<img src=x onerror=alert(1)> custom consumption.terminal_count';
Object.assign(v.charts[2].series[0],{label:custom,currency:'USD'});
Object.assign(v.charts[3].series[0],{metric_id:'consumption.success_amount',label:human+'  PHP',currency:'PHP'});
Object.assign(v.charts[4].series[0],{metric_id:'consumption.success_amount',label:human+' PHP',currency:'EUR'});
const p=await accepted(f.query,v),original=JSON.stringify(p),models=[];
const adapter={renderCharts(scope,items){models.push(...items);chartAPI.renderCharts(scope,items)},disposeCharts:chartAPI.disposeCharts};
const r=api.createDashboardRenderer(root,{labels:f.labels,charts:adapter});r.render(p);
const name=id=>renderedOptions.find(x=>x.element.id===id).option.series[0].name;
if(f.label_assertion==='technical'){
 assert.equal(name('chartDay'),f.labels.metrics['consumption.terminal_count']);
 assert.equal(name('chartCountry'),f.labels.metrics['consumption.terminal_count']);
}
else assert.equal(name('chartHistAmt'),human+' · PHP');
assert.equal(name('chartHistRate'),custom+' · USD');
assert.equal(name('chartGrpAmt'),human+'  PHP · PHP');
assert.equal(name('chartGrpPie'),human+' PHP · EUR');
assert.equal(JSON.stringify(p),original);assert.ok(Object.isFrozen(p.view.charts[0].series[0]));
for(let i=0;i<models.length;i++)for(let j=0;j<models[i].series.length;j++){
 const source=p.view.charts[i].series[j],display=models[i].series[j];
 assert.notEqual(display,source);assert.equal(display.points,source.points);
 for(const field of ['series_id','metric_id','metric_version','currency','version'])assert.equal(display[field],source[field]);
}
r.dispose();
""",
    )
