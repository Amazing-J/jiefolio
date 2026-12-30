'use strict';
let reviewMode='year',reviewYear='',reviewMonth='',reviewCompareMonth='',reviewStart='',reviewEnd='',reviewData=null,reviewArchive='',reviewBenchmark='none';
function reviewParams(){return {benchmark:reviewBenchmark,mode:reviewMode,year:reviewYear||dateToday().slice(0,4),month:reviewMonth||dateToday().slice(0,7),compare_month:reviewCompareMonth,start:reviewStart||dateToday().slice(0,7)+'-01',end:reviewEnd||dateToday()};}
// Only the comparison tool and links to ledger evidence use the flow report.
function reviewBlockers(report){
 const labels={missing_at_close:'期末缺少对应流水',missing_entry:'缺少原始流水',date_mismatch:'流水日期不在估值区间',
  unlinked_entry:'流水未关联期末估值',cny_rate:'历史人民币折算率异常',missing_price:'缺少有效报价',missing_fx:'缺少估值汇率'};
 const issues=Array.isArray(report.blocking_items)?report.blocking_items.filter(item=>item?.code!=='adjustment'):[];
 const list=issues.map(item=>{
  const reason=typeof item==='string'?item:item?.reason||item?.message||item?.label||labels[item?.code]||'请核对记录';
  const account=state.accounts?.find(a=>a.id===item?.account_id);
  const row=state.ledger?.some(row=>row.id===item?.ledger_id);
  const value=Number.isFinite(item?.amount_cny)?signMoney(item.amount_cny):'';
  const action=row?`<button class="text-button" type="button" data-check-ledger="${esc(item.ledger_id)}">查看对应流水</button>`:
   item?.code==='missing_fx'?'<button class="text-button" type="button" data-go="data" data-fx-gap>核对汇率</button>':'';
  const fields=[item?.date||item?.month,account?.name,kindNames[item?.kind],item?.currency,value,reason].filter(Boolean);
  return `<li>${esc(fields.join(' · '))} ${action}</li>`;
 }).join('');
 if(!list)return '';
 const items=`<ul class="review-blockers">${list}</ul>`;
 return currentPage==='ledger'?items:`<details class="review-audit"><summary>历史校正与核对记录（${issues.length} 条）</summary>${items}</details>`;
}
function reviewIntegrityActions(report) {
 const actions = [];
 const list=reviewBlockers(report);
 if (!report.available || report.incomplete_start || report.incomplete_end || report.days === 0) {
  actions.push(['collection', '查看资产核对']);
 }
 if (report.available && !report.verified) actions.push(['ledger', '核对收支与持仓校正']);
 if ((!actions.length&&!list) || reviewArchive) return '';
 return `${list}<div class="review-integrity-actions">${actions.map(([page,label]) =>
  `<button type="button" class="text-button" data-go="${page}">${label} →</button>`).join('')}</div>`;
}
let reviewPageCache=new Map(),reviewPagePending=new Map(),reviewPageRequest=0,reviewPageEpoch=0,reviewReadOrder=0,reviewReadGeneration=0;
const reviewIdentityEpoch=()=>typeof workspaceIdentityEpoch==='number'?workspaceIdentityEpoch:0;
function reviewDescriptor(){
 const params=reviewParams(),archive=reviewArchive;
 const query=new URLSearchParams(archive?{archive_id:archive}:Object.fromEntries(Object.entries(params).filter(([,value])=>value))).toString();
 return {params,archive,key:query,query,today:dateToday()};
}
function reviewToolbarMarkup(params){
 return `<p class="help" data-benchmark-period="${esc(params.year)}">${params.mode==='year'?esc(params.year)+' 年':esc(params.start)+' 至 '+esc(params.end)}</p>`;
}
function returnAttributionMarkup(split,panorama=false){
 const heading='<h3>收益归因（标的涨跌 / 分红利息 / 汇率影响 / 费用）</h3>';
 if(split?.status!=='available')return `<section class="panel return-split">${heading}<p class="help">${esc(split?.reason||'缺少可比持仓或历史汇率，无法拆分收益')}</p></section>`;
 const fields=[['price_return_cny','标的涨跌'],['dividend_return_cny','分红利息'],['fx_return_cny','汇率影响'],['cost_return_cny','交易费用'],['total_return_cny','合计']];
 const row=(part,label)=>`<div class="split-row">${fields.map(([key,title])=>`<div><small>${esc(label)} · ${title}</small><strong class="${profitClass(part[key])}">${esc(signMoney(part[key]))}</strong></div>`).join('')}</div>`;
 const currencies=Object.entries(split.by_currency||{}).map(([key,value])=>row(value,key)).join('');
 return `<section class="panel return-split">${heading}${row(split,split.estimated?'估算':'折合人民币')}
  ${panorama&&split.realized_interest_cny!=null?`<p class="help">到账分红 ${esc(signMoney(split.cash_dividends_cny))} · 实收利息 ${esc(signMoney(split.realized_interest_cny))} · 未解释差额 ${esc(signMoney(split.residual_cny||0))}</p>`:''}
  <p class="help">${panorama?'按可比月计算。权益涨跌按期末汇率折算，固收及现金计到账或估算利息。'+(split.additional_fx_cny?'拆解合计另含非权益期初余额及关联现金流水汇兑 '+esc(signMoney(split.additional_fx_cny))+'，未计入原投资收益。':''):'按期末汇率折算标的涨跌（含费用），分红按入账金额计。未核对的流水可能影响拆分。'}</p>
  ${currencies?`<details><summary>按币种查看 · 折合人民币</summary>${currencies}</details>`:''}</section>`;
}
function renderReviewPage(entry,root){
 const data=entry.data,p=data.primary,params={...entry.params};
 reviewData=data;
 const warning=p.reason||p.rate_reasons?.join('、');
 updateViewHTML(root,`<h3>${esc(data.title)}</h3>
  ${warning?`<div class="notice amber">${esc(warning)}</div>`:''}${reviewIntegrityActions(p)}
  ${returnAttributionMarkup(p.return_attribution)}
  ${benchmarkPanelMarkup(data,params)}
  ${data.archives?.length?`<label>历史基准记录<select id="review-archive"><option value="">当前区间</option>${data.archives.map(a=>`<option value="${esc(a.id)}" ${a.id===reviewArchive?'selected':''}>${esc(a.title)} · ${esc(a.created_at.slice(0,19))}</option>`).join('')}</select></label>`:''}`);
 root.dataset.reviewKey=entry.key;root.dataset.reviewReady='true';root.dataset.reviewVersion=String(entry.request);
}
function validateReviewResponse(data,descriptor){
 const mismatch=()=>{throw new Error('复盘返回的期间与所选条件不一致，已保留原资料');};
 if(!data?.primary||!data.comparison||!['year','month','custom'].includes(data.mode))mismatch();
 if(descriptor.archive){
  const archive=data.archives?.find(item=>item.id===descriptor.archive);
  if(!data.archived_at||(archive&&(archive.title!==data.title||archive.created_at!==data.archived_at)))mismatch();
  return;
 }
 const params=descriptor.params,today=(data.created_at||descriptor.today).slice(0,10);
 if(data.benchmark_id!==undefined&&data.benchmark_id!==params.benchmark)mismatch();
 if(params.benchmark!=='none'&&data.benchmark_id!==params.benchmark)mismatch();
 if(data.mode!==params.mode||String(data.year)!==String(params.year))mismatch();
 const offset=(day,amount)=>{const value=new Date(day+'T00:00:00Z');value.setUTCDate(value.getUTCDate()+amount);return value.toISOString().slice(0,10);};
 const bounds=month=>{const first=month+'-01',last=new Date(first+'T00:00:00Z');last.setUTCMonth(last.getUTCMonth()+1);last.setUTCDate(0);return [first,last.toISOString().slice(0,10)];};
 let start,end,compareStart,compareEnd;
 if(params.mode==='year'){start=params.year+'-01-01';end=params.year+'-12-31';compareStart=(Number(params.year)-1)+'-01-01';compareEnd=(Number(params.year)-1)+'-12-31';}
 else if(params.mode==='month'){[start,end]=bounds(params.month);[compareStart,compareEnd]=bounds(params.compare_month||offset(start,-1).slice(0,7));}
 else {start=params.start;end=params.end;compareEnd=offset(start,-1);compareStart=offset(compareEnd,-Math.round((new Date(end+'T00:00:00Z')-new Date(start+'T00:00:00Z'))/86400000));}
 const expectedEnd=(first,last)=>first>today?last:last>today?today:last;
 if(data.primary.requested_start!==start||data.primary.requested_end!==expectedEnd(start,end)||data.comparison.requested_start!==compareStart||data.comparison.requested_end!==expectedEnd(compareStart,compareEnd))mismatch();
}
function readReviewPage(descriptor,force=false){
 const cached=reviewPageCache.get(descriptor.key);
 if(!force&&reviewPagePending.has(descriptor.key))return reviewPagePending.get(descriptor.key);
 if(!force&&cached&&Date.now()-cached.readAt<15000)return Promise.resolve(cached);
 const epoch=reviewPageEpoch,identity=reviewIdentityEpoch(),generation=reviewReadGeneration,order=++reviewReadOrder;
 const promise=(async()=>{
  const data=await api('/api/review?'+descriptor.query);
  if(epoch!==reviewPageEpoch||identity!==reviewIdentityEpoch()||generation!==reviewReadGeneration)return null;
  validateReviewResponse(data,descriptor);
  const existing=reviewPageCache.get(descriptor.key);
  if(!existing||order>=existing.request){
   reviewPageCache.delete(descriptor.key);reviewPageCache.set(descriptor.key,{...descriptor,data,request:order,readAt:Date.now()});
   while(reviewPageCache.size>12)reviewPageCache.delete(reviewPageCache.keys().next().value);
  }
  return reviewPageCache.get(descriptor.key);
 })();
 reviewPagePending.set(descriptor.key,promise);
 promise.then(()=>{if(reviewPagePending.get(descriptor.key)===promise)reviewPagePending.delete(descriptor.key);},()=>{if(reviewPagePending.get(descriptor.key)===promise)reviewPagePending.delete(descriptor.key);});
 return promise;
}
function prefetchReviewsPage(){return readReviewPage(reviewDescriptor());}
window.addEventListener('workspace:records-changed',()=>{reviewReadGeneration++;for(const entry of reviewPageCache.values())entry.readAt=0;reviewPagePending.clear();});
async function reviewsPage(force=false){
 const root=$('#benchmark-content')||$('#page-reviews'),descriptor=reviewDescriptor(),request=++reviewPageRequest,epoch=reviewPageEpoch,identity=reviewIdentityEpoch(),generation=reviewReadGeneration;
 const cached=reviewPageCache.get(descriptor.key);
 if(cached&&(root.dataset.reviewKey!==descriptor.key||root.dataset.reviewVersion!==String(cached.request)))renderReviewPage(cached,root);
 else if(root.dataset.reviewKey!==descriptor.key||!root.children.length){
  reviewData=null;root.dataset.reviewKey=descriptor.key;delete root.dataset.reviewReady;delete root.dataset.reviewVersion;
  updateViewHTML(root,reviewToolbarMarkup(descriptor.params,true)+'<div class="panel empty" role="status">正在汇总所选期间的真实估值、资金流与历史记录…</div>');
 }
 const current=()=>root.isConnected&&epoch===reviewPageEpoch&&identity===reviewIdentityEpoch()&&generation===reviewReadGeneration&&request===reviewPageRequest&&currentPage==='reviews'&&reviewDescriptor().key===descriptor.key;
 try{const entry=await readReviewPage(descriptor,force);if(entry&&current())renderReviewPage(entry,root);}
 catch(error){if(current()){
  root.querySelector('.review-read-error')?.remove();
  const retained=root.dataset.reviewReady==='true';
  if(!retained)updateViewHTML(root,reviewToolbarMarkup(descriptor.params,true));
  root.insertAdjacentHTML('afterbegin',`<div class="notice amber review-read-error" role="status">${esc(error.message)}；${retained?'仍显示所选期间上次已读取的复盘，实际估值日期保持原值。':'所选期间暂时无法读取，请稍后重试。'} <button type="button" class="button" data-review-retry>重新读取</button></div>`);
 }}
}
window.addEventListener('workspace:clear-private',()=>{reviewPageEpoch++;reviewPageRequest++;reviewPageCache.clear();reviewPagePending.clear();reviewData=null;reviewBenchmark='none';});

document.addEventListener('change',e=>{
 const v=e.target.value,id=e.target.id;
 if(id==='review-benchmark'){reviewBenchmark=v;reviewArchive='';reviewsPage();return;}
 if(id==='review-archive'){reviewArchive=v;reviewsPage();return;}
});
document.addEventListener('click',async e=>{
 const entry=e.target.closest('[data-check-ledger]');
 if(entry){
  const id=entry.dataset.checkLedger;
  if(currentPage!=='ledger')changePage('ledger');
  const row=$$('[data-ledger-id]').find(row=>row.dataset.ledgerId===id);
  for(let panel=row?.closest('details');panel;panel=panel.parentElement.closest('details'))panel.open=true;
  if(row){row.tabIndex=-1;revealCard(row,row);}return;
 }
 const button=e.target.closest('[data-review-retry]');
 if(button)return withBusyButton(button,()=>reviewsPage(true));
});
