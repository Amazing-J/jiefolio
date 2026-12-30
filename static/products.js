'use strict';
let watchItems=[], activeProduct=null, watchFilter='',watchScope='active',productsRequest=0;
let watchItemsLoaded=false,watchItemsFetched=0,watchRead=null,watchReadRevision=0;
function readWatchItems(force=false){
  if(!force&&watchItemsLoaded&&Date.now()-watchItemsFetched<20000)return Promise.resolve(watchItems);
  const revision=watchReadRevision,epoch=workspaceIdentityEpoch;
  if(watchRead&&watchRead.revision===revision)return watchRead.promise;
  const promise=api('/api/watchlist').then(result=>{
    if(epoch!==workspaceIdentityEpoch||revision!==watchReadRevision)return null;
    watchItems=result.items||[];watchItemsLoaded=true;watchItemsFetched=Date.now();return watchItems;
  });
  const entry={revision,promise};watchRead=entry;
  promise.then(()=>{if(watchRead===entry)watchRead=null;},()=>{if(watchRead===entry)watchRead=null;});
  return promise;
}
function prefetchProductWorkspace(){
  const board=productDiscoveryKind==='fund'?loadFundDiscovery():typeof loadDividendDiscovery==='function'?loadDividendDiscovery():undefined;
  return Promise.allSettled([readWatchItems(),board]);
}
window.addEventListener('workspace:clear-private',()=>{watchReadRevision++;watchRead=null;watchItems=[];watchItemsLoaded=false;watchItemsFetched=0;activeProduct=null;productsRequest++;});
window.addEventListener('workspace:records-changed',()=>{watchReadRevision++;watchItemsFetched=0;});
const conditionNames={unknown:'数据待核验',unset:'未设置条件',reached:'已达自设条件',waiting:'继续观察'};
const optionalMoney=(v,c='')=>v==null?'—':`${fmt(v,4)} ${esc(c)}`;

document.addEventListener('DOMContentLoaded',()=>{
  document.body.insertAdjacentHTML('beforeend',`
  <dialog id="watch-dialog" class="modal large"><form id="watch-form"><div class="modal-head"><div><div class="eyebrow">RESEARCH BEFORE OWNERSHIP</div><h2>关注标的与目标条件</h2></div><button type="button" class="icon-button close" aria-label="关闭">×</button></div><input name="wid" type="hidden"><div class="notice">目标价用于分档观察，可逐档编辑和启用提醒。最低股息率使用过去12个月派息，不能保证未来重复。</div><div class="form-grid"><label>产品名称<input name="name" required maxlength="160" placeholder="填写你关注的股票或基金"></label><label>行情代码<input name="symbol" required placeholder="0941.HK / SCHD / VOO / 110011"></label><label>报价币种<select name="currency"><option>HKD</option><option>USD</option><option>CNY</option></select></label><label>数据源<select name="provider"><option value="yahoo">股票/ETF · Yahoo</option><option value="fund_nav">场外基金 · 正式净值</option></select></label><label>资产类别<select name="asset_class"><option value="equity">股票类</option><option value="short_bond">短债基金</option><option value="bond">其他债券</option><option value="money_market">货币基金</option></select></label><label>投资方式<select name="strategy"><option value="direct">个股</option><option value="index">指数投资</option><option value="active">主动管理</option><option value="other">其他</option></select></label><label>策略标签<select name="investment_style"><option value="dividend">红利 / 股息</option><option value="growth">成长</option><option value="value">价值</option><option value="core">宽基核心</option><option value="other">未标注</option></select></label><label>风险地区<select name="region"><option value="CN">中国</option><option value="US">美国</option><option value="GLOBAL">全球</option><option value="OTHER">待确认</option></select></label><div class="watch-target-editor full"><div class="panel-head"><strong>目标价</strong><button type="button" class="text-button" data-add-watch-target>＋ 增加一档</button></div><div id="watch-target-fields"></div><p class="help">勾选表示已核对该股票市场和报价币种，并启用提醒。任一已启用目标价触达且满足最低股息率时提醒；持续达标只提醒一次。</p></div><label>最低TTM股息率 %（选填）<input name="target_yield" type="number" step="any" min="0.000001" max="100" placeholder="例如5，表示5%"></label><label>同一发行人<input name="issuer" placeholder="用于合并不同市场的同一公司"></label><label>关注理由<input name="note" placeholder="分红稳定性、价格条件、风险等"></label></div><div class="form-error" role="alert"></div><div class="modal-actions"><button type="button" class="button close">取消</button><button type="submit" class="button primary">保存自选</button></div></form></dialog>
  <dialog id="product-dialog" class="modal product-modal"><div id="product-content"></div></dialog>
  <dialog id="watch-buy-dialog" class="modal"><form id="watch-buy-form"><div class="modal-head"><h2>记录已完成的买入</h2><button type="button" class="icon-button close" aria-label="关闭">×</button></div><input type="hidden" name="wid"><div class="notice">这里只记账，不会向券商下单。请填写实际成交价；使用账户现金，不把银行理财或股票市值当现金。</div><div id="buy-product-name" class="help"></div><div class="form-grid"><label class="span2">买入账户<select name="account_id" required></select></label><label>成交日期<input type="date" name="date" required></label><label>成交币种<input name="currency" readonly></label><label>实际买入数量<input name="quantity" type="number" min="0.00000001" step="any" required></label><label>实际成交价格<input name="price" type="number" min="0.00000001" step="any" required></label></div><p id="buy-cash-note" class="help"></p><div class="form-error" role="alert"></div><div class="modal-actions"><button type="button" class="button close">取消</button><button type="submit" class="button primary">确认买入记账</button></div></form></dialog>
  <dialog id="dividend-dialog" class="modal large"><form id="dividend-form"><div class="modal-head"><div><div class="eyebrow">DECLARED DIVIDEND</div><h2>登记 / 补充分红公告</h2></div><button type="button" class="icon-button close" aria-label="关闭">×</button></div><input name="event_id" type="hidden"><div class="notice">历史接口通常只有除息日，不代表实际派息日。请依据公司公告补充日程；未公告的未来金额不自动推算。</div><div class="form-grid"><label>证券代码<input name="symbol" required></label><label>每股派息币种<select name="currency"><option>HKD</option><option>USD</option><option>CNY</option></select></label><label>每股税前派息<input name="amount_per_share" type="number" min="0.000000001" step="any" required></label><label>分红类型<select name="event_kind"><option value="regular">普通股息</option><option value="special">特别股息</option><option value="unknown">未明确</option></select></label><label>除息日<input name="ex_date" type="date"></label><label>登记日<input name="record_date" type="date"></label><label>派息日<input name="pay_date" type="date"></label><label>公告来源链接<input name="source_url" type="url" placeholder="https://issuer.example.invalid/report"></label><label class="span2">备注<input name="note" maxlength="1000"></label></div><div class="checks"><label><input name="cancelled" type="checkbox">公告取消 / 不计作未来分红</label></div><div class="form-error" role="alert"></div><div class="modal-actions"><button type="button" class="button close">取消</button><button type="submit" class="button primary">保存公告</button></div></form></dialog>
  <dialog id="receipt-dialog" class="modal"><form id="receipt-form"><div class="modal-head"><h2>记录分红实际到账</h2><button type="button" class="icon-button close" aria-label="关闭">×</button></div><input name="event_id" type="hidden"><div class="notice amber">当前持仓数量不等于当时享有分红的股份。请根据券商分红单确认资格、数量和税费。保存后只增加一次现金，不再重复登记普通分红流水。</div><div class="form-grid"><label class="span2">收到分红的持仓<select name="position_id" required></select></label><label>实际享有分红的股份<input name="eligible_quantity" type="number" min="0.00000001" step="any" required placeholder="从券商分红单核对"></label><label>实际到账日<input name="received_date" type="date" required></label><label>预扣税（派息币种）<input name="tax" type="number" min="0" step="any" value="0" required></label><label>费用（派息币种）<input name="fees" type="number" min="0" step="any" value="0" required></label><label class="span2">到账日汇率（1派息币种折合CNY，选填）<input name="fx_rate" type="number" min="0.000001" step="any" placeholder="默认使用已保存汇率"></label></div><p id="receipt-calculation" class="help"></p><div class="checks"><label><input type="checkbox" name="eligibility_confirmed" required>已核对分红资格与实际股份，到账币种和公告相同</label></div><div class="form-error" role="alert"></div><div class="modal-actions"><button type="button" class="button close">取消</button><button type="submit" class="button primary">确认到账并记入现金</button></div></form></dialog>`);
});

async function productsPage(){
  const request=++productsRequest;
  // The workspace frame and any saved board are useful before personal rows arrive.
  updateViewHTML('#page-products',productWorkspaceMarkup()+'<div class="section-space">'+marketRadarMarkup()+'</div>');
  renderWatchRows();loadMarketRadar();
  if(productDiscoveryKind==='fund')loadFundDiscovery();
  else if(typeof loadDividendDiscovery==='function')loadDividendDiscovery();
  try {
    const result=await readWatchItems();
    if(!result||currentPage!=='products'||request!==productsRequest)return;
    updateViewHTML('#page-products',productWorkspaceMarkup()+'<div class="section-space">'+marketRadarMarkup()+'</div>');
    renderWatchRows();
  }catch(e){toast(e.message);}
}
function filteredWatchItems(){
  const query=watchFilter.toLowerCase();
  return watchItems.filter(w=>watchScope==='all'||(watchScope==='active'?w.active:!w.active)).filter(w=>!query||`${w.name} ${w.symbol}`.toLowerCase().includes(query));
}
function isBondWatch(w){return ['short_bond','bond','long_bond'].includes(w.asset_class);}
function watchActionsMarkup(w){return `<div class="row-actions wrap">${typeof stockAnalysisButtonMarkup==='function'?stockAnalysisButtonMarkup(w):''}<button class="text-button" data-watch-detail="${w.id}">档案</button><button class="text-button" data-watch-edit="${w.id}" ${w.active?'':'disabled title="归档自选仅供回看"'}>${isBondWatch(w)?'编辑':'条件'}</button>${w.active?`<button class="text-button" data-watch-buy="${w.id}">记录买入</button><button class="text-button remove action-danger" data-watch-archive="${w.id}">归档</button>`:''}</div>`;}
function isDiscoveryFundWatch(w){return w.provider==='fund_nav'&&w.currency==='CNY'&&/^\d{6}$/.test(String(w.symbol||''));}
function isOtherWorkspaceWatch(w){return !isDiscoveryFundWatch(w)&&(w.provider!=='yahoo'||isBondWatch(w));}
function otherWatchWorkspaceMarkup(){
 const rows=watchItems.filter(isOtherWorkspaceWatch);if(!rows.length)return '';
 return `<details class="panel section-space other-watch-workspace"><summary><strong>其他类型与历史观察</strong><span class="pill">${rows.filter(w=>w.active).length}项观察中</span></summary><p class="help">这些产品暂不适用股票或债基评分，保留原条件与档案。</p><div class="toolbar"><div class="filters"><input id="watch-search" placeholder="搜索其他产品" value="${esc(watchFilter)}" aria-label="搜索其他产品"><select id="watch-scope" aria-label="其他产品状态"><option value="active" ${watchScope==='active'?'selected':''}>观察中</option><option value="archived" ${watchScope==='archived'?'selected':''}>已归档</option><option value="all" ${watchScope==='all'?'selected':''}>全部</option></select></div></div><div class="table-wrap"><table><thead><tr><th>产品 / 状态</th><th class="numeric">最新可得价格</th><th>目标 / 条件</th><th>操作</th></tr></thead><tbody id="other-watch-body" data-live-retain></tbody></table></div></details>`;
}
function renderWatchRows(){
 const rows=filteredWatchItems().filter(isOtherWorkspaceWatch);
 updateViewHTML('#other-watch-body',rows.map(w=>`<tr data-live-key="${esc(w.id)}" class="${w.active?'':'archived-row'}"><td><strong>${esc(w.identity?.display_name||w.name)}</strong><span class="asset-code">${esc(w.symbol||'手工产品')} · ${esc(w.currency)}${w.active?'':' · 已归档'}</span></td><td class="numeric">${optionalMoney(w.profile?.price,w.currency)}<span class="asset-code">${esc(w.profile?.quote_date||'待更新')}</span></td><td>${watchTargetsMarkup(w)}<span class="asset-code">${esc(conditionNames[w.condition]||'数据待核验')}${w.target_yield!=null?' · 最低TTM '+fmt(w.target_yield,2)+'%':''}</span></td><td>${watchActionsMarkup(w)}</td></tr>`).join('')||'<tr><td colspan="4" class="empty">暂无符合条件的其他自选。</td></tr>');
}

function watchTargetsMarkup(w){
 const levels=w.target_prices?.length?w.target_prices:(w.target_price==null?[]:[{price:w.target_price,confirmed:true}]);
 return levels.map((x,i)=>`<span class="asset-code watch-target">目标价${i+1} <strong>${fmt(x.price,2)}</strong> ${x.confirmed?esc(w.currency):'<span class="amber">待核对市场/币种</span>'}</span>`).join('')||'—';
}
function watchTargetField(x={}){
 const i=$$('#watch-target-fields .watch-target-row').length+1;
 return `<div class="watch-target-row"><label>目标价${i}<input type="number" step="any" min="0.00000001" data-target-price value="${x.price??''}" placeholder="选填"></label><label class="target-enable"><input type="checkbox" data-target-confirmed ${x.confirmed?'checked':''}>启用提醒</label></div>`;
}
function openWatch(existing){
  const f=$('#watch-form');f.reset();$('.form-error',f).textContent='';
  $('#watch-community-draft',f)?.remove();
  if(existing){for(const [k,v] of Object.entries(existing)){const el=field(f,k);if(el)el.value=v??'';}field(f,'wid').value=existing.id||'';}
  const levels=existing?.target_prices?.length?existing.target_prices:(existing?.target_price==null?[]:[{price:existing.target_price,confirmed:true}]);
  $('#watch-target-fields').innerHTML='';for(let i=0;i<Math.max(3,levels.length);i++)$('#watch-target-fields').insertAdjacentHTML('beforeend',watchTargetField(levels[i]));
  updateWatchKind();$('#watch-dialog').showModal();
}
let productRequest=0,productTrigger=null,releaseProduct;
function endProductLoad(){
 releaseProduct?.();releaseProduct=null;
 productTrigger=null;
 $('#product-read-status')?.remove();
 $('#product-content')?.removeAttribute('aria-busy');
}
function cancelProduct(){
 ++productRequest;endProductLoad();activeProduct=null;
 const dialog=$('#product-dialog');
 if(dialog?.open)dialog.close();
}
window.addEventListener('workspace:navigate',cancelProduct);
window.addEventListener('workspace:clear-private',cancelProduct);
document.addEventListener('close',e=>{
 if(e.target.id==='product-dialog'&&!e.target.open&&!productTrigger)cancelProduct();
 if(e.target.id==='stock-analysis-dialog'&&!e.target.open&&productTrigger&&e.target.contains(productTrigger))cancelProduct();
},true);
document.addEventListener('keydown',e=>{
 if(e.key==='Escape'&&productTrigger&&!$('#product-dialog').open)cancelProduct();
});
async function showProduct(source,id,trigger=null){
 const dialog=$('#product-dialog'),wasOpen=dialog.open;
 const seq=++productRequest,identity=workspaceIdentityEpoch,route=navigationRevision,revision=recordRevision;
 const match=()=>seq===productRequest&&identity===workspaceIdentityEpoch&&route===navigationRevision&&revision===recordRevision&&(!wasOpen||dialog.open);
 const position=source==='position'?state.positions.find(p=>p.id===id):null;
 const item=position||watchItems.find(w=>w.id===id);
 endProductLoad();
 if(trigger&&!wasOpen){
  productTrigger=trigger;releaseProduct=busyControl(trigger);
  const status=document.createElement('span');status.id='product-read-status';status.setAttribute('role','status');
  status.textContent='正在读取'+(item?.name||'产品')+'档案…';trigger.after(status);
 }
 dialog.setAttribute('aria-labelledby','product-title');
 if(wasOpen){
  const root=$('#product-content');
  if(activeProduct&&(activeProduct.source!==source||activeProduct.id!==id))root.replaceChildren();
  activeProduct=null;
  root.setAttribute('aria-busy','true');
  for(const button of $$('button:not(.close)',root))button.disabled=true;
  if(!$('.close',root))root.insertAdjacentHTML('afterbegin','<button type="button" class="button close">关闭</button>');
  root.insertAdjacentHTML('afterbegin','<p id="product-read-status" role="status">正在重新读取档案…</p>');
 }
 let product;
 try{
  if(position?.is_snapshot){
   if(!match())return;
   $('#product-content').innerHTML=`<div class="modal-head"><h2 id="product-title">${esc(position.name)}</h2><button type="button" class="button close">关闭</button></div>${holdingFacts(position)}`;
   if(!dialog.open)dialog.showModal();return;
  }
  product=await api(`/api/product?source=${encodeURIComponent(source)}&id=${encodeURIComponent(id)}`);
  if(!match()){
   if(seq===productRequest&&wasOpen&&dialog.open)dialog.close();
   return;
  }
  const returnedId=source==='position'?product.position_id||product.id:product.watch_id||product.id;
  if(!returnedId||String(returnedId)!==String(id))throw Error('返回的档案与所选产品不匹配，请重新读取。');
 }catch(error){
  if(identity!==workspaceIdentityEpoch)throw error;
  if(!match()){
   if(seq===productRequest&&wasOpen&&dialog.open)dialog.close();
   return;
  }
  if(wasOpen)dialog.close();
  throw error;
 }finally{if(seq===productRequest)endProductLoad();}
 activeProduct={source,id,data:product};const d=product,p=d.profile;
  $('#product-content').innerHTML=`<div class="modal-head"><div><div class="eyebrow">PRODUCT INTELLIGENCE / ${esc(d.symbol||'手工产品')}</div><div class="asset-cell product-heading">${assetAvatar(d)}<h2 id="product-title" title="${esc(d.identity?.full_name||d.name)}">${esc(d.identity?.display_name||d.name)}</h2></div><div class="help">${esc(state.investment_styles[d.investment_style]||'未标注')} · ${esc(d.currency)} · ${esc(p.quote_date||d.quote_date||'价格待取得')}</div></div><button class="icon-button close" type="button" aria-label="关闭">×</button></div>${p.error||p.history_error?`<div class="notice amber">${esc(p.error||p.history_error)}。保留已有数据，未知值不当作0。</div>`:''}${p.split_warning?'<div class="notice amber">过去一年含拆股记录，股息口径待核对，暂不计算TTM股息率。</div>':''}<div class="product-metrics"><div><span>最新可得价格 / 净值</span><strong>${optionalMoney(p.price??d.price,d.currency)}</strong></div><div><span>税前TTM股息率</span><strong>${d.ttm_yield==null?'—':pct(d.ttm_yield)}</strong></div><div><span>目标价</span><div>${watchTargetsMarkup(d)}</div></div><div><span>今年已记录分红到账</span><strong>${money(d.received_this_year_cny)}</strong></div></div><div class="grid equal"><div class="subpanel"><h3>派息与价格观察</h3><div class="mini-row"><span>过去12个月每股现金派息</span><strong>${optionalMoney(p.ttm_dividend,d.currency)}</strong></div><div class="mini-row"><span>按当前持股数量的TTM现金情景</span><strong>${optionalMoney(d.ttm_cash_scenario,d.currency)}</strong></div><div class="mini-row"><span>按现仓成本折算TTM股息率</span><strong>${d.all_employer_grants?'无个人买入成本，不适用':d.yield_on_current_cost==null?'成本/历史待补':pct(d.yield_on_current_cost)}</strong></div><div class="mini-row"><span>近30日未复权价格变化</span><strong class="${profitClass(p.price_change_30d)}">${p.price_change_30d==null?'—':pct(p.price_change_30d)}</strong></div><p class="help">情景按当前股数套用过去派息，不是已确认应收或未来预测。股息数据基准 ${esc(p.ttm_as_of||'未知')}；${esc(p.source||'该类型暂未自动取得派息历史')}。</p></div><div class="subpanel"><h3>我持有的这项产品</h3>${d.positions.map(pos=>`<div class="mini-row"><span>${esc(pos.account)}<small class="asset-code">${fmt(pos.quantity,4)} 份/股</small></span><strong>${money(pos.base_value,pos)}</strong></div>`).join('')||'<div class="empty">仅自选，尚未持有</div>'}<p class="help">股数可跨账户汇总，分红资格仍需逐笔核对。净值变化、价差收益与现金派息分开管理。</p><button class="button" data-action="new-dividend">＋ 登记已公告分红</button>${d.id&&watchItems.some(w=>w.id===d.id)?` <button class="button primary" data-watch-buy="${esc(d.id)}">记录买入</button>`:''}</div></div><div class="panel-head"><div><h3>分红日程与历史</h3><p>未公告的未来日期保持未知；历史除息日不冒充派息日。</p></div></div><div class="table-wrap"><table><thead><tr><th>除息日</th><th>登记日</th><th>派息日</th><th class="numeric">每股税前派息</th><th>来源 / 类型</th><th>操作</th></tr></thead><tbody>${d.events.map(e=>`<tr class="${e.cancelled?'archived-row':''}"><td>${esc(e.ex_date||'待公告')}</td><td>${esc(e.record_date||'待核对')}</td><td>${esc(e.pay_date||'待公告')}</td><td class="numeric">${fmt(e.amount_per_share,4)} ${esc(e.currency)}</td><td>${esc(e.source)}<span class="asset-code">${e.cancelled?'已取消':({regular:'普通股息',special:'特别股息',unknown:'类型未明确'})[e.event_kind]}${e.source_url?` · <a href="${esc(e.source_url)}" target="_blank" rel="noopener noreferrer">公告</a>`:''}</span></td><td><button class="text-button" data-event-edit="${e.id}">补充 / 核对</button>${!e.cancelled&&d.positions.length?` <button class="text-button" data-receive="${e.id}">记录到账</button>`:''}</td></tr>`).join('')||'<tr><td colspan="6" class="empty">尚未取得分红记录。可先刷新产品数据，或登记公司已公告的日程。</td></tr>'}</tbody></table></div><h3 class="section-space">实际分红到账明细</h3><div class="table-wrap"><table><thead><tr><th>到账日 / 账户</th><th class="numeric">实际享有股份</th><th class="numeric">税前</th><th class="numeric">税 / 费</th><th class="numeric">实际净额</th></tr></thead><tbody>${d.receipts.map(r=>`<tr><td>${esc(r.received_date)}<span class="asset-code">${esc(r.account)}</span></td><td class="numeric">${fmt(r.eligible_quantity,4)}</td><td class="numeric">${fmt(r.gross,4)}</td><td class="numeric">${fmt(r.tax,4)} / ${fmt(r.fees,4)}</td><td class="numeric">${fmt(r.net,4)} ${esc(r.currency)}</td></tr>`).join('')||'<tr><td colspan="5" class="empty">暂无已核对的到账记录。行情中的历史派息不会自动增加你的现金。</td></tr>'}</tbody></table></div>`;

  const header=$('#product-content .modal-head');
  if(position)header.insertAdjacentHTML('afterend',holdingFacts(position));
  if(typeof stockAnalysisButtonMarkup==='function'&&!$('#stock-analysis-dialog')?.open&&!$('#product-content [data-stock-analysis]')){
   header.insertAdjacentHTML('afterend',stockAnalysisButtonMarkup(item||d));
  }
  if(isBondWatch(d))decorateBondProduct(d);
  const holdingPanel=$$('.subpanel',$('#product-content'))[1];
  if(d.positions.length){holdingPanel.insertAdjacentHTML('beforeend',`<h3 class="section-space">现仓价差表现</h3>${d.positions.map(pos=>`<div class="mini-row"><span>${esc(pos.account)}<small class="asset-code">剩余持仓总成本${pos.cost_basis_is_estimate?'（估算）':''} ${optionalMoney(pos.cost_basis,d.currency)}</small></span><strong class="${profitClass(pos.cost_profit)}">${pos.missing_price?'缺少有效报价，待估值':pos.employer_grant?'公司股票激励，不按零成本计算收益率':pos.price_return==null?'成本待补':pct(pos.price_return)}</strong></div>`).join('')}<p class="help">仅当前持仓市值相对剩余成本的变化，不含已卖出部分和现金派息，不作年化。</p>`);}
  if(d.watch_id&&!holdingPanel.querySelector('[data-watch-buy]'))holdingPanel.insertAdjacentHTML('beforeend',`<button class="button" data-watch-buy="${esc(d.watch_id)}">记录买入</button>`);
  if(!d.watch_id&&d.symbol&&d.provider!=='manual')holdingPanel.insertAdjacentHTML('beforeend','<button class="button" data-action="detail-follow">加入自选 / 设置条件</button>');
  if(d.yearly_receipts.length)$('#product-content').insertAdjacentHTML('beforeend',`<h3 class="section-space">按年汇总 · 已记录现金派息</h3>${d.yearly_receipts.map(y=>`<div class="mini-row"><span>${esc(y.year)} 年<small class="asset-code">按每笔到账时记录汇率折算；不是全年完整收益率</small></span><strong>净到账 ${money(y.net_cny)}<small class="asset-code">税费 ${money(y.tax_and_fees_cny)}</small></strong></div>`).join('')}`);
  if(typeof decorateProductProfile==='function')decorateProductProfile(p);
  if(!dialog.open)dialog.showModal();
}
function openWatchBuy(w){
  const f=$('#watch-buy-form');f.reset();$('.form-error',f).textContent='';submittedBodies.delete(f);f.dataset.requestId=newRequestId();field(f,'wid').value=w.id;field(f,'currency').value=w.currency;field(f,'price').value=w.profile?.price||'';field(f,'date').value=dateToday();field(f,'date').max=dateToday();fillAccountSelect(field(f,'account_id'));$('#buy-product-name').textContent=`${w.name} · ${w.symbol} · 此价格仅供参考，必须按实际成交填写`;
  updateBuyCash();$('#watch-buy-dialog').showModal();
}
function updateBuyCash(){const f=$('#watch-buy-form');
 cashChoice(f,'cash_position_id',field(f,'account_id').value,field(f,'currency').value,true);
 const sum=state.positions.filter(p=>p.account_id===field(f,'account_id').value&&p.currency===field(f,'currency').value&&p.asset_class==='cash').reduce((a,p)=>a+p.native_value,0);$('#buy-cash-note').textContent=`该账户已登记现金：${fmt(sum)} ${field(f,'currency').value}。不足时请先记录入金/转账或从账户快照拆出实际现金。`;}
function openDividend(event){
  const f=$('#dividend-form');f.reset();$('.form-error',f).textContent='';
  const p=activeProduct.data;field(f,'symbol').value=p.symbol;field(f,'currency').value=p.currency;
  if(event){for(const[k,v]of Object.entries(event)){const el=field(f,k);if(el){if(el.type==='checkbox')el.checked=Boolean(v);else el.value=v??'';}}field(f,'event_id').value=event.id;}
  $('#dividend-dialog').showModal();
}
function openReceipt(event){
  const f=$('#receipt-form');f.reset();$('.form-error',f).textContent='';field(f,'event_id').value=event.id;field(f,'received_date').value=dateToday();field(f,'received_date').max=dateToday();field(f,'position_id').innerHTML=activeProduct.data.positions.map(p=>`<option value="${p.id}">${esc(p.account)} · 当前${fmt(p.quantity,4)}股（资格另核对）</option>`).join('');$('#receipt-dialog').showModal();updateReceiptEstimate();
}
function updateReceiptEstimate(){const f=$('#receipt-form'),event=activeProduct?.data.events.find(e=>e.id===field(f,'event_id').value);if(!event)return;
 const position=state.positions.find(p=>p.id===field(f,'position_id').value);
 cashChoice(f,'cash_position_id',position?.account_id,event.currency,true);
 const rate=field(f,'fx_rate');
 if(rate){rate.disabled=event.currency==='CNY';if(rate.disabled)rate.value='';}
 const gross=Number(field(f,'eligible_quantity').value||0)*event.amount_per_share,net=gross-Number(field(f,'tax').value||0)-Number(field(f,'fees').value||0);$('#receipt-calculation').textContent=`每股 ${fmt(event.amount_per_share,4)} ${event.currency} × 确认股份，税前 ${fmt(gross,4)}，扣税费后 ${fmt(net,4)} ${event.currency}。若券商已换汇为其他币种，先核对换汇账单，不直接用本表代替。`;}
function decorateHoldingProducts(){
  const positions=new Map(state.positions.map(p=>[String(p.id),p]));
  $$('#holding-body .row-actions').forEach(actions=>{const id=$('[data-remove]',actions)?.dataset.remove,p=positions.get(id);if(!p||p.is_snapshot||actions.querySelector('[data-position-detail]'))return;actions.insertAdjacentHTML('afterbegin',`<button class="text-button" data-position-detail="${id}">档案</button>`);});
  if(typeof decorateStockAnalysisEntries==='function')decorateStockAnalysisEntries(positions);
}

function marketContextMarkup(context){
  if(!context)return '';
  return `<div class="section-space"><h3>结合自选与现仓观察</h3><p class="help">股票类分配中，红利策略可模拟补足 ${money(context.dividend_budget)}。${context.dividend_target_confirmed?'红利目标已确认。':'红利目标尚未确认。'}</p>${context.candidates.map(c=>`<div class="mini-row"><div><strong>${esc(c.name)}</strong><span class="asset-code">${esc(c.symbol)} · ${esc(c.quote_date||'未取得价格')} · ${conditionNames[c.condition]}</span></div><div class="numeric">${optionalMoney(c.price,c.currency)}<span class="asset-code">TTM ${c.ttm_yield==null?'待核验':pct(c.ttm_yield)}</span></div></div>`).join('')||'<p class="help">暂无符合该策略的自选。先添加观察产品并设定条件。</p>'}<p class="help">${esc(context.note)}</p></div>`;
}
function decorateProductFeatures(){
  if(!state)return;
  $$('select[name=provider] option[value=yahoo]').forEach(option=>option.textContent='股票/ETF · '+({futu:'富途行情',yahoo:'Yahoo行情',hithink:'同花顺金融数据',schwab:'嘉信行情',tushare:'Tushare行情',ifind:'iFinD行情'})[state.settings.stock_source||'yahoo']);
  // Holding rows and their actions were reconciled together by updateHoldingBody().
  if(currentPage==='allocation'&&valuationMissing())return;
  if(currentPage==='allocation'){
    if(!state.allocation_recommendation&&!$('#dividend-target-form')){$('#page-allocation').insertAdjacentHTML('beforeend',`<article class="panel section-space"><div class="panel-head"><div><h2>红利策略仓位</h2><p>属于股票类的子集，以全部配置资产为分母，不另加一次资产。</p></div><span class="pill">当前 ${pct(state.dividend_sleeve.weight)}</span></div><form id="dividend-target-form"><div class="plan-input"><label>希望红利股票 / ETF占配置资产多少 %<input name="percent" type="number" min="0" max="100" step="0.1" value="${state.dividend_sleeve.target_percent}" required></label><button class="button primary" type="submit">保存红利目标</button></div><div class="checks"><label><input name="confirmed" type="checkbox" ${state.dividend_sleeve.confirmed?'checked':''}>我确认这个策略目标</label></div><div class="form-error" role="alert"></div></form><p class="help">在具体持仓的「策略标签」选红利/股息后才计入。短债或货币基金的利息不归为红利股票，红利目标不能超过股票类总目标。</p></article>`);}
  }
  if(currentPage==='allocation'&&typeof decorateDividendDiscoveryEntrypoints==='function')decorateDividendDiscoveryEntrypoints();
}

document.addEventListener('click',async event=>{
  const b=event.target.closest('button');if(!b||b.getAttribute('aria-busy')==='true')return;
  try{
    if(b.hasAttribute('data-add-watch-target')){if($$('#watch-target-fields .watch-target-row').length>=12)return toast('最多12档目标价');$('#watch-target-fields').insertAdjacentHTML('beforeend',watchTargetField());return;}
    if(b.dataset.action==='add-watch')return openWatch();
    if(b.dataset.action==='product-sync')return withBusyButton(b,async()=>{await api('/api/sync',{});toast('正在更新价格与历史派息；未公告的未来分红不会猜测');return refresh();});
    if(b.dataset.watchDetail)return await showProduct('watch',b.dataset.watchDetail,b);
    if(b.dataset.positionDetail||b.dataset.holdingOpen)return await showProduct('position',b.dataset.positionDetail||b.dataset.holdingOpen,b);
    if(b.dataset.watchEdit)return openWatch(watchItems.find(w=>w.id===b.dataset.watchEdit));
    if(b.dataset.watchBuy){let w=watchItems.find(w=>w.id===b.dataset.watchBuy);if(!w)return withBusyButton(b,async()=>{watchItems=(await api('/api/watchlist')).items;w=watchItems.find(w=>w.id===b.dataset.watchBuy);if(!w)throw Error('自选资料已变化，请重新读取');openWatchBuy(w);});return openWatchBuy(w);}
    if(b.dataset.watchArchive)return withBusyButton(b,async()=>{await api('/api/watchlist/'+b.dataset.watchArchive,{action:'archive'});await finishWrite(null,'自选已归档');});
    if(b.dataset.follow){const p=state.positions.find(p=>p.id===b.dataset.follow);openWatch({...p,id:'',symbol:p.quote_symbol||p.symbol});return;}
    if(b.dataset.action==='new-dividend')return openDividend();
    if(b.dataset.action==='detail-follow')return openWatch({...activeProduct.data,id:'',symbol:activeProduct.data.symbol});
    if(b.dataset.eventEdit)return openDividend(activeProduct.data.events.find(e=>e.id===b.dataset.eventEdit));
    if(b.dataset.receive)return openReceipt(activeProduct.data.events.find(e=>e.id===b.dataset.receive));
  }catch(e){toast(e.message);}
});
document.addEventListener('input',e=>{if(e.target.id==='watch-search'){watchFilter=e.target.value;renderWatchRows();}if(e.target.closest('#receipt-form'))updateReceiptEstimate();});
document.addEventListener('change',e=>{if(e.target.matches('#watch-form [name=asset_class]'))updateWatchKind();if(e.target.id==='watch-scope'){watchScope=e.target.value;renderWatchRows();}if(e.target.closest('#watch-buy-form'))updateBuyCash();});
document.addEventListener('submit',e=>{
  const f=e.target,id=f.getAttribute('id');
  if(!['watch-form','watch-buy-form','dividend-form','receipt-form','dividend-target-form'].includes(id))return;e.preventDefault();
  return submit(f,async()=>{
    const data=formData(f),parent=activeProduct;
    const reloadParent=async()=>{
     if(parent&&parent===activeProduct&&$('#product-dialog').open)await showProduct(parent.source,parent.id);
    };
    if(id==='watch-form'){data.target_prices=$$('#watch-target-fields .watch-target-row').filter(row=>$('[data-target-price]',row).value!=='').map(row=>({price:Number($('[data-target-price]',row).value),confirmed:$('[data-target-confirmed]',row).checked}));await api(data.wid?'/api/watchlist/'+data.wid:'/api/watchlist',data);$('#watch-dialog').close();await refresh();toast('自选已保存，研究资料由后台定时更新');}
    if(id==='watch-buy-form'){const result=await api('/api/watchlist/'+data.wid+'/buy',{...data,request_id:identifySubmission(f,data)});$('#watch-buy-dialog').close();await finishWrite(result,'已将实际买入记入持仓，未向券商下单');await reloadParent();}
    if(id==='dividend-form'){await api('/api/dividends',{...data,id:data.event_id||undefined});$('#dividend-dialog').close();await reloadParent();toast('已保存公告，尚未增加账户现金');}
    if(id==='receipt-form'){const result=await api('/api/dividends/receive',data);$('#receipt-dialog').close();await finishWrite(result,'分红已记入现金及流水，不属于外部工资收入');await reloadParent();}
    if(id==='dividend-target-form'){await api('/api/settings',{dividend_target_percent:data.percent,dividend_target_confirmed:data.confirmed});await refresh();toast('红利策略目标已保存');}
  });
});
