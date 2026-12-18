"""Source-free contracts for the sample dashboard presentation."""

import re
import json
import hashlib
from pathlib import Path
import shutil
import subprocess
import pytest
from tests.contract.test_local_pages import mounted, UI


def test_login_lands_dashboard():
    test, ports, _ = mounted()
    response = test.get("/", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == UI + "/dashboard"
    assert test.get(UI + "/dashboard").status_code == 200
    assert ports.source_calls == 0


def test_eight_chapters_fifteen_slots():
    response = mounted()[0].get(UI + "/dashboard")
    assert re.findall(r'data-chapter="(\d)"', response.text) == list("12345678")
    assert set(re.findall(r'id="(chart\w+)"', response.text)) == {
        "chartDay",
        "chartHistAmt",
        "chartHistRate",
        "chartGrpAmt",
        "chartGrpPie",
        "chartGrpRate",
        "chartMerch",
        "chartCountry",
        "chartIssuer",
        "chartIssuerAvg",
        "chartIssuerHour",
        "chartFailPie",
        "chartFailBar",
        "chartHour",
        "chartAmtBucket",
    }
    assert 'class="sidebar"' not in response.text


def test_vendor_is_local():
    test = mounted()[0]
    response = test.get(UI + "/dashboard")
    assert "/assets/vendor/echarts.min.js" in response.text
    assert "https://" not in response.text
    assert test.get(UI + "/assets/vendor/echarts.min.js").status_code == 200
    assert test.get(UI + "/assets/vendor/unknown.js").status_code == 404


def test_empty_page_has_no_fake_values():
    test, ports, _ = mounted()
    response = test.get(UI + "/dashboard")
    assert "分析数据集尚未接入" in response.text
    assert 'id="collect-dashboard" disabled' in response.text
    assert 'id="formal-collection" disabled' in response.text
    assert "0.00" not in response.text
    assert "BIN6" in response.text
    assert ports.calls == [] and ports.source_calls == 0


def test_dashboard_auth_and_guards():
    test = mounted(False)[0]
    response = test.get(UI + "/dashboard", follow_redirects=False)
    assert response.headers["location"] == UI + "/login"
    assert test.get(UI + "/dashboard", headers={"Host": "evil"}).status_code == 403
    assert test.get(UI + "/dashboard?token=SECRET").status_code == 422
    legacy = mounted()[0].get(UI)
    assert "unsafe-inline" not in legacy.headers["content-security-policy"]


def test_vendor_manifest_matches_downloaded_distribution():
    vendor = Path(__file__).resolve().parents[2] / "src/cardbi/web/static/vendor"
    manifest = json.loads((vendor / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["version"] == "5.6.0"
    for item in manifest["files"]:
        assert item["source_url"].startswith(
            "https://raw.githubusercontent.com/apache/echarts/5.6.0/"
        )
        assert hashlib.sha256((vendor / item["file"]).read_bytes()).hexdigest() == item["sha256"]


def test_chart_models_render_safely_and_dispose_without_metric_arithmetic():
    """A malformed later model must not partially overwrite existing charts."""
    script = Path(__file__).resolve().parents[2] / "src/cardbi/web/static/dashboard-charts.js"
    harness = r"""
const assert = require('node:assert/strict');
const renders=[], events=new Map(); let disposed=0, disconnected=0;
global.addEventListener=(name, fn)=>events.set(name,fn);
global.removeEventListener=(name,fn)=>{if(events.get(name)===fn)events.delete(name)};
let motionChange; const motion={matches:true,addEventListener:(n,f)=>motionChange=f,removeEventListener:()=>motionChange=null};
global.matchMedia=()=>motion;
global.ResizeObserver=class {observe(){} disconnect(){disconnected++}};
global.echarts={init:(element, theme, opts)=>{
 assert.equal(opts.renderer,'canvas');
 return {setOption:option=>renders.push(option),resize:()=>{},dispose:()=>disposed++};
}};
const api=require(process.argv[2]);
const element={replaceChildren(){this.textContent=''},setAttribute(name,value){this[name]=value}};
const scope={querySelector:()=>element,contains:e=>e===element};
const series={version:'cardbi.dashboard.v1',series_id:'count',label:'<img src=x onerror=alert(1)>',metric_id:'count',metric_version:'v1',currency:null,points:['0','12.25']};
const chart={version:'cardbi.dashboard.v1',chart_id:'chartDay',kind:'bar',state:'available',reasons:[],categories:['<script>','{evil|label}'],series:[series]};
api.renderCharts(scope,[chart]);
assert.deepEqual(renders[0].series[0].data,['0','12.25']);
assert.equal(renders[0].series[0].name,series.label);
assert.equal(renders[0].tooltip.renderMode,'richText');
assert.equal(renders[0].animation,false);
assert.equal(renders[0].tooltip.formatter,undefined);
assert.equal(renders[0].toolbox,undefined);
motion.matches=false; motionChange(); assert.equal(renders.at(-1).animation,true);
for(const bad of [
 {...chart,kind:'custom'}, {...chart,chart_id:'x" onclick="bad'},
 {...chart,series:[{...series,points:['1']}]},
 {...chart,series:[{...series,points:['Infinity','2']}]},
 {...chart,state:'unavailable'}, {...chart,version:'unknown'}
]) assert.throws(()=>api.renderCharts(scope,[chart,bad]),/INVALID_CHART_MODEL/);
assert.equal(disposed,0);
api.renderCharts(scope,[{...chart,state:'unavailable',reasons:['MISSING_EVIDENCE'],categories:[],series:[]}]);
assert.equal(disposed,1); assert.equal(disconnected,1); assert.equal(events.size,0);
assert.match(element.textContent,/MISSING_EVIDENCE/);
assert.equal(motionChange,null);
api.renderCharts(scope,[{...chart,kind:'pie'}]);
assert.deepEqual(renders.at(-1).series[0].data,[{name:'<script>',value:'0'},{name:'{evil|label}',value:'12.25'}]);
api.disposeCharts(scope); assert.equal(disposed,2);
"""
    result = subprocess.run(
        [shutil.which("node"), "-", str(script)],
        input=harness,
        text=True,
        encoding="utf-8",
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_dashboard_has_local_assets_under_same_strict_document_policy():
    test = mounted()[0]
    login = test.get(UI + "/login")
    dashboard = test.get(UI + "/dashboard")
    assert dashboard.headers["content-security-policy"] == login.headers["content-security-policy"]
    for name in (
        "dashboard.css",
        "dashboard-charts.js",
        "dashboard-controller.js",
        "dashboard-renderer.js",
        "vendor/echarts.min.js",
    ):
        assert f"/local-validation/assets/{name}" in dashboard.text
        assert test.get(UI + "/assets/" + name).status_code == 200
    assert 'id="dashboard-chart-models"' in dashboard.text
    for hostile in ({"Origin": "http://evil"}, {"Sec-Fetch-Site": "cross-site"}):
        assert test.get(UI + "/dashboard", headers=hostile).status_code == 403
        assert test.get(UI + "/assets/vendor/echarts.min.js", headers=hostile).status_code == 403


def test_atomic_report_wrapper_and_safe_human_label_context():
    from html.parser import HTMLParser
    from cardbi.local_validation.dashboard.labels import CHART_LABELS, METRIC_LABELS

    class ScopeParser(HTMLParser):
        def __init__(self):
            super().__init__()
            self.stack = []
            self.chapters = 0

        def handle_starttag(self, tag, attrs):
            attrs = dict(attrs)
            inside = any(identity == "dashboard-report" for _, identity in self.stack)
            if tag == "form":
                assert not inside, "forms must survive report replacement"
            if "data-chapter" in attrs:
                assert inside
                self.chapters += 1
            if tag not in {"input", "meta", "link", "br", "hr", "img"}:
                self.stack.append((tag, attrs.get("id")))

        def handle_endtag(self, tag):
            for i in range(len(self.stack) - 1, -1, -1):
                if self.stack[i][0] == tag:
                    del self.stack[i:]
                    break

    test, ports, _ = mounted()
    response = test.get(UI + "/dashboard")
    assert 'id="dashboard-report"' in response.text
    assert 'id="dashboard-accepted-selection"' in response.text
    parsed = ScopeParser()
    parsed.feed(response.text)
    assert parsed.chapters == 8
    match = re.search(
        r'<script type="application/json" id="dashboard-labels">(.*?)</script>', response.text, re.S
    )
    assert match is not None
    labels = json.loads(match[1])
    assert labels["charts"] == CHART_LABELS and labels["metrics"] == METRIC_LABELS
    assert labels["units"]["dimension.share@v1"] == "ratio"
    assert len(labels["chapters"]) == 8
    assert 'id="collect-dashboard" disabled' in response.text
    assert ports.source_calls == 0 and ports.calls == []
    css = test.get(UI + "/assets/dashboard.css").text
    stage = re.search(r"\.dashboard-report-stage\s*\{([^}]+)\}", css)
    assert stage and "visibility:hidden" in stage[1] and "width:100%" in stage[1]
    assert "display:none" not in stage[1]


def test_label_json_escapes_script_delimiters_without_changing_text(monkeypatch):
    from cardbi.local_validation.dashboard.labels import CHART_LABELS

    hostile = "</script><script>alert(1)</script>"
    monkeypatch.setitem(CHART_LABELS, "chartDay", hostile)
    response = mounted()[0].get(UI + "/dashboard")
    match = re.search(
        r'<script type="application/json" id="dashboard-labels">(.*?)</script>', response.text, re.S
    )
    assert match and hostile not in match[1]
    assert json.loads(match[1])["charts"]["chartDay"] == hostile


def test_authenticated_management_return_link_is_inside_swapped_main_only():
    test, ports, _ = mounted()
    for route in ("", "/new"):
        html = test.get(UI + route).text
        main = re.search(r'<main\b[^>]*id="local-main"[^>]*>(.*?)</main>', html, re.S)
        assert main and re.search(
            r'<a\b[^>]*href="/local-validation/dashboard"[^>]*>返回交易分析看板</a>', main[1]
        )
    from tests.contract.test_local_api import client

    anonymous = client(False)[0]
    assert "返回交易分析看板" not in anonymous.get(UI + "/login").text
    assert ports.source_calls == 0 and ports.calls == []


@pytest.mark.parametrize("failed_style", [False, True])
def test_soft_navigation_replaces_shell_assets_and_keeps_memory_session(failed_style):
    """Execute the existing controller; DOM double only supplies browser boundaries.

    Browser CSP/layout validation remains a separate parent-run gate.
    """
    script = Path(__file__).resolve().parents[2] / "src/cardbi/web/static/local-validation.js"
    harness = r"""
const assert=require('node:assert/strict');
const events={}, requests=[], styles=[], loads=[]; let current='login', main, reloads=0;
const origin='http://127.0.0.1:8091';
let failStyle=false;
const managementHTML=JSON.parse(process.argv[3]);
function element(tag='DIV') {
 const listeners={};
 return {tagName:tag,dataset:{},className:'',listeners,disabled:true,
  addEventListener:(n,f)=>listeners[n]=f,remove(){const i=styles.indexOf(this);if(i>=0)styles.splice(i,1)},
  setAttribute(){},replaceChildren(){},querySelector:()=>null};
}
const login=element('FORM'), input={value:'synthetic-bootstrap'}, button=element('BUTTON');
login.querySelector=()=>button;
const logout=element('BUTTON'), note=element(), status=element();
const models={textContent:'[]'};
const navigation={children:[],append(child){this.children.push(child)}};
const document={
 title:'Login',hidden:false,
 querySelector(selector) {
  if(selector==='#local-main')return main;
  if(selector==='#login-form')return current==='login'?login:null;
  if(selector==='#bootstrap-code')return input;
  if(selector==='#logout')return current==='login'?null:logout;
  if(selector==='#session-note')return note;
  if(selector==='#local-status')return status;
  if(selector==='#dashboard-chart-models')return current==='dashboard'?models:null;
  if(selector==='.sidebar nav')return null; // dashboard entry has no legacy sidebar
  return null;
 },
 querySelectorAll:()=>[],createElement:tag=>element(tag.toUpperCase()),
 importNode:node=>node,addEventListener:(n,f)=>events[n]=f,
 head:{append(node){
  if(node.tagName==='SCRIPT') {
   loads.push(node.src);
   if(node.src.endsWith('echarts.min.js'))global.echarts={};
   if(node.src.endsWith('dashboard-charts.js'))global.CardBIDashboard={renderCharts(){},disposeCharts(){}};
   if(node.src.endsWith('dashboard-controller.js'))global.CardBIDashboardController={};
   if(node.src.endsWith('dashboard-renderer.js'))global.CardBIDashboardRenderer={disposeWithin(){}};
   if(node.src.endsWith('dashboard.js'))global.CardBIDashboardPage={};
   if(node.src.endsWith('dashboard-actions.js'))global.CardBIDashboardActions={};
   if(node.src.endsWith('dashboard-local-runs.js'))global.CardBIDashboardLocalRuns={};
   if(node.src.endsWith('tom-select.min.js'))global.TomSelect=function(){};
   if(node.src.endsWith('dashboard-shell.js'))global.CardBIDashboardShell={createDashboardShell(){return{dispose(){}}}};
  } else {node.href=new URL(node.href,origin).href;styles.push(node)}
  queueMicrotask(()=>failStyle && node.href?.endsWith('tom-select.min.css') ? node.onerror() : node.onload());
 },querySelectorAll:()=>[...styles]},
 body:{className:'',contains:()=>true,replaceChildren(...children){main=children[0];current=main.dataset.view;}}
};
main=element(); main.dataset.view='login';
global.document=document; global.location={origin,pathname:'/local-validation/login',search:'',hash:'',reload(){reloads++}};
global.history={pushState(state,title,url){
 const target=new URL(url);Object.assign(global.location,{pathname:target.pathname,search:target.search,hash:target.hash});
}};
global.addEventListener=(name,handler)=>events[name]=handler;
global.DOMParser=class {parseFromString(view){
 const next=element();next.dataset.view=view;
 return {title:view,querySelector:()=>next,body:{className:view==='dashboard'?'':'legacy',children:[next]}};
}};
global.fetch=async(path,options)=>{
 requests.push([path,options]);
 if(path.endsWith('/auth/session'))return {ok:true,json:async()=>({csrf_token:'memory-only-token'})};
 if(path.endsWith('/auth/logout'))return {ok:true,json:async()=>({})};
 return {ok:true,url:path,text:async()=>path.endsWith('/dashboard')?'dashboard':path.endsWith('/login')?'login':'index'};
};
global.window=global;
require(process.argv[2]);
const settle=async()=>{for(let i=0;i<30;i++)await new Promise(resolve=>setImmediate(resolve))};
const click=async path=>{
 const anchor={href:origin+path,hasAttribute:()=>false};
 events.click({target:{closest:()=>anchor},button:0,preventDefault(){}});await settle();
};
(async()=>{
 login.listeners.submit({preventDefault(){}});await settle();
 assert.equal(current,'dashboard');assert.equal(global.location.pathname,'/local-validation/dashboard');
 assert.deepEqual(styles.map(s=>s.href.split('/').at(-1)),['tabler.min.css','tom-select.min.css','dashboard.css']);
 assert.equal(loads.length,9);assert.ok(loads.some(path=>path.endsWith('dashboard-local-runs.js')));assert.equal(input.value,'');
 await click('/local-validation');assert.equal(current,'index');
 const mainHTML=managementHTML.match(/<main\b[^>]*id="local-main"[^>]*>([\s\S]*?)<\/main>/)[1];
 const returnLink=mainHTML.match(/<a\b[^>]*href="([^"]+)"[^>]*>返回交易分析看板<\/a>/);
 assert.ok(returnLink,'authenticated return link must exist inside the fetched actual main');
 assert.equal(navigation.children.length,0);
 assert.deepEqual(styles.map(s=>s.href.split('/').at(-1)),['app.css','local-validation.css']);
 if(process.argv[4]==='true') {
  failStyle=true;await click(returnLink[1]);assert.equal(current,'index');
  assert.deepEqual(styles.map(s=>s.href.split('/').at(-1)),['app.css','local-validation.css'],'failed navigation must remove all candidate styles');
  failStyle=false;
 }
 await click(returnLink[1]);assert.equal(current,'dashboard');
 assert.equal(loads.length,9);assert.equal(styles.length,3);
 // Native chapter activation and native fragment back/forward must stay in
 // this realm. Drive the real click/popstate handlers, not an exported helper.
 const beforeFragments=requests.length;
 let prevented=false;
 const chapter={href:origin+'/local-validation/dashboard#chapter-2',hasAttribute:()=>false};
 events.click({target:{closest:()=>chapter},button:0,preventDefault(){prevented=true}});
 assert.equal(prevented,false);
 for(const hash of ['#chapter-2','#chapter-3','#chapter-2','','#chapter-2','#chapter-3']) {
  global.location.hash=hash;events.popstate({state:null});
  assert.equal(reloads,0,'fragment navigation must not reload the document');
 }
 await settle();assert.equal(requests.length,beforeFragments,'fragments must not fetch another page');
 logout.listeners.click();await settle();
 const request=requests.find(([path])=>path.endsWith('/auth/logout'));
 assert.equal(request[1].headers['X-CSRF-Token'],'memory-only-token');
 assert.equal(current,'login');
 assert.equal(requests.filter(([path])=>path.includes('/plans')||path.includes('/jobs')).length,0);
 assert.equal(reloads,0,'protected logout must succeed in the original realm');
 // A different rendered route, or a different query on the same route,
 // must still reload rather than showing stale content under a new URL.
 global.location.pathname='/local-validation/dashboard';events.popstate({state:null});
 assert.equal(reloads,1,'cross-route history must retain reload behavior');
 global.location.pathname='/local-validation/login';global.location.search='?changed=1';
 events.popstate({state:null});assert.equal(reloads,2,'query history must reload');
})().catch(error=>{console.error(error);process.exitCode=1});
"""
    result = subprocess.run(
        [
            shutil.which("node"),
            "-",
            str(script),
            json.dumps(mounted()[0].get(UI).text),
            str(failed_style).lower(),
        ],
        input=harness,
        text=True,
        encoding="utf-8",
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_dashboard_refresh_shell_contract():
    html = mounted()[0].get(UI + "/dashboard").text
    main = re.search(r'<main\b[^>]*id="local-main"[^>]*>(.*?)</main>', html, re.S)[1]
    assert 'id="dashboard-sidebar"' in main
    assert 'id="dashboard-toggle-nav"' in main
    assert 'id="dashboard-open-collection"' in main
    drawer = re.search(
        r'<dialog\b([^>]*)id="dashboard-collection-drawer"([^>]*)>(.*?)</dialog>', main, re.S
    )
    assert drawer and " open" not in drawer[1] + drawer[2]
    assert 'id="dashboard-collection-form"' in drawer[3]
    assert "data-close-collection" in drawer[3]
    assert (
        main.index('id="dashboard-analysis-form"')
        < main.index('id="dashboard-report"')
        < main.index('id="dashboard-actions-panel"')
    )
    assert 'id="dashboard-advanced-filters"' in main
    assert "data-search-select" in main


def test_dashboard_polished_filter_and_drawer_structure():
    html = mounted()[0].get(UI + "/dashboard").text
    header = re.search(r'<header class="header">(.*?)</header>', html, re.S)[1]
    assert 'href="/local-validation"' not in header
    assert 'class="dashboard-primary-filters"' in html
    assert 'class="dashboard-filter-actions"' in html
    assert '<h2 id="collection-heading">一键采集</h2>' in html
    assert 'class="dashboard-drawer-footer"' in html


def test_dashboard_sidebar_uses_compact_titles_without_changing_chapters():
    html = mounted()[0].get(UI + "/dashboard").text
    sidebar = re.search(r'<aside id="dashboard-sidebar".*?</aside>', html, re.S)[0]
    assert "时段与金额" in sidebar
    assert len(re.findall(r'href="#chapter-\d"', sidebar)) == 8
    assert len(re.findall(r'data-chapter="\d"', html)) == 8
