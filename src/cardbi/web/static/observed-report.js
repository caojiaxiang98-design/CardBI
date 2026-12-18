(() => {
  'use strict';
  const model=JSON.parse(document.getElementById('observed-data').textContent);
  const currency=document.getElementById('currency'), channel=document.getElementById('channel');
  const charts=new Map();
  function options(select,values,all){
    select.replaceChildren();
    if(all){const opt=document.createElement('option');opt.value='all';opt.textContent='全部支付通道';select.append(opt);}
    values.forEach(value=>{const opt=document.createElement('option');opt.value=all?'channel:'+value:value;opt.textContent=value||'未提供通道';select.append(opt);});
  }
  function metric(data,name){return data?.metrics?.['consumption.'+name]?.value??null;}
  function text(id,value){document.getElementById(id).textContent=value===null?'暂无数据':String(value);}
  function count(row){return row.metrics['consumption.terminal_count'].value;}
  function chart(id,option){
    let instance=charts.get(id);if(!instance){instance=echarts.init(document.getElementById(id),null,{renderer:'canvas'});charts.set(id,instance);}
    instance.setOption({animation:false,color:['#2563eb','#12b89a','#f6ad45','#8295c6'],tooltip:{renderMode:'richText',confine:true},...option},true);
  }
  function bars(id,rows,hours=false){
    const ordered=[...rows].sort((a,b)=>hours?Number(a.key)-Number(b.key):count(b)-count(a));
    const display=hours?ordered:ordered.slice(0,10);
    chart(id,{grid:{left:55,right:18,top:25,bottom:65},xAxis:{type:'category',data:display.map(x=>x.name),axisLabel:{rotate:hours?0:22,overflow:'truncate',width:80}},yAxis:{type:'value',minInterval:1},series:[{type:'bar',barMaxWidth:36,data:display.map(count),itemStyle:{borderRadius:[5,5,0,0]}}]});
  }
  function render(){
    const data=channel.value==='all'?model.by_currency[currency.value]:model.slices[currency.value]?.[channel.value.slice(8)];
    text('terminal',metric(data,'terminal_count'));text('success',metric(data,'success_count'));text('failed',metric(data,'failed_count'));
    const rate=metric(data,'terminal_success_rate');text('rate',rate===null?null:(Number(rate)*100).toFixed(2)+'%');
    ['attempt','success'].forEach(kind=>{const value=metric(data,kind+'_amount');text(kind+'-amount',value===null?null:currency.value+' '+value);});
    const groups=data?.groups??{};
    chart('status-chart',{legend:{bottom:0},series:[{type:'pie',radius:['48%','72%'],label:{show:false},data:rate===null?[]:[{name:'成功',value:metric(data,'success_count')},{name:'失败',value:metric(data,'failed_count')}]}]});
    [['card-chart','card_type'],['three-ds-chart','3ds_tag'],['bin-chart','BIN6'],['failure-chart','raw_failure_code'],['hour-chart','source_hour']].forEach(([id,group])=>bars(id,groups[group]??[],group==='source_hour'));
    const table=document.getElementById('merchant-table');table.replaceChildren();
    [...(groups.merchant??[])].sort((a,b)=>count(b)-count(a)).slice(0,10).forEach(row=>{const tr=document.createElement('tr');[row.name,count(row)].forEach(value=>{const td=document.createElement('td');td.textContent=String(value);tr.append(td);});table.append(tr);});
    if(!table.children.length){const tr=document.createElement('tr');const td=document.createElement('td');td.colSpan=2;td.textContent='暂无可识别商户号';tr.append(td);table.append(tr);}
  }
  function changeCurrency(){options(channel,Object.keys(model.slices[currency.value]??{}),true);render();}
  options(currency,Object.keys(model.by_currency),false);currency.addEventListener('change',changeCurrency);channel.addEventListener('change',render);
  changeCurrency();window.addEventListener('resize',()=>charts.forEach(instance=>instance.resize()));
  window.addEventListener('message',event=>{
    if(event.source!==window.parent||!event.data||event.data.type!=='cardbi-observed-navigate'||
       typeof event.data.chapter!=='string'||!/^chapter-[1-8]$/.test(event.data.chapter))return;
    document.getElementById(event.data.chapter)?.scrollIntoView({block:'start'});
  });
})();
