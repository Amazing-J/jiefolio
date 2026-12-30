'use strict';
let selectedMonth='',selectedArchive='',monthlyData=null;
const monthlyReadCache=new Map(),monthlyReadRequests=new Map(),monthlyReadVersions=new Map();
let monthlyViewRequest=0,monthlyReadOrder=0,monthlyReadEpoch=0;
const monthlyReadKey=(month,archive='')=>month+'|'+archive;
const monthlyWorkspaceEpoch=()=>typeof workspaceIdentityEpoch==='undefined'?0:workspaceIdentityEpoch;
function monthlyInvalidateSnapshot(month){
 for(const key of new Set([...monthlyReadCache.keys(),...monthlyReadRequests.keys()]))if(key.startsWith(month+'|')){
  const old=monthlyReadCache.get(key);if(old)old.readAt=0;monthlyReadRequests.delete(key);monthlyReadVersions.set(key,(monthlyReadVersions.get(key)||0)+1);
 }
}
function monthlyLoading(month,archive=''){
 return `<div class="toolbar"><div class="filters"><input id="monthly-month" type="month" value="${esc(month)}" max="${dateToday().slice(0,7)}" aria-label="复盘月份"></div></div><div class="panel empty" data-monthly-loading role="status">正在读取 ${esc(month)} ${archive?'指定版本的':'月度'}估值与资金流…</div>`;
}
function readMonthlySnapshot(month,archive,force=false){
 const key=monthlyReadKey(month,archive),cached=monthlyReadCache.get(key);
 if(!force&&cached&&Date.now()-cached.readAt<15000)return Promise.resolve(cached);
 if(monthlyReadRequests.has(key))return monthlyReadRequests.get(key);
 const epoch=monthlyReadEpoch,identity=monthlyWorkspaceEpoch(),version=monthlyReadVersions.get(key)||0,order=++monthlyReadOrder;
 const request=(async()=>{
  const [report,archives]=await Promise.all([api('/api/monthly?month='+encodeURIComponent(month)+(archive?'&archive_id='+encodeURIComponent(archive):'')),api('/api/monthly/archives')]);
  if(epoch!==monthlyReadEpoch||identity!==monthlyWorkspaceEpoch()||version!==(monthlyReadVersions.get(key)||0))return monthlyReadCache.get(key)||null;
  if(report?.month!==month||!Array.isArray(archives?.items))throw Error('返回的月度资料与所选月份不匹配');
  if(archive&&report.archive_id!==archive)throw Error('返回的月度资料与所选版本不匹配');
  const expected=archive&&archives.items.find(item=>item.id===archive&&item.month===month);
  if(expected&&report.version!=null&&String(expected.version)!==String(report.version))throw Error('返回的月度资料与所选版本不匹配');
  const old=monthlyReadCache.get(key),snapshot={report,archives,order,readAt:Date.now()};
  if(!old||order>=old.order){monthlyReadCache.delete(key);monthlyReadCache.set(key,snapshot);while(monthlyReadCache.size>18)monthlyReadCache.delete(monthlyReadCache.keys().next().value);}
  return monthlyReadCache.get(key);
 })();
 monthlyReadRequests.set(key,request);request.then(()=>{if(monthlyReadRequests.get(key)===request)monthlyReadRequests.delete(key);},()=>{if(monthlyReadRequests.get(key)===request)monthlyReadRequests.delete(key);});return request;
}
function renderMonthlySnapshot(snapshot,month,archive){
 const root=$('#page-monthly'),{report,archives}=snapshot;
    const versions=archives.items.filter(a=>a.month===month);
    const p=report;
    let markup=`<div class="toolbar"><div class="filters"><input id="monthly-month" type="month" value="${esc(month)}" max="${dateToday().slice(0,7)}" aria-label="复盘月份"><select id="monthly-version" aria-label="快照版本"><option value="">${month===dateToday().slice(0,7)?'截至当前 · 未冻结':'当月最后可用估值 · 未冻结'}</option>${versions.map(a=>`<option value="${a.id}" ${a.id===archive?'selected':''}>版本${a.version} · ${esc(a.snapshot_date)} · ${esc(a.source)}</option>`).join('')}</select></div>`;
    if(p.valuation_complete===false){
     markup+=`</div><div class="notice amber" data-monthly-pending role="status">${esc(p.reason)}。本月净资产和收益待估，暂不能冻结本月快照。
      <button type="button" class="button" data-monthly-retry>重新读取</button></div>`;
     updateViewHTML(root,markup);
     root.dataset.monthlyKey=monthlyReadKey(month,archive);root.dataset.monthlyReady='true';
     return;
    }
    markup+=`<div class="segmented"><button class="button" data-action="monthly-income">＋ 记录本月收入</button><button class="button primary" data-action="monthly-save">核对并保存正式节点 →</button></div></div><div class="notice ${p.verified?'':'amber'}">${p.version?`已冻结版本${p.version}，后续估值、流水变化不会覆盖本版本。`:'这是截至所示日期的动态复盘，保存快照后保留不可覆盖版本。'} ${p.incomplete?`起始参考为${esc(p.baseline_date)}，没有完整上月末基准，不视为完整自然月表现。`:''} ${p.month_end_missing?'未取得当月最后一天估值，保留实际日期，不伪造月末。':''}${p.rate_reasons?.length?`<p>${esc(p.rate_reasons.join('；'))}。</p>`:''}${!p.verified&&!archive?'<button type="button" class="text-button" data-go="ledger">核对收支与持仓校正 →</button>':''}</div><div class="cards"><article class="card hero"><div class="metric-label">${esc(p.month)} 期末可用估值</div><div class="metric" data-cny="${esc(p.end_total)}">${Number.isFinite(p.end_total)?'<em>¥</em>'+fmt(p.end_total):'—'}</div><div class="metric-note">估值日 ${esc(p.snapshot_date)} · 较基准 ${signMoney(p.delta)}</div></article><article class="card"><div class="metric-label">本月已录收入 / 入金</div><div class="metric" data-mask>${wan(p.income)}</div><div class="metric-note">不包含现金分红与内部转账<br>本月已录支出 ${money(p.expense)}</div></article><article class="card"><div class="metric-label">${p.verified?'投资损益':'待归因差额 · 按已录资金流'}</div><div class="metric ${profitClass(p.estimated_profit)}">${wan(p.estimated_profit)}</div><div class="metric-note">剔除净流入 ${money(p.external_net)}<br>剔除基准校正 ${money(p.adjustments)}</div></article><article class="card"><div class="metric-label">区间收益率</div><div class="metric ${profitClass(p.period_return)}">${p.period_return==null?'待核对':pct(p.period_return)}</div><div class="metric-note">${p.period_return!=null?'日期加权近似，按区间展示':'收益口径待核对，见上方说明'}<br>已录分红到账 ${money(p.received_dividends_cny)}</div></article></div>${returnAttributionMarkup(p.return_attribution)}<div class="grid equal"><article class="panel"><div class="panel-head"><div><h2>本月资产估值轨迹</h2><p>${p.snapshot_days}个有记录的日期 · 包含收入与支出影响，不是纯投资净值</p></div></div>${monthlyChart(p.series)}</article><article class="panel"><div class="panel-head"><div><h2>月度复盘摘要</h2><p>数据支持的事实与待核对项</p></div></div><ul class="description-list"><li>期末较参考基准${Number.isFinite(p.delta)?(p.delta>=0?'增加':'减少')+' '+money(Math.abs(p.delta)):'变动待核对'}。</li><li>已录外部净流入 ${money(p.external_net)}；持仓基准校正 ${money(p.adjustments)}。</li><li>剔除上述资金变化后，${p.verified?'账面损益':'待归因差额'} ${signMoney(p.estimated_profit)}。${p.verified?'':'收益资料待核对，按当前估值与流水展示。'}</li><li>每条估值保留其价格与汇率日期；未更新的账户余额仍可能滞后。</li><li>${p.incomplete?'缺少完整月初基准，暂不把本期结果外推为年化。':'已找到上月最后一天的基准。'}${p.dividend_fx_missing?'部分旧分红缺少当时汇率，未强行补算。':''}</li></ul><button class="button" data-action="monthly-allocate">用本月已录结余模拟配置 →</button><p class="help">仅使用已入账且已登记为现金的金额，不会把工资再次加到总资产。</p></article></div><article class="panel"><div class="panel-head"><div><h2>各类配置余额变化</h2><p>余额变化包含买卖与划转，不直接等同于各类投资回报。</p></div></div><div class="table-wrap"><table><thead><tr><th>类别</th><th class="numeric">参考基准余额</th><th class="numeric">期末余额</th><th class="numeric">余额变化</th></tr></thead><tbody>${p.category_changes.map(c=>`<tr><td>${esc(state.classifications[c.category]||c.category)}</td><td class="numeric">${money(c.start)}</td><td class="numeric">${money(c.end)}</td><td class="numeric ${profitClass(c.change)}">${signMoney(c.change)}</td></tr>`).join('')}</tbody></table></div></article><p class="section-note">每日自动估值用于跟踪变化，后台历史估值归档不代表你已核对。请在「本月资产更新」确认全部账户与收支后生成正式节点；每个版本保留实际日期，不覆盖历史。</p>`;
    for(const [id,status] of Object.entries(p.broker_status||{})){
     const live=!archive&&!p.version&&month===dateToday().slice(0,7);
     const name=p.end_details?.positions?.find(row=>row.account_id===id)?.account||
      (live&&state.accounts?.find(a=>a.id===id)?.name)||'关联账户';
     markup+=brokerReviewStatus(status,id,name,live);
    }
    if(p.confirmation?.payroll)markup+=collectionPayrollReceipt(p.confirmation.payroll);
    if(typeof reviewBlockers==='function'&&!archive)markup+=reviewBlockers(p);
    updateViewHTML(root,markup);
    root.dataset.monthlyKey=monthlyReadKey(month,archive);root.dataset.monthlyReady='true';
}
function prefetchMonthlyPage(month=selectedMonth||dateToday().slice(0,7),archive=selectedArchive){return readMonthlySnapshot(month,archive);}
async function monthlyPage(){
 selectedMonth ||= dateToday().slice(0,7);
 const month=selectedMonth,archive=selectedArchive,key=monthlyReadKey(month,archive),root=$('#page-monthly'),request=++monthlyViewRequest,epoch=monthlyReadEpoch,identity=monthlyWorkspaceEpoch(),version=monthlyReadVersions.get(key)||0,cached=monthlyReadCache.get(key);
 if(root.dataset.monthlyKey!==key||root.dataset.monthlyReady!=='true'||cached&&monthlyData!==cached.report){
  monthlyData=cached?.report||null;
  if(cached)renderMonthlySnapshot(cached,month,archive);
  else{updateViewHTML(root,monthlyLoading(month,archive));root.dataset.monthlyKey=key;delete root.dataset.monthlyReady;}
 }
 root.querySelector('[data-monthly-read-error]')?.remove();root.setAttribute('aria-busy','true');
 try{
  const snapshot=await readMonthlySnapshot(month,archive);
  if(epoch!==monthlyReadEpoch||identity!==monthlyWorkspaceEpoch()||request!==monthlyViewRequest||version!==(monthlyReadVersions.get(key)||0)||currentPage!=='monthly'||selectedMonth!==month||selectedArchive!==archive||!snapshot)return;
  monthlyData=snapshot.report;renderMonthlySnapshot(snapshot,month,archive);
 }catch(error){
  if(epoch!==monthlyReadEpoch||identity!==monthlyWorkspaceEpoch()||request!==monthlyViewRequest||version!==(monthlyReadVersions.get(key)||0)||currentPage!=='monthly'||selectedMonth!==month||selectedArchive!==archive)return;
  const loading=root.querySelector('[data-monthly-loading]');if(loading)loading.remove();
  root.insertAdjacentHTML('afterbegin',`<div class="notice amber" data-monthly-read-error role="status">${esc(error.message)}。${root.dataset.monthlyReady==='true'?'已保留当前月份的原有资料及日期。':'本月资料尚未取得，未使用其他月份数据代替。'} <button type="button" class="button" data-monthly-retry>重新读取</button></div>`);
 }finally{if(epoch===monthlyReadEpoch&&identity===monthlyWorkspaceEpoch()&&request===monthlyViewRequest)root.removeAttribute('aria-busy');}
}
window.addEventListener('workspace:records-changed',()=>{for(const month of new Set([...monthlyReadCache.keys(),...monthlyReadRequests.keys()].map(key=>key.slice(0,7))))monthlyInvalidateSnapshot(month);});
window.addEventListener('workspace:clear-private',()=>{monthlyReadEpoch++;monthlyViewRequest++;monthlyReadCache.clear();monthlyReadRequests.clear();monthlyReadVersions.clear();monthlyData=null;delete $('#page-monthly').dataset.monthlyReady;});

function monthlyChart(items){return lineChart(items,'所选期间净资产估值记录');}

document.addEventListener('change',e=>{if(e.target.id==='monthly-month'){selectedMonth=e.target.value;selectedArchive='';monthlyPage();}if(e.target.id==='monthly-version'){selectedArchive=e.target.value;monthlyPage();}});
document.addEventListener('click',async e=>{
  const b=e.target.closest('button');if(!b)return;
  try{
    if(b.hasAttribute('data-monthly-retry')){monthlyInvalidateSnapshot(selectedMonth);return withBusyButton(b,monthlyPage);}
    if(b.dataset.action==='monthly-save'){collectionMonth=dateToday().slice(0,7);collectionStep=0;changePage('collection');}
    if(b.dataset.action==='monthly-income'){openTransaction();field($('#transaction-form'),'kind').value='income';updateTransaction();}
    if(b.dataset.action==='monthly-allocate'){const cash=availableCashCNY(),net=Math.max(0,monthlyData.income-monthlyData.expense),budget=Math.min(cash,net);if(budget<=0)throw new Error('暂无已录结余现金，请先记录收入或核对账户现金');planDraft={budget:String(budget),funding_mode:'existing'};invalidatePlan();allocationView='plan';changePage('allocation');revealCard($('#exposure-plan-form'),$('#exposure-plan-form [name=funding_mode]'));}
  }catch(error){toast(error.message);}
});
