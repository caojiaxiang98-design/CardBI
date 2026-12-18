(function (global) {
  'use strict';
  const PATH = '/dashboard/local-runs', API = '/api/v1/local-validation';
  const states = {queued:'已排队',running:'执行中',ready:'报告已就绪',failed:'失败，已停止',unknown:'结果未知，请核对原运行'};
  const unitLabels = Object.freeze({pending:'待处理',reserved:'采集中',reused:'已复用',ready:'已处理',failed:'失败',unknown:'待核对'});
  const errors = {RETRY_CONFIRMATION_REQUIRED:'已有尝试，须明确确认重试',SOURCE_INCOMPLETE:'来源完整性未确认',TIMEOUT:'执行超时',LEASE_LOST:'执行租约失效',QUALITY_FAILED:'数据校验未通过',UNAUTHORIZED:'当前会话无权操作',AUTHENTICATION_REQUIRED:'请重新登录',CLEANUP_UNKNOWN:'清理结果待核对',PLAN_EXPIRED:'排队期间一次性授权已过期，未继续采集；请重新确认授权'};
  const rejections = Object.freeze({
    INVALID_CONTRACT:'提交条件不符合要求，请检查日期与机构范围后重新勾选授权。',
    INVALID_WINDOW:'日期范围无效，请选择允许的历史日期后重新勾选授权。',
    INVALID_ID:'所选机构或运行标识无效，请核对选择后重新确认。',
    PLAN_STALE:'提交范围未获接受，请检查日期与机构；冻结日期和未来日期不可采集。',
    UNAUTHORIZED:'当前会话无权提交此范围，请核对授权机构或重新登录。',
    AUTHENTICATION_REQUIRED:'请重新登录后，再确认本次范围与一次性授权。',
    REQUEST_REJECTED:'本次提交已被拒绝，请检查范围后重新勾选授权。',
    FORMAL_COLLECTION_DISABLED:'当前采集入口未开放，请确认服务已启用后再手动提交。',
    RETRY_CONFIRMATION_REQUIRED:'所选范围已有尝试，请核对原运行并明确确认重试。',
    LIMIT_EXCEEDED:'本次范围或队列超过限制，请缩小范围或稍后手动提交。'
  });
  function create(host, bridge) {
    const find = id => host.querySelector('#'+id), doc = host.ownerDocument;
    const form=find('dashboard-collection-form'), consent=find('local-runs-consent');
    for(const id of ['local-runs-controls','local-runs-panel']) {const node=find(id);if(node)node.hidden=false;}
    for(const id of ['dashboard-legacy-analysis','dashboard-report']) {const node=find(id);if(node)node.hidden=true;}
    for(const id of ['dashboard-recover-collection','dashboard-new-collection','formal-collection']) {const node=find(id);if(node){node.hidden=true;node.disabled=true;}}
    const oldConsent=form.elements.collection_consent;if(oldConsent){oldConsent.disabled=true;oldConsent.checked=false;const label=oldConsent.closest?.('label');if(label)label.hidden=true;}
    const collectionNote=find('collection-note');if(collectionNote)collectionNote.textContent='明确提交所选范围的一次性采集，完成后在当前看板查看非正式报告。全天完整性未核实；失败后不自动重试。';
    let pendingSubmission=null,shownReportKey=null,reportFrame=null;
    let current=null,busy=false,uncertain=false,alive=true,timer=null,sequence=0,readBusy=false;
    const bindings=[], setTimer=bridge.setTimer||global.setTimeout.bind(global), clearTimer=bridge.clearTimer||global.clearTimeout.bind(global);
    const note=value=>{if(alive)for(const id of ['local-runs-status','dashboard-collection-status']){const node=find(id);if(node)node.textContent=value;}};
    const listen=(el,event,fn)=>{el.addEventListener(event,fn);bindings.push(()=>el.removeEventListener(event,fn));};
    const stop=()=>{if(timer!==null)clearTimer(timer);timer=null;};
    const pending=()=>current&&['queued','running'].includes(current.state);
    function permissions(){
      if(!alive)return;
      const writable=bridge.canWrite()===true;
      form.querySelector('fieldset').disabled=!writable||busy||pending()||uncertain||pendingSubmission!==null;
      find('collect-dashboard').disabled=!writable||busy||pending()||uncertain||pendingSubmission!==null||current?.state==='unknown'||!consent.checked;
      find('collect-dashboard').textContent='一键采集并查看报告';
      find('local-runs-retry').hidden=!current||!['failed','unknown'].includes(current.state);
      const retryScope=find('local-runs-retry-scope');
      if(retryScope){
        retryScope.hidden=!current||!['failed','unknown'].includes(current.state);
        retryScope.textContent=retryScope.hidden?'':'重试原运行范围：'+current.units.map(unit=>unit.institution_id+' / '+unit.business_date).join('；')+'。仅重试原运行的失败或待核对单元，已处理单元复用；不使用上方新采集日期和机构选择。';
      }
      find('local-runs-retry').disabled=!writable||busy||uncertain||pendingSubmission!==null||!consent.checked;
      find('local-runs-recover').hidden=pendingSubmission===null;
      find('local-runs-recover').disabled=!writable||busy||readBusy||pendingSubmission===null;
      consent.disabled=!writable||busy||pending()||uncertain||pendingSubmission!==null;
      find('local-runs-refresh').disabled=busy||readBusy;
    }
    function decode(run){
      if(!run||typeof run.run_id!=='string'||!/^[0-9a-f]{32}$/.test(run.run_id)||!Object.hasOwn(states,run.state)||run.coverage!=='unverified'||!Array.isArray(run.units)||run.units.length>100||!(run.report_id===null||typeof run.report_id==='string'&&/^[0-9a-f]{64}$/.test(run.report_id))||run.state==='ready'&&run.report_id===null)throw Error('INVALID_RUN');
      for(const unit of run.units)if(!unit||typeof unit.institution_id!=='string'||typeof unit.business_date!=='string'||typeof unit.state!=='string'||!Object.hasOwn(unitLabels,unit.state))throw Error('INVALID_UNIT');
      return run;
    }
    function accept(run,activate=true){
      current=decode(run);uncertain=false;
      note(states[current.state]+' · 非正式 / 全天完整性未核实'+(errors[current.safe_error]?' · '+errors[current.safe_error]:current.safe_error?' · 执行未完成，请核对状态':''));
      const rows=current.units.map(unit=>{const li=doc.createElement('li');li.textContent=unit.institution_id+' · '+unit.business_date+' · '+unitLabels[unit.state]+(errors[unit.safe_error]?' · '+errors[unit.safe_error]:'');return li;});
      find('local-runs-units').replaceChildren(...rows);
      if(current.state==='ready'){
        const reportKey=current.run_id+':'+current.report_id;
        if(shownReportKey!==reportKey){
        const frame=doc.createElement('iframe');frame.setAttribute('sandbox','allow-scripts');frame.setAttribute('referrerpolicy','no-referrer');frame.title='非正式报告 / 全天完整性未核实';frame.style && (frame.style.cssText='width:100%;height:80vh;border:1px solid #ddd');
        frame.src=API+PATH+'/'+current.run_id+'/report';find('local-runs-report').replaceChildren(frame);shownReportKey=reportKey;reportFrame=frame;
        }
        if(activate){const drawer=find('dashboard-collection-drawer');if(drawer?.open)drawer.close();find('local-runs-report').scrollIntoView?.({block:'start'});}
      }
      permissions();
    }
    function schedule(){stop();if(alive&&pending())timer=setTimer(()=>read(current.run_id,true),3000);}
    async function read(id,poll=false){
      if(readBusy||busy||!alive)return;readBusy=true;permissions();const seq=++sequence;
      try{const response=await bridge.request(PATH+'/'+id,{method:'GET'});if(!alive||seq!==sequence)return;if(response.run?.run_id!==id)throw Error('INVALID_RUN');accept(response.run);if(poll)schedule();}
      catch(_){if(alive){stop();uncertain=true;note('状态读取失败，未重新提交。请手动刷新并核对原运行。');}}
      finally{readBusy=false;permissions();}
    }
    function date(value){if(!/^[0-9]{4}-[0-9]{2}-[0-9]{2}$/.test(value))throw Error('INVALID_DATE');const n=Date.parse(value+'T00:00:00Z');if(!Number.isFinite(n)||new Date(n).toISOString().slice(0,10)!==value)throw Error('INVALID_DATE');return n/86400000;}
    async function submit(retry=false){
      if(!alive||busy||readBusy||pending()||uncertain||pendingSubmission!==null||!bridge.canWrite()||!consent.checked)return;
      let body,path=PATH;
      try{
        if(retry){if(!['failed','unknown'].includes(current?.state))return;path+='/'+current.run_id+'/retry';body={accepted_once:true};}
        else{if(current?.state==='unknown')return;const start=form.elements.collection_start.value,end=form.elements.collection_end.value;const days=date(end)-date(start)+1;const institutions=[...new Set(Array.from(form.elements.collection_institution_ids.selectedOptions,o=>o.value))];if(days<1||days>7||!institutions.length||institutions.length>2||days*institutions.length>14)throw Error('INVALID_SCOPE');body={start_date:start,end_date:end,institution_ids:institutions,accepted_once:true};}
      }catch(_){note('请选择有效机构和日期范围（最多7天、14个机构日期单元），并确认一次性授权。');return;}
      // Freeze before the first await: recovery never allocates another budget key.
      if(body.institution_ids)Object.freeze(body.institution_ids);
      pendingSubmission=Object.freeze({path,body:Object.freeze(body),key:(bridge.newKey||(()=>global.crypto.randomUUID()))()});
      return sendPending();
    }
    async function sendPending(){
      if(!alive||busy||readBusy||pendingSubmission===null||!bridge.canWrite())return;
      const original=pendingSubmission;
      busy=true;stop();++sequence;consent.checked=false;permissions();note('正在核对本次一次性授权；请勿重复操作。');
      try{
        const response=await bridge.request(original.path,{method:'POST',body:original.body,key:original.key});
        if(!alive)return;accept(response.run);pendingSubmission=null;uncertain=false;schedule();
      }
      catch(error){if(alive){
        const rejected=Number.isInteger(error?.status)&&error.status>=400&&error.status<500&&error.status!==408&&Object.hasOwn(rejections,error?.message);
        if(rejected){pendingSubmission=null;uncertain=false;consent.checked=false;note(rejections[error.message]+' 原报告保留；不会自动重试。');}
        else{uncertain=true;note('提交结果未知，未自动重发。可明确点击“核对原提交（不新增预算）”，使用原幂等键与原请求核对；原报告保留。');}
      }}
      finally{busy=false;permissions();}
    }
    async function refresh(restore=false){
      if(!alive||busy||readBusy)return;readBusy=true;permissions();
      try{const response=await bridge.request(PATH,{method:'GET'});if(!alive)return;if(!Array.isArray(response.runs)||response.runs.length>20)throw Error('INVALID_LIST');const runs=response.runs.map(decode);
        const items=runs.map(run=>{const li=doc.createElement('li'),button=doc.createElement('button');button.type='button';button.textContent=run.run_id.slice(0,8)+' · '+states[run.state]+' · 非正式 / 全天完整性未核实';button.addEventListener('click',()=>{if(busy||readBusy)return;stop();read(run.run_id,true);});li.append(button);return li;});find('local-runs-history').replaceChildren(...items);
        if(restore===true&&runs.length){
          const ready=runs.find(run=>run.state==='ready');
          if(ready&&!find('local-runs-report').children.length)accept(ready,false);
          accept(runs[0],false);schedule();
        }else note('已刷新最近运行。请选择原运行核对；不会自动提交或重试。');
      }catch(_){note('运行列表暂不可用，请登录后手动重试；未发起采集。');}
      finally{readBusy=false;permissions();}
    }
    listen(host,'click',event=>{
      const anchor=event.target?.closest?.('a[href]');
      const href=anchor?.getAttribute('href');
      if(typeof href!=='string'||!/^#chapter-[1-8]$/.test(href))return;
      event.preventDefault();
      if(!reportFrame?.contentWindow){note('先选择或生成报告，再查看章节。');return;}
      // Opaque sandbox origin requires wildcard; payload contains public nav IDs only.
      reportFrame.contentWindow.postMessage({type:'cardbi-observed-navigate',chapter:href.slice(1)},'*');
    });
    listen(find('collect-dashboard'),'click',()=>submit());listen(find('local-runs-retry'),'click',()=>submit(true));listen(find('local-runs-recover'),'click',sendPending);listen(find('local-runs-refresh'),'click',()=>refresh());listen(consent,'change',permissions);
    listen(form,'change',event=>{if(event.target!==consent)consent.checked=false;permissions();});permissions();
    return Object.freeze({submit,recover:sendPending,refresh,permissions,mount:()=>refresh(true),dispose(){alive=false;stop();++sequence;for(const remove of bindings)remove();}});
  }
  const api=Object.freeze({create});if(typeof module!=='undefined'&&module.exports)module.exports=api;else global.CardBIDashboardLocalRuns=api;
})(typeof window==='undefined'?globalThis:window);
