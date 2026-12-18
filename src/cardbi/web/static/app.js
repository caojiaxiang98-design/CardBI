document.addEventListener("click",(event)=>{const target=event.target.closest("[data-print]");if(target)window.print()});

for(const host of document.querySelectorAll("[data-transactions]")){
  fetch(host.dataset.transactions,{headers:{Accept:"application/json"}})
    .then((response)=>{if(!response.ok)throw new Error("unavailable");return response.json()})
    .then((page)=>{
      const rows=page.rows||[];
      if(!rows.length){host.innerHTML='<p class="muted-copy">当前授权范围没有可展示的交易记录。</p>';return}
      host.innerHTML=`<div class="table-wrap"><table><thead><tr><th>业务日期</th><th>机构</th><th>商户</th><th>币种</th><th>金额</th><th>状态</th><th>响应码</th></tr></thead><tbody>${rows.map((row)=>`<tr><td>${escapeText(row.dimensions.business_date)}</td><td>${escapeText(row.dimensions.institution_id)}</td><td>${escapeText(row.dimensions.merchant_id)}</td><td>${escapeText(row.dimensions.currency)}</td><td>${escapeText(row.amount)}</td><td>${escapeText(row.status)}</td><td>${escapeText(row.dimensions.response_code)}</td></tr>`).join("")}</tbody></table></div>`;
    })
    .catch(()=>{host.innerHTML='<p class="muted-copy">明细读取失败或当前会话无权访问。</p>'})
}

for(const host of document.querySelectorAll("[data-card-groups]")){
  fetch(host.dataset.cardGroups,{headers:{Accept:"application/json"}})
    .then((response)=>{if(!response.ok)throw new Error("unavailable");return response.json()})
    .then((page)=>{
      const rows=page.rows||[];
      if(!rows.length){host.innerHTML='<p class="muted-copy">当前授权范围没有卡组观察记录。</p>';return}
      host.innerHTML=`<div class="table-wrap"><table><thead><tr><th>脱敏卡组</th><th>机构</th><th>成功</th><th>失败</th><th>尝试金额</th><th>成功金额</th></tr></thead><tbody>${rows.map((row)=>`<tr><td>${escapeText(row.masked_card_group)}</td><td>${escapeText(row.cell.dimensions.institution_id)}</td><td>${escapeText(row.cell.success_count)}</td><td>${escapeText(row.cell.failed_count)}</td><td>${escapeText(row.cell.attempt_amount)}</td><td>${escapeText(row.cell.success_amount)}</td></tr>`).join("")}</tbody></table></div>`;
    })
    .catch(()=>{host.innerHTML='<p class="muted-copy">卡组观察读取失败或当前会话无权访问。</p>'})
}

function escapeText(value){const node=document.createElement("span");node.textContent=String(value??"");return node.innerHTML}

for(const bar of document.querySelectorAll("[data-export-base]")){
  const status=bar.querySelector("[data-export-status]");
  for(const button of bar.querySelectorAll("[data-export-format]"))button.addEventListener("click",()=>{
    button.disabled=true;status.textContent="正在创建固定快照导出任务…";
    fetch(`${bar.dataset.exportBase}?format=${encodeURIComponent(button.dataset.exportFormat)}`,{
      method:"POST",headers:{"X-CardBI-Export-Intent":"1","Accept":"application/json"}
    }).then((response)=>{if(!response.ok)throw new Error("rejected");return response.json()})
      .then((job)=>{status.textContent=`任务 ${job.job_id.slice(0,12)} 已进入队列，快照 ${job.snapshot_id.slice(0,12)}。`;pollExport(job.job_id,status);})
      .catch(()=>{status.textContent="导出请求被拒绝或队列暂不可用。";})
      .finally(()=>{button.disabled=false});
  });
}

function pollExport(jobId,status){
  fetch(`/api/v1/exports/${encodeURIComponent(jobId)}`,{headers:{Accept:"application/json"}})
    .then((response)=>{if(!response.ok)throw new Error("unavailable");return response.json()})
    .then((job)=>{
      if(job.state==="complete"){
        status.replaceChildren(document.createTextNode("导出已完成："));
        const link=document.createElement("a");link.href=`/api/v1/exports/${encodeURIComponent(jobId)}/download`;link.textContent="下载文件";status.append(link);return;
      }
      if(job.state==="failed"){status.textContent=`导出失败（${job.safe_error_code||"BUILD_FAILED"}）。`;return;}
      status.textContent=`导出任务 ${jobId.slice(0,12)}：${job.state}。`;
      window.setTimeout(()=>pollExport(jobId,status),1500);
    })
    .catch(()=>{status.textContent="无法读取导出状态，任务可能已过期。";});
}
