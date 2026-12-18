/* Explicit source-free build/archive actions. Injected HTTP only; no import I/O. */
(function(global){
  "use strict";
  const VERSION="cardbi.dashboard.v1", ZERO="0".repeat(64);
  const STATES={build:new Set(["queued","running","succeeded","failed","unknown","expired"]),archive:new Set(["queued","building","ready","failed","expired","unknown"])};
  const CLOSED={build:new Set(["succeeded","failed","expired","unknown"]),archive:new Set(["ready","failed","expired","unknown"])};
  const LABELS={build:{queued:"已排队",running:"构建中",succeeded:"构建完成",failed:"失败，已停止",unknown:"结果未知",expired:"已过期"},archive:{queued:"已排队",building:"生成中",ready:"HTML已保存",failed:"失败，已停止",unknown:"结果未知",expired:"已过期"}};
  const ERRORS=new Set("UNAUTHORIZED AUTHENTICATION_REQUIRED FORMAL_COLLECTION_DISABLED DIMENSIONS_NOT_READY TIMEOUT CLEANUP_UNKNOWN SOURCE_INCOMPLETE SCHEMA_DRIFT QUALITY_FAILED COMMIT_UNKNOWN CANCELLED LEASE_LOST SOURCE_FAILED PLAN_EXPIRED PLAN_STALE RETRY_CONFIRMATION_REQUIRED LIMIT_EXCEEDED".split(" "));
  const check=x=>{if(!x)throw Error("INVALID_CONTRACT")};
  function shape(x,keys){check(x&&typeof x==="object"&&!Array.isArray(x)&&Object.keys(x).length===keys.length&&keys.every(k=>Object.hasOwn(x,k)));return x}
  const digest=x=>{check(typeof x==="string"&&/^[0-9a-f]{64}$/.test(x));return x};
  const id=x=>{check(typeof x==="string"&&/^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/.test(x));return x};
  const utc=x=>{check(typeof x==="string"&&/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z$/.test(x)&&Number.isFinite(Date.parse(x)));check(new Date(Date.parse(x)).toISOString().slice(0,19)===x.slice(0,19));return Date.parse(x)};
  const freeze=x=>{if(x&&typeof x==="object"){Object.values(x).forEach(freeze);Object.freeze(x)}return x};
  const copy=x=>JSON.parse(JSON.stringify(x));
  const scopeLabel=s=>s.window.start+" — "+s.window.end+" · 机构 "+s.institution_ids.join(" / ")+(s.comparison_window?" · 对比 "+s.comparison_window.start+" — "+s.comparison_window.end:"");
  function createDashboardActions(host,bridge){
    const doc=host.ownerDocument,find=x=>host.querySelector("#dashboard-"+x),form=find("build-form");
    const core=bridge.controller||global.CardBIDashboardController;
    check(form&&core&&typeof bridge.request==="function"&&typeof bridge.canWrite==="function"&&typeof bridge.getAcceptedQuery==="function"&&typeof bridge.acceptSnapshot==="function");
    const caps=shape(bridge.capabilities,["analysis_build","archives"]);check(typeof caps.analysis_build==="boolean"&&typeof caps.archives==="boolean");
    const setTimer=bridge.setTimer||global.setTimeout.bind(global),clearTimer=bridge.clearTimer||global.clearTimeout.bind(global);
    let alive=true,locked=false;const listeners=[],jobs={build:null,archive:null},controls={build:{seq:0,timer:null,abort:null},archive:{seq:0,timer:null,abort:null}};
    const writable=()=>alive&&!locked&&bridge.canWrite()===true;
    const enabled=kind=>writable()&&(kind==="build"?caps.analysis_build:caps.archives);
    const note=(kind,message)=>{if(alive)find(kind+"-status").textContent=message};
    function remember(){if(bridge.memory)bridge.memory.value=freeze(Object.fromEntries(Object.entries(jobs).map(([kind,j])=>[kind,j?{key:j.key,body:j.body,expected:j.expected,state:j.state,identity:j.identity,result:j.result}:null])))}
    const bind=(node,event,fn)=>{if(node){node.addEventListener(event,fn);listeners.push(()=>node.removeEventListener(event,fn))}};
    function refresh(){
      if(!alive)return;
      form.querySelector("fieldset").disabled=!enabled("build")||jobs.build!==null;
      find("build").disabled=!enabled("build")||jobs.build!==null;
      find("archive").disabled=!enabled("archive")||jobs.archive!==null||!bridge.getAcceptedQuery();
      for(const kind of ["build","archive"]){const j=jobs[kind];find(kind+"-recover").hidden=j?.state!=="unknown";find(kind+"-recover").disabled=!enabled(kind)||Boolean(j?.busy);find(kind+"-new").hidden=!j||!CLOSED[kind].has(j.state)||j.state==="unknown";find(kind+"-new").disabled=!enabled(kind)||Boolean(j?.busy)}
      find("build-accept").hidden=jobs.build?.state!=="succeeded";find("build-accept").disabled=!writable();
      const link=find("archive-download");link.hidden=jobs.archive?.state!=="ready";
      if(jobs.archive?.state==="ready")link.href="/api/v1/local-validation/dashboard/archives/"+digest(jobs.archive.identity)+"/download";
    }
    function stop(kind){const c=controls[kind];if(c.timer!==null)clearTimer(c.timer);c.timer=null}
    function unknown(kind,error){if(!alive)return;const j=jobs[kind];j.state="unknown";stop(kind);if(error?.status===401||error?.code==="AUTHENTICATION_REQUIRED")locked=true;remember();note(kind,"结果未知；保留原请求与幂等键，仅可明确核对原请求，不自动重新提交。");refresh()}
    async function scopeHash(scope){return core.querySHA256({snapshot_id:ZERO,selection:{scope:{window:scope.window,comparison_window:scope.comparison_window,institution_ids:scope.institution_ids}}})}
    function scopeBody(){
      const e=form.elements;return {window:{start:e.start.value,end:e.end.value},comparison_window:e.comparison_enabled.checked?{start:e.comparison_start.value,end:e.comparison_end.value}:null,institution_ids:Array.from(e.institution_ids.selectedOptions,o=>o.value)};
    }
    async function decode(kind,envelope){
      shape(envelope,[kind,"correlation_id"]);check(typeof envelope.correlation_id==="string"&&envelope.correlation_id.length>0&&envelope.correlation_id.length<=128);
      const j=jobs[kind],v=envelope[kind];
      if(kind==="build"){
        shape(v,["build_id","state","scope","expires_at_utc","snapshot_id","version"]);id(v.build_id);check(v.version==="cardbi.dashboard-build-status.v1");utc(v.expires_at_utc);
        shape(v.scope,["window","comparison_window","institution_ids","version"]);check(v.scope.version===VERSION);check(await scopeHash(v.scope)===j.expected.scope_sha256);
        if(v.state==="succeeded")digest(v.snapshot_id);else check(v.snapshot_id===null);
      }else{
        shape(v,["archive_id","state","snapshot_id","query_sha256","dataset_sha256","submitted_at","expires_at","safe_error","version"]);digest(v.archive_id);check(v.version==="cardbi.dashboard-archive-status.v1");check(utc(v.expires_at)>utc(v.submitted_at));
        for(const key of ["snapshot_id","query_sha256","dataset_sha256"])check(digest(v[key])===j.expected[key]);check(v.safe_error===null||ERRORS.has(v.safe_error));
      }
      check(STATES[kind].has(v.state));const identity=kind==="build"?v.build_id:v.archive_id;check(j.identity===null||j.identity===identity);return freeze(copy(v));
    }
    function schedule(kind){stop(kind);const j=jobs[kind];if(!alive||!j?.identity||CLOSED[kind].has(j.state))return;controls[kind].timer=setTimer(async()=>{controls[kind].timer=null;await poll(kind)},doc.hidden?15000:3000)}
    async function accept(kind,envelope,own){const v=await decode(kind,envelope);if(!alive||own!==controls[kind].seq)return null;const j=jobs[kind];j.result=v;j.identity=kind==="build"?v.build_id:v.archive_id;j.state=v.state;j.errors=0;remember();
      note(kind,(kind==="build"?"已有数据构建":"已接受看板归档")+" · "+LABELS[kind][v.state]+" · "+scopeLabel(kind==="build"?j.body.scope:j.body.selection.scope)+" · 请求 "+j.identity+(kind==="archive"?" · 固定快照 "+j.expected.snapshot_id+" · 查询摘要 "+j.expected.query_sha256:""));schedule(kind);refresh();return v}
    const path=kind=>"/dashboard/"+(kind==="build"?"analysis-builds":"archives");
    async function poll(kind){const j=jobs[kind],c=controls[kind];if(!alive||!j?.identity||CLOSED[kind].has(j.state))return null;const own=++c.seq;c.abort?.abort();c.abort=new AbortController();try{const v=await bridge.request(path(kind)+"/"+encodeURIComponent(j.identity),{method:"GET",signal:c.abort.signal});if(!alive||own!==c.seq)return null;return await accept(kind,v,own)}catch(e){if(alive&&own===c.seq){if([401,403,404].includes(e?.status)||++j.errors>=3)unknown(kind,e);else schedule(kind)}return null}}
    function send(kind){const j=jobs[kind],c=controls[kind];if(j.busy)return j.busy;const own=++c.seq;c.abort?.abort();c.abort=new AbortController();j.state="submitting";remember();
      const work=Promise.resolve().then(async()=>{try{const response=await bridge.request(path(kind),{method:"POST",body:j.body,key:j.key,signal:c.abort.signal});if(!alive||own!==c.seq)return null;return await accept(kind,response,own)}catch(e){if(alive&&own===c.seq)unknown(kind,e);return null}finally{j.busy=null;refresh()}});j.busy=work;refresh();return work;
    }
    async function submit(kind){if(!enabled(kind)||jobs[kind])return jobs[kind]?.busy||null;
      // Reserve before asynchronous validation/hash so concurrent clicks cannot allocate keys.
      const j={key:null,body:null,expected:null,state:"preparing",identity:null,result:null,busy:null,errors:0};jobs[kind]=j;refresh();
      try{
        if(kind==="build"){j.body=freeze({scope:scopeBody()});j.expected=freeze({scope_sha256:await scopeHash(j.body.scope)})}
        else{const accepted=bridge.getAcceptedQuery();check(accepted);j.body=freeze(copy(accepted.query));const sha=await core.querySHA256(j.body);check(sha===accepted.query_sha256);j.expected=freeze({snapshot_id:digest(j.body.snapshot_id),query_sha256:sha,dataset_sha256:digest(accepted.dataset_sha256)})}
        if(!alive||jobs[kind]!==j||!enabled(kind)){jobs[kind]=null;return null}
        j.key=(bridge.newKey||(()=>global.crypto.randomUUID()))();check(typeof j.key==="string"&&j.key.length>0&&j.key.length<=128);return await send(kind);
      }catch(e){if(alive&&jobs[kind]===j){if(j.key)unknown(kind,e);else{jobs[kind]=null;note(kind,"条件无效或没有已接受的报表；未提交，不会补采。");refresh()}}return null}
    }
    function recover(kind){const j=jobs[kind];if(!enabled(kind)||!j||j.state!=="unknown"||j.busy)return Promise.resolve(null);if(j.identity){j.state="running";j.errors=0;return poll(kind)}return send(kind)}
    function fresh(kind){const j=jobs[kind];if(!enabled(kind)||!j||j.busy||!CLOSED[kind].has(j.state)||j.state==="unknown")return;stop(kind);++controls[kind].seq;controls[kind].abort?.abort();jobs[kind]=null;remember();refresh()}
    async function acceptBuild(){const j=jobs.build;if(!writable()||j?.state!=="succeeded")return null;return bridge.acceptSnapshot(j.result.snapshot_id,copy(j.result.scope))}
    function dispose(){if(!alive)return;for(const kind of ["build","archive"]){const j=jobs[kind];if(j?.key===null)jobs[kind]=null;stop(kind);++controls[kind].seq;controls[kind].abort?.abort()}remember();alive=false;for(const remove of listeners)remove()}
    for(const kind of ["build","archive"]){bind(find(kind),"click",()=>submit(kind));bind(find(kind+"-recover"),"click",()=>recover(kind));bind(find(kind+"-new"),"click",()=>fresh(kind))}
    bind(form,"submit",event=>{event.preventDefault();return submit("build")});bind(doc,"visibilitychange",()=>{for(const kind of ["build","archive"])schedule(kind)});bind(find("build-accept"),"click",()=>acceptBuild());
    const cached=bridge.memory?.value;
    for(const kind of ["build","archive"]){if(cached?.[kind]){const j=copy(cached[kind]);jobs[kind]={...j,state:CLOSED[kind].has(j.state)?j.state:"unknown",busy:null,errors:0};note(kind,"保留原请求 "+(j.identity||"结果待核对")+"；不自动提交。");}}
    refresh();return Object.freeze({refresh,submitBuild:()=>submit("build"),submitArchive:()=>submit("archive"),recoverBuild:()=>recover("build"),recoverArchive:()=>recover("archive"),newBuild:()=>fresh("build"),newArchive:()=>fresh("archive"),acceptBuild,dispose,getState:()=>freeze({build:jobs.build?{state:jobs.build.state,identity:jobs.build.identity}:null,archive:jobs.archive?{state:jobs.archive.state,identity:jobs.archive.identity}:null})});
  }
  const api=Object.freeze({createDashboardActions});if(typeof module!=="undefined"&&module.exports)module.exports=api;else global.CardBIDashboardActions=api;
})(typeof window==="undefined"?globalThis:window);
