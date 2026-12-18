"""Frontend-only retry explanation regression; synthetic DOM, no services."""
from tests.contract.test_dashboard_javascript import run_js, fixture as fixture, payload as payload


def test_retry_confirmation_is_explained_without_collection_or_expiry_claim(fixture):
    run_js(fixture, r"""
latest=status('a'.repeat(64),true);await page.mount();collectReady();
handler=path=>{if(path==='/dashboard/collect'){const c=collection('failed');c.collection.safe_error='RETRY_CONFIRMATION_REQUIRED';return c}};
await page.submitCollection();
const message=root.querySelector('#dashboard-collection-status').textContent;
assert.ok(message.includes('\u5df2\u6709\u91c7\u96c6\u5c1d\u8bd5'));
assert.ok(message.includes('\u672a\u65b0\u589e\u6765\u6e90\u8c03\u7528'));
assert.ok(message.includes('\u4e0d\u662f\u6388\u6743\u8fc7\u671f'));
assert.equal(timers.size,0);
assert.equal(calls.filter(x=>x.path==='/dashboard/collect').length,1);
page.dispose();
""")

def test_new_mode_mount_reads_status_and_runs_once_without_posts(fixture):
    run_js(fixture, r"""
root.dataset={localRuns:'true'};
globalThis.CardBIDashboardLocalRuns={create:(host,bridge)=>({mount:()=>bridge.request('/dashboard/local-runs',{method:'GET'}),permissions(){},dispose(){}})};
handler=path=>path==='/dashboard/local-runs'?{runs:[],correlation_id:'synthetic'}:undefined;
const localPage=pageAPI.createDashboardPage(root,{request,canWrite:()=>true,controller,rendererAPI:{createDashboardRenderer:()=>({render(){},dispose(){}})},labels:f.labels});
await localPage.mount();await localPage.mount();
assert.equal(calls.filter(c=>c.path==='/dashboard/status').length,1);
assert.equal(calls.filter(c=>c.path==='/dashboard/local-runs').length,1);
assert.equal(calls.length,2);assert.ok(calls.every(c=>c.options.method==='GET'));
localPage.dispose();page.dispose();delete globalThis.CardBIDashboardLocalRuns;
""")
