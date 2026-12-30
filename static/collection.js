'use strict';
let collectionMonth='',collectionData=null,collectionStep=0,collectionRefreshing=false;const collectionQuickDrafts={},collectionNoteDrafts={},collectionPayrollDrafts={},collectionMethodDrafts={};
const collectionWrites=new Set();
function collectionFeedback(message,error=false,anchor=null){
 const root=$('#page-collection');
 root.querySelector('[data-collection-feedback]')?.remove();
 const box=document.createElement('div');
 box.dataset.collectionFeedback='';box.className='form-feedback '+(error?'status-error':'status-ok');
 box.setAttribute('role',error?'alert':'status');box.textContent=message;
 if(anchor?.isConnected&&root.contains(anchor))anchor.after(box);else root.prepend(box);
}
const collectionReadCache=new Map(),collectionReadRequests=new Map(),collectionReadVersions=new Map();
let collectionViewRequest=0,collectionReadOrder=0,collectionReadEpoch=0;
const collectionWorkspaceEpoch=()=>typeof workspaceIdentityEpoch==='undefined'?0:workspaceIdentityEpoch;
function collectionInvalidateSnapshot(month){
 const old=collectionReadCache.get(month);if(old)old.readAt=0;
 collectionReadVersions.set(month,(collectionReadVersions.get(month)||0)+1);collectionReadRequests.delete(month);
}
function collectionRememberWrite(data,month,epoch,identity){
 if(epoch!==collectionReadEpoch||identity!==collectionWorkspaceEpoch())return;
 collectionInvalidateSnapshot(month);
 if(data?.month===month&&Array.isArray(data.accounts)){
  collectionReadCache.delete(month);collectionReadCache.set(month,{data,order:++collectionReadOrder,readAt:Date.now()});
  while(collectionReadCache.size>12)collectionReadCache.delete(collectionReadCache.keys().next().value);
  if(collectionMonth===month)collectionData=data;
 }
 if(typeof monthlyInvalidateSnapshot==='function')monthlyInvalidateSnapshot(month);
}
function readCollectionSnapshot(month,force=false){
 const cached=collectionReadCache.get(month);if(!force&&cached&&Date.now()-cached.readAt<15000)return Promise.resolve(cached);
 if(collectionReadRequests.has(month))return collectionReadRequests.get(month);
 const epoch=collectionReadEpoch,identity=collectionWorkspaceEpoch(),version=collectionReadVersions.get(month)||0,order=++collectionReadOrder;
 const request=(async()=>{
  const data=await api('/api/collection?month='+encodeURIComponent(month));
  if(epoch!==collectionReadEpoch||identity!==collectionWorkspaceEpoch()||version!==(collectionReadVersions.get(month)||0))return collectionReadCache.get(month)||null;
  if(data?.month!==month||!Array.isArray(data.accounts))throw Error('返回的资产清单与所选月份不匹配');
  const old=collectionReadCache.get(month),snapshot={data,order,readAt:Date.now()};
  if(!old||order>=old.order){collectionReadCache.delete(month);collectionReadCache.set(month,snapshot);while(collectionReadCache.size>12)collectionReadCache.delete(collectionReadCache.keys().next().value);}
  return collectionReadCache.get(month);
 })();
 collectionReadRequests.set(month,request);request.then(()=>{if(collectionReadRequests.get(month)===request)collectionReadRequests.delete(month);},()=>{if(collectionReadRequests.get(month)===request)collectionReadRequests.delete(month);});return request;
}
function prefetchCollectionPage(month=collectionMonth||dateToday().slice(0,7)){return readCollectionSnapshot(month);}
function collectionLoading(month){
 return `<div class="toolbar"><div class="filters"><input id="collection-month" type="month" value="${esc(month)}" max="${dateToday().slice(0,7)}" aria-label="更新月份"></div></div><div class="panel empty" data-collection-loading role="status">正在读取 ${esc(month)} 资产清单…</div>`;
}

function collectionAmount(p){
 if(p.amount_only||p.is_snapshot||['cash','restricted','liability'].includes(p.asset_class))return `${fmt(p.native_value)} ${esc(p.currency)}`;
 const units=p.provider==='fund_nav'||['money_market','short_bond','bond','multi_asset'].includes(p.asset_class)?'份':'股';
 return `${fmt(p.quantity,4)} ${units}`;
}
function collectionPositionActions(p,editable){
 if(!editable)return '';
 const edit=`<button class="text-button" data-edit="${esc(p.id)}">${p.account_sync_provider?'编辑备注':p.amount_only?'更新金额':'修改持仓'}</button>`;
 const close=p.can_close?` <button type="button" class="text-button action-danger" data-collection-close="${esc(p.id)}" aria-label="标记清仓：${esc(productName(p))}">标记清仓</button>`:'';
 return edit+close;
}
function collectionRemovedPosition(p){
 const closed=Boolean(p.closed_at);
 const previous=closed?p.previous:p;
 return `<tr><td>${esc(productName(p))} <span class="pill ${closed?'':'amber'}">${closed?'已清仓':'已移出，需核对'}</span></td><td class="numeric">${previous?collectionAmount(previous):'—'}</td><td class="numeric">0</td><td>${closed?'成交与现金按账单核对':'确认是否已清仓或转出'}</td></tr>`;
}
function brokerNeedsReview(status){
 return Boolean(status&&(status.error||status.outcome!=='verified'));
}
function collectionAccountBalance(a){
 return !a.positions.length&&brokerNeedsReview(a.broker_status)?'余额待核对':
  a.value==null&&a.positions.some(p=>p.missing_price)?'待估值':
  a.value==null&&a.positions.some(p=>p.missing_fx)?'待补汇率':money(a.value);
}
function collectionPreviousBalance(a,current){
 const card=current!==undefined;
 let previous;
 if(a.previous_value!=null)previous=(card?'上期 ':'')+money(a.previous_value);
 else if(a.previous_value_status==='unverified')previous='上期余额待核对';
 else if(a.previous_value_status==='incomplete')previous='上期估值不完整';
 else if(a.previous_value_status==='absent')previous='上期无此账户';
 else return card?'首次录入':'—';
 return card?`${previous} → 本期 ${current}`:previous;
}
function brokerReviewStatus(status,id,name='',live=false){
 if(!status)return '';
 const failed=brokerNeedsReview(status);
 const label=({verified:'托管持仓已核验',missing:'账户未返回',failed:'读取失败',unverified:'未核验',requested:'等待本次回报',superseded:'已被新数据取代'})[status.outcome]||'待核对';
 const provider=({futu:'富途',tos:'嘉信 Mac',schwab:'嘉信 API',snaptrade:'嘉信 · SnapTrade',ths_ledger:'同花顺'})[status.provider]||'账户同步';
 const times=[];
 // The server normalizes both clocks to Beijing time. An older mobile
 // upload is not by itself a failure, including on non-trading days.
 const clock=value=>value.slice(0,19).replace('T',' ');
 if(status.uploaded_at)times.push('手机上传 '+clock(status.uploaded_at));
 if(status.positions_as_of)times.push('持仓来源 '+clock(status.positions_as_of));
 if(status.balances_as_of)times.push('余额来源 '+clock(status.balances_as_of));
 if(status.read_at)times.push((status.provider==='tos'?'Mac 读取 ':'服务端读取 ')+clock(status.read_at));
 const hint=status.provider==='ths_ledger'&&status.uploaded_at?'请核对上传后的交易和转账。':'';
 const action=live&&failed?`<button type="button" class="text-button" data-go="connections" data-link-account="${esc(id)}">核对关联账户</button>`:'';
 return `<p class="${!failed?'status-ok':status.outcome==='requested'?'status-warning':'status-error'}" data-broker-review="${esc(id)}">${esc([name,provider,label].filter(Boolean).join(' · '))}${failed?'。'+esc(status.error||'本次未取得有效数据')+'。请按账单核对，不能据此推断余额。':''} ${action}${times.length?`<small class="asset-code">已接管快照（北京时间） · ${esc(times.join(' · '))}。${hint}</small>`:''}</p>`;
}
function precheckHint(a){
 const ages=a.precheck_ages_seconds||{};
 const age=seconds=>Number.isFinite(seconds)?`（距今 ${Math.ceil(seconds/3600)} 小时）`:'';
 const reasons={
  upload_stale:`手机上传已超过 72 小时${age(ages.uploaded_at)}，请重新上传账本并同步。`,
  snapshot_stale:`已接管快照超出 72 小时预选范围${age(Math.max(...Object.values(ages)))}，请重新同步。`,
  mixed_manual:'自动同步只覆盖部分持仓，请核对标为“手动核对”的余额，再确认整个账户。',
  missing_valuation:'请先补齐估值。',incomplete_coverage:'部分持仓未通过自动核验，请逐项核对。',
  removed:'本期有移出记录，请核对变动。',changed:'持仓或核验状态已变化，请重新确认。',
  manual_review:'已撤回自动预选，请手动核对。'
 };
 const checked=a.last_verified_at?'最近成功核验（北京时间） '+a.last_verified_at.slice(0,19).replace('T',' '):'';
 const hint=reasons[a.precheck_reason];
 return checked||hint?`<p class="help">${esc([checked,hint?'未自动预选 · '+hint:''].filter(Boolean).join('。'))}</p>`:'';
}
function collectionAccount(a,data){
 const failed=brokerNeedsReview(a.broker_status);
 const blockAuto=failed||!a.broker_status||a.automatic_allowed!==true;
 const method=collectionMethodDrafts[data.month+'|'+a.id]||a.method||'updated';
 const manualRequired=blockAuto&&method==='automatic';
 const amount=collectionAccountBalance(a);
 return `<article class="panel collection-account" data-collection-account="${a.id}" data-live-key="collection-account-${esc(a.id)}"><div class="panel-head"><div><h2>${esc(a.name)} <span class="pill ${a.confirmed?'':'amber'}">${a.confirmed?'全部已确认':'待核对'}</span></h2><p>${collectionPreviousBalance(a,amount)} · ${a.positions.length}项持仓${a.removed.length?` · ${a.removed.length}项已移出`:''}</p></div><strong>${amount}</strong></div>${brokerReviewStatus(a.broker_status,a.id,'',data.editable)}${data.editable?precheckHint(a):''}${a.summary_only?'<p class="help">上期仅有账户汇总，不能据此判定具体产品新增或清仓。</p>':''}<details ${a.confirmed?'':'open'}><summary>核对本账户全部产品与现金</summary><div class="table-wrap"><table><thead><tr><th>产品 / 变化</th><th class="numeric">上期持仓</th><th class="numeric">本期持仓</th><th>来源日期 / 操作</th></tr></thead><tbody>${a.positions.map(p=>`<tr><td>${esc(productName(p))}<small class="asset-code">${esc(p.currency)} · ${esc(p.exposure_label||'')} · ${({new:'新增',changed:'持仓已变化',same:'持仓结构无变化',unknown:'上期仅有账户汇总'})[p.change]}</small></td><td class="numeric">${p.previous?collectionAmount(p.previous):'—'}</td><td class="numeric">${collectionAmount(p)}<small class="asset-code">${money(p.base_value,p)}</small></td><td>${esc(p.quote_date)} ${badge(p)} ${a.broker_status&&!p.account_sync_provider?'手动核对':''} ${collectionPositionActions(p,data.editable)}</td></tr>`).join('')}${a.removed.map(collectionRemovedPosition).join('')||(!a.positions.length?failed?'<tr><td colspan="4">未取得本账户持仓，余额待核对。请对照账单手动补录或恢复同步后重看。</td></tr>':'<tr><td colspan="4">账户暂无持仓。请补录，或明确确认余额为零。</td></tr>':'')}</tbody></table></div><p class="help">${esc(a.need)}${a.positions.some(p=>p.account_sync_provider)?' 券商已接管的持仓请在实际清仓后同步。':''} 修改会立即更新当前账本；本月确认进度自动保存，正式快照仍需最后确认。</p></details><div class="collection-images">${a.uploads.map(u=>`<button type="button" class="text-button" data-receipt="${esc(u.id)}" data-live-key="receipt-${esc(u.id)}" data-live-retain aria-label="${esc(a.name)}本期截图"></button>`).join('')}</div>${data.editable?`<div class="collection-controls"><label class="button">上传截图<input type="file" class="collection-file" data-account="${a.id}" accept="image/png,image/jpeg,image/webp" multiple></label><button class="button" data-collection-add="${a.id}">＋ 新持仓</button><select data-collection-method="${a.id}" aria-label="${esc(a.name)}确认方式">${manualRequired?'<option value="" selected disabled>请重新选择手动核对方式</option>':''}<option value="updated" ${method==='updated'?'selected':''}>已按账单逐项核对／更新</option><option value="unchanged" ${method==='unchanged'?'selected':''}>已核对，本期全部无变化</option><option value="automatic" ${blockAuto?'disabled':method==='automatic'?'selected':''}>已核对自动同步的全部持仓</option></select><button class="button ${a.confirmed?'':'primary'}" data-collection-confirm="${a.id}">${a.confirmed?'重新确认':'确认本账户全部持仓及现金'}</button>${a.confirmed?`<button class="text-button" data-collection-unconfirm="${a.id}">撤回</button>`:''}</div>`:''}</article>`;}
// Receipt images are private too. The page CSP permits data images, not blob images.
async function loadCollectionReceipt(button){
 if(button.firstElementChild){
  button.disabled=!button.firstElementChild.hasAttribute('src');return;
 }
 const epoch=collectionWorkspaceEpoch(),id=button.dataset.receipt;
 const image=new Image();image.alt=button.getAttribute('aria-label');
 button.disabled=true;button.append(image);
 try{
  const {blob}=await workspaceRequest('/api/collection/image/'+encodeURIComponent(id),undefined,true);
  if(!/^image\/(png|jpeg|webp)$/.test(blob.type))throw Error();
  const src=await new Promise((resolve,reject)=>{
   const reader=new FileReader();reader.onload=()=>resolve(reader.result);reader.onerror=reject;reader.readAsDataURL(blob);
  });
  if(epoch!==collectionWorkspaceEpoch()||!image.isConnected||id!==button.dataset.receipt)return;
  image.src=src;button.disabled=false;
 }catch{
  if(epoch!==collectionWorkspaceEpoch()||!image.isConnected)return;
  button.replaceChildren('截图读取失败，重试');button.disabled=false;
 }
}
function openCollectionReceipt(button){
 const image=$('img',button);
 if(!image){button.replaceChildren();return loadCollectionReceipt(button);}
 if(!image.hasAttribute('src'))return;
 const dialog=document.createElement('dialog'),close=document.createElement('button');
 dialog.className='modal large';dialog.setAttribute('aria-label',image.alt);
 close.className='button close';close.type='button';close.textContent='关闭截图';
 const preview=image.cloneNode();preview.width=Math.min(image.naturalWidth,Math.max(240,innerWidth-96),720);
 dialog.append(close,preview);dialog.addEventListener('close',()=>dialog.remove(),{once:true});
 document.body.append(dialog);dialog.showModal();
}
function collectionPayroll(data){
 const p=collectionPayrollDrafts[data.month]??data.payroll??{},v=k=>esc(p[k]??''),recorded=data.ledger.some(x=>x.kind==='income'&&x.currency==='CNY'&&x.note?.includes(`${data.month}工资与长期现金实际到账`));
 return `<section class="payroll-box"><h3>工资与激励明细 <span class="pill">人民币</span></h3><p class="help">税前工资用于留档；现金收入按实际到账统计。长期现金与工资一起发放时，明确选择“包含”，不会再加一遍。股票归属属于非现金收入。</p><div class="form-grid"><label>税前基本工资（不含长期现金）<input data-payroll="gross_salary" type="number" min="0" step="0.01" value="${v('gross_salary')}" placeholder="可按工资单填写，未知留空"></label><label>税后到手金额<input data-payroll="net_salary" type="number" min="0" step="0.01" value="${v('net_salary')}" placeholder="实际到账金额"></label><label>到手金额的口径<select data-payroll="net_scope"><option value="combined" ${(p.net_scope??'combined')==='combined'?'selected':''}>已包含随工资发放的长期现金</option><option value="salary_only" ${p.net_scope==='salary_only'?'selected':''}>仅工资，不含长期现金</option></select></label><label>实际到账日期<input data-payroll="payment_date" type="date" min="${data.month}-01" max="${dateToday()}" value="${v('payment_date')}"></label><label>本月长期现金归属／发放金额<input data-payroll="long_cash" type="number" min="0" step="0.01" value="${v('long_cash')}" placeholder="本月没有填0；未知留空"></label><label>长期现金金额口径<select data-payroll="long_cash_basis"><option value="unknown" ${(p.long_cash_basis??'unknown')==='unknown'?'selected':''}>暂不确定</option><option value="gross" ${p.long_cash_basis==='gross'?'selected':''}>税前金额</option><option value="net" ${p.long_cash_basis==='net'?'selected':''}>税后到账金额</option></select></label></div><h3>本月股票归属</h3><p class="help">填写实际归属到账的股数；股票代码需区分美股／港股。归属时市值为可选参考，未知留空。请在第一步更新相应持仓股数，这里不会再自动加仓，也不会修改你的每股成本。归属股数或日期变化后，对应账户需重新核对确认；无法匹配账户时需重新检查账户清单。</p><div id="payroll-grants">${(p.stock_grants??[]).map((g,i)=>`<div class="payroll-grant" data-grant-row="${i}"><label>股票代码<input data-grant="symbol" value="${esc(g.symbol??'')}" placeholder="ORBT / 9990.HK" maxlength="40"></label><label>归属股数<input data-grant="quantity" type="number" min="0" step="any" value="${esc(g.quantity??'')}"></label><label>发放日<input data-grant="date" type="date" min="${data.month}-01" max="${dateToday()}" value="${esc(g.date??'')}"></label><label>归属时总市值（可选）<input data-grant="vested_value" type="number" min="0" step="0.01" value="${esc(g.vested_value??'')}"></label><label>市值币种<select data-grant="currency">${['HKD','USD','CNY'].map(c=>`<option ${g.currency===c?'selected':''}>${c}</option>`).join('')}</select></label><button class="text-button" data-payroll-remove="${i}">移除此行</button></div>`).join('')||'<p class="help">尚未登记本月股票归属；没有归属无需添加。</p>'}</div><div class="segmented"><button class="button" data-payroll-add>＋ 股票归属</button><button class="button primary" data-payroll-record ${recorded?'disabled':''}>${recorded?'工资流水已登记':'保存并登记工资到账'}</button><button class="button" data-payroll-save>仅保存明细</button></div><p class="help">${data.payroll_summary?.cash_received!=null?`已保存的实际现金到账：${money(data.payroll_summary.cash_received)}（股票归属另计）。`:'尚无可确定的合计到账金额；税前长期现金不能直接加到税后工资。'} “保存并登记工资到账”会先保存明细，再请你确认收款账户和到账记录；“仅保存明细”不会记流水。已包含在账户余额里的收入默认只登记资金流，避免重复加钱。</p></section>`;
}
function collectionPayrollReceipt(p){
 if(!p||!Object.keys(p).length)return '';
 const amount=v=>v==null?'未填写':money(v);
 return `<section class="payroll-box"><h3>本期工资与归属留档</h3><div class="mini-row"><span>税前基本工资</span><strong>${amount(p.gross_salary)}</strong></div><div class="mini-row"><span>税后到手${p.net_scope==='salary_only'?'（仅工资）':'（包含长期现金）'}</span><strong>${amount(p.net_salary)}</strong></div><div class="mini-row"><span>长期现金 · ${esc(({gross:'税前',net:'税后',unknown:'口径待确定'})[p.long_cash_basis]||'口径待确定')}</span><strong>${amount(p.long_cash)}</strong></div><p class="help">实际到账日 ${esc(p.payment_date||'未填写')}。以上为收入明细留档，不与已登记的收入流水重复相加。</p>${(p.stock_grants||[]).map(g=>`<div class="mini-row"><span>${esc(g.symbol)} · ${esc(g.date)} · 归属 ${fmt(g.quantity,4)} 股</span><span>${g.vested_value==null?'归属时市值未填写':`${fmt(g.vested_value)} ${esc(g.currency)}`}</span></div>`).join('')||'<p class="help">本期未登记股票归属。</p>'}</section>`;
}
function readCollectionPayroll(){
 const p={stock_grants:[]};$$('[data-payroll]').forEach(e=>p[e.dataset.payroll]=e.value);$$('[data-grant-row]').forEach(row=>{const g={};$$('[data-grant]',row).forEach(e=>g[e.dataset.grant]=e.value);p.stock_grants.push(g);});return p;
}
async function saveCollectionPayroll(){
 const month=collectionMonth,epoch=collectionReadEpoch,identity=collectionWorkspaceEpoch(),draft=collectionPayrollDrafts[month],p=readCollectionPayroll();
 const data=await api('/api/collection',{month,action:'payroll',payroll:p});
 if(epoch===collectionReadEpoch&&identity===collectionWorkspaceEpoch()&&collectionPayrollDrafts[month]===draft)delete collectionPayrollDrafts[month];
 collectionRememberWrite(data,month,epoch,identity);return data;
}
function collectionPreviewDetails(data){
 const holdings=data.accounts.flatMap(account=>(account.positions||[]).map(p=>
  `<li>${esc(account.name)} · ${esc(productName(p))} · ${p.native_value==null?'待估值':fmt(p.native_value)} ${esc(p.currency)} · ${money(p.base_value,p)}
  · 估值日 ${esc(p.quote_date||'待核对')} · ${esc(p.quote_source||'来源待核对')}
  ${p.sync_error?`<span class="status-error">${esc(p.sync_error)}</span>`:''}</li>`));
 const flows=(data.ledger||[]).map(l=>`<li${cashflowMask(l.kind)}>${esc(l.date)} · ${esc(kindNames[l.kind]||l.kind)} · ${fmt(l.amount)} ${esc(l.currency)} · 外部资金流 ${Number.isFinite(l.base_flow)?signMoney(l.base_flow):'待核对'}</li>`);
 return `<details><summary>核对终稿明细 · ${holdings.length} 项持仓 · ${flows.length} 笔流水</summary>
  <ul>${holdings.join('')}${flows.join('')}</ul></details>`;
}
// Never put the underlying balance into a private-mode placeholder, even
// during a live render. Changing the hint must not reset the edited value.
function refreshQuickPlaceholders(data){
 const inputs=$('#page-collection').querySelectorAll('[data-quick-id]');
 if(!inputs.length)return;
 const amounts=privacy.mode==='normal'
  ?new Map((data?.accounts||[]).flatMap(a=>a.positions.map(p=>[p.id,p.native_value])))
  :null;
 for(const input of inputs)input.placeholder=amounts?(amounts.get(input.dataset.quickId)??''):'••••';
}
window.addEventListener('workspace:privacy-changed',()=>refreshQuickPlaceholders(collectionData));

function quickAmounts(data){
 const previous=p=>{
  const old=p.previous;
  if(old?.native_value==null||old.currency!==p.currency)return '—';
  const cny=old.base_value??(old.currency==='CNY'?old.native_value:null);
  return `<span ${Number.isFinite(cny)?'data-cny="'+cny+'"':'data-mask'}>${fmt(old.native_value)}</span>`;
 };
 const draft=(a,p)=>{const d=collectionQuickDrafts[data.month+'|'+p.id];return d?.signature===a.signature?d.value:'';};
 const rows=data.accounts.flatMap(a=>a.positions.filter(p=>p.quick_editable).map(p=>`<tr><td>${esc(a.name)}<small class="asset-code">${esc(productName(p))} · ${esc(p.currency)}</small></td><td class="numeric">${previous(p)}</td><td><input type="number" min="0" max="1000000000" step="any" inputmode="decimal" value="${esc(draft(a,p))}" data-quick-id="${esc(p.id)}" data-signature="${esc(a.signature)}" data-account="${esc(a.id)}" aria-label="${esc(a.name+' '+p.name)} 本期金额"></td></tr>`));
 return rows.length?`<article class="panel section-space"><h2>手动金额快填</h2><p class="help">按原币录入，Tab 切换下一项。留空保留现值。保存后逐户核对。</p><div class="table-wrap"><table class="quick-amounts"><thead><tr><th>账户与产品</th><th class="numeric">上期</th><th>本期</th></tr></thead><tbody>${rows.join('')}</tbody></table></div><button type="button" class="button primary" data-save-amounts>保存本期金额</button></article>`:'';
}
function collectionAccounts(data){
 const automatic=data.accounts.filter(a=>a.prechecked),manual=data.accounts.filter(a=>!a.prechecked);
 return manual.map(a=>collectionAccount(a,data)).join('')+(automatic.length?`<details class="panel"><summary>近 3 天已核验同步 · ${automatic.length} 个账户已预选</summary>${automatic.map(a=>collectionAccount(a,data)).join('')}</details>`:'');
}
function estimateMarkup(estimate){
 if(!estimate)return '';
 const labels={investable_delta:'可投资净资产变化',total_investment_return:'估算投资收益',net_savings:'推算净储蓄',implied_expense:'推算开支'};
 return `<section class="freeze-estimate"><h3>本月收支推算</h3><div>${Object.entries(labels).map(([key,label])=>`<div><span>${label}</span><strong>${estimate[key]==null?'—':signMoney(estimate[key])}</strong></div>`).join('')}</div><p class="help">${estimate.status==='aligned'?'按复盘口径估算。开支为实发工资减净储蓄，其他入账也会影响结果。':'缺少连续完整的月末估值，暂不推算。'}</p></section>`;
}
function renderCollectionSnapshot(snapshot){
 const root=$('#page-collection'),data=snapshot.data;
 const digest=typeof data.preview_digest==='string'?data.preview_digest:'';
 const previousDigest=root.dataset.previewDigest;
 const keep=previousDigest===digest&&root.querySelector('#collection-freeze-confirm')?.checked;
 root.dataset.previewDigest=digest;
 const empty=data.editable&&!data.accounts.length;
 const toolbar=`<div class="toolbar"><div class="filters"><input id="collection-month" type="month" value="${esc(data.month)}" max="${dateToday().slice(0,7)}" aria-label="更新月份"></div>${empty?'':'<button class="button" data-go="monthly">历史节点与复盘 →</button>'}</div>`;
 if(empty){
  updateViewHTML(root,toolbar+`<article class="panel" data-live-key="collection-first-account"><h2>建立第一份资产清单</h2><p class="help">先添加一个银行、券商或基金账户，再录入该账户里的持仓和现金。可以先按金额建立基准，之后再拆分明细，无需先补全历史流水。</p><div class="segmented"><button type="button" class="button primary" data-action="account">添加第一个账户</button><button type="button" class="button" data-go="connections">连接券商账户</button><button type="button" class="button" data-action="import">导入持仓 CSV</button></div></article>`);
  root.dataset.collectionMonth=data.month;
  root.dataset.collectionReady='true';
  root.dataset.collectionStep='0';
  collectionStep=0;
  return;
 }
  const editable=data.editable,step=editable?collectionStep:2,first=data.first_setup,title=first?'建立你的第一份资产基准':'5 分钟月末核对',finished=data.saves.length;
  const baseline=data.baseline.date?`模板来源：${esc(data.baseline.month)} · ${esc(data.baseline.source)} · 实际日期 ${esc(data.baseline.date)}`:'先添加账户，再录入股票股数、基金理财金额、现金和公积金。';
  const flows=(data.ledger||[]).filter(x=>x.kind!=='adjustment');
  const steps=['核对全部持仓','工资与收支','确认并保存节点'];
  updateViewHTML(root,toolbar+`<article class="panel"><div class="panel-head"><div><h2>${esc(data.month)} · ${title}</h2><p>${baseline}</p></div><span class="pill">账户 ${data.completed}/${data.required} · 收支${data.flow_checked?'已确认':'待确认'}</span></div>${editable?`<nav class="collection-steps" aria-label="本月资产更新步骤">${steps.map((x,i)=>`<button class="button ${step===i?'primary':''}" data-collection-step="${i}" aria-current="${step===i?'step':'false'}">${i+1}. ${x}</button>`).join('')}</nav>`:'<div class="notice">历史只读：以下展示当时保存的数据，不使用今天的持仓回填。</div>'}<div class="collection-progress"><i style="width:${100*(data.completed+Number(data.flow_checked))/Math.max(1,data.required+1)}%"></i></div>${finished?`<p class="help">本期已保存${finished}个确认节点。后续修改不会覆盖已保存版本。</p>`:''}</article>
  ${step===0?`<article class="panel section-space"><div class="panel-head"><div><h2>${first?'先把所有的钱录进来':'沿用上期清单，逐账户核对变化'}</h2><p>近 3 天同步完整且通过核验的账户已预选，可展开撤回。</p></div><button class="button primary" data-collection-refresh ${collectionRefreshing?'disabled':''}>${collectionRefreshing?'正在自动更新…':!state?.adapters?.includes('market')?'本期手工核对':data.started?'重新获取自动数据':'开始本期更新并获取自动数据'}</button></div><p class="help">已授权接管的账户自动同步持仓；其他股票只自动更新价格，增减仓由你补充。基金理财按金额更新。截图保存在你的私人账本，供对照录入，暂不自动识别。</p><div class="segmented"><button class="button" data-action="account">＋ 添加账户</button><button class="button" data-go="connections">连接可自动同步的账户</button><button class="button" data-action="import">导入持仓 CSV</button><button class="button" data-go="ledger">登记买卖／清仓／转账</button></div>${collectionRefreshing?'<p role="status" class="notice">正在等待本次自动更新结束。成功和失败项目均会保留状态，完成后仍需你核对。</p>':''}${data.sync.finished_at?`<p class="help">最近自动尝试：${esc(data.sync.finished_at)}。失败账户保留旧值，请对照账单手动核实。</p>`:''}</article>${quickAmounts(data)}<div class="collection-accounts section-space">${collectionAccounts(data)||'<article class="panel empty">还没有账户。先点「添加账户」，再在账户内添加持仓。公积金和现金也要录入。</article>'}</div><div class="toolbar section-space"><span class="help">未确认账户 ${data.required-data.completed} 个</span><button class="button primary" data-collection-step="1" ${data.required&&data.completed===data.required?'':'disabled'}>持仓已全部确认，下一步 →</button></div>`:''}
  ${step===1?`<article class="panel section-space"><h2>确认工资、支出、转账与股票归属</h2><p class="help">当前已录 ${flows.length} 笔。本月收入若已包含在账户金额里，使用“仅记录流水”避免重复加钱。没有相关收支也需明确确认；本步骤不替代对所有历史流水的核实。</p>${collectionPayroll(data)}<div class="segmented"><button class="button" data-collection-income>＋ 记录其他收入</button><button class="button" data-collection-expense>＋ 记录支出</button><button class="button" data-go="ledger">核对全部收支与交易 →</button></div><div class="table-wrap"><table><thead><tr><th>日期</th><th>类型 / 说明</th><th class="numeric">原币金额</th></tr></thead><tbody>${flows.map(x=>`<tr><td>${esc(x.date)}</td><td>${esc(kindNames[x.kind]||x.kind)} · ${esc(x.note||'')}</td><td class="numeric"${cashflowMask(x.kind)}>${fmt(x.amount)} ${esc(x.currency)}</td></tr>`).join('')||'<tr><td colspan="3">尚未登记工资、支出或转账，请检查是否需要补录。</td></tr>'}</tbody></table></div><label class="collection-notes-label">本期说明<textarea id="collection-notes" rows="4" maxlength="10000" placeholder="例如：工资已到账；本期股票归属、新增或清仓情况…">${esc(collectionNoteDrafts[data.month]??data.notes)}</textarea></label><button class="button" data-collection-notes>保存说明</button> <button class="button ${data.flow_checked?'':'primary'}" data-collection-flows>${data.flow_checked?'已确认 · 点击撤回':'我已核对本期全部收支与归属（含无变化）'}</button></article><div class="toolbar section-space"><button class="button" data-collection-step="0">← 持仓</button><button class="button primary" data-collection-step="2" ${data.ready?'':'disabled'}>最后检查 →</button></div>`:''}
  ${step===2?`<article class="panel section-space"><h2>${editable?'确认本期资产节点':'当期记录'}</h2><div class="metric">${data.total==null?(editable?(data.accounts.some(a=>a.positions.some(p=>p.missing_price))?'待估值':'待补汇率'):'无历史数据'):money(data.total)}</div><p>含公积金及全部账户，已扣负债。${data.baseline.total!=null&&data.total!=null?`较模板基准 ${signMoney(data.total-data.baseline.total)}（包含资金流，非投资收益）。`:''}</p>${data.missing.length||data.validation.length?`<div class="notice amber">尚需确认：${[...data.missing,...data.validation].map(esc).join('、')}</div>`:'<div class="notice">全部账户和本期收支已确认，可以建立正式节点。</div>'}<div class="table-wrap"><table><thead><tr><th>账户</th><th class="numeric">上期人民币估值</th><th class="numeric">本期人民币估值</th><th>确认</th></tr></thead><tbody>${data.accounts.map(a=>`<tr><td>${esc(a.name)}${brokerReviewStatus(a.broker_status,a.id,'',editable)}</td><td class="numeric">${collectionPreviousBalance(a)}</td><td class="numeric">${collectionAccountBalance(a)}</td><td>${a.confirmed?'已确认':'待核对'}</td></tr>`).join('')}</tbody></table></div>${editable?estimateMarkup(data.estimate)+collectionPreviewDetails(data):''}${collectionPayrollReceipt(data.payroll)}<p class="help">${esc(data.notes||'本期无补充说明')}<br>日常自动估值只用于跟踪变化；此处保存的正式节点不可覆盖，后续用于下期模板和月度／年度对比。节点保留实际保存日期，不伪装成月末。</p>${editable&&data.ready&&!digest?'<p class="form-feedback status-warning">尚未取得终稿摘要，请重新读取后核对。</p><button type="button" class="button" data-collection-retry>重新读取</button>':''}${editable?`<div class="checks"><label><input id="collection-freeze-confirm" type="checkbox" ${data.ready&&digest&&!collectionRefreshing?'':'disabled'}>我已确认全部持仓、现金和收支，保存为本期正式节点</label></div><div class="segmented"><button class="button" data-collection-step="1">← 返回核对</button><button class="button primary" data-collection-freeze ${data.ready&&digest&&!collectionRefreshing?'':'disabled'}>${first?'完成建账并保存基准':'保存本月正式节点'}</button></div>`:''}${data.saves.map(x=>`<div class="mini-row"><span>${esc(x.created_at)} · 实际估值日 ${esc(x.snapshot_date)}</span><button class="text-button" data-collection-archive="${x.id}">查看节点 →</button></div>`).join('')}${finished?'<button class="button section-space" data-go="overview">回到资产总览 →</button>':''}</article>`:''}`);
 refreshQuickPlaceholders(data);
 root.querySelectorAll('[data-receipt]').forEach(loadCollectionReceipt);
 const check=$('#collection-freeze-confirm');
 if(check)check.checked=Boolean(keep)&&!check.disabled;
 root.dataset.collectionMonth=data.month;root.dataset.collectionReady='true';root.dataset.collectionStep=String(data.editable?collectionStep:2);
}
async function collectionPage(){
 collectionMonth ||= dateToday().slice(0,7);
 const month=collectionMonth,root=$('#page-collection'),request=++collectionViewRequest,epoch=collectionReadEpoch,identity=collectionWorkspaceEpoch(),version=collectionReadVersions.get(month)||0,cached=collectionReadCache.get(month);
 if(cached){collectionData=cached.data;renderCollectionSnapshot(cached);}
 else if(root.dataset.collectionMonth!==month||root.dataset.collectionReady!=='true'){
  collectionData=null;updateViewHTML(root,collectionLoading(month));root.dataset.collectionMonth=month;delete root.dataset.collectionReady;delete root.dataset.collectionStep;
 }
 root.querySelector('[data-collection-read-error]')?.remove();root.setAttribute('aria-busy','true');
 try{
  const snapshot=await readCollectionSnapshot(month);
  if(epoch!==collectionReadEpoch||identity!==collectionWorkspaceEpoch()||request!==collectionViewRequest||version!==(collectionReadVersions.get(month)||0)||currentPage!=='collection'||collectionMonth!==month||!snapshot)return;
  collectionData=snapshot.data;renderCollectionSnapshot(snapshot);
 }catch(error){
  if(epoch!==collectionReadEpoch||identity!==collectionWorkspaceEpoch()||request!==collectionViewRequest||version!==(collectionReadVersions.get(month)||0)||currentPage!=='collection'||collectionMonth!==month)return;
  const loading=root.querySelector('[data-collection-loading]');if(loading)loading.remove();
  root.insertAdjacentHTML('afterbegin',`<div class="notice amber" data-collection-read-error role="status">${esc(error.message)}。${root.dataset.collectionReady==='true'?'已保留当前月份的原有清单及日期。':'本月清单尚未取得，未使用其他月份数据代替。'} <button class="button" type="button" data-collection-retry>重新读取</button></div>`);
 }finally{if(epoch===collectionReadEpoch&&identity===collectionWorkspaceEpoch()&&request===collectionViewRequest)root.removeAttribute('aria-busy');}
}
window.addEventListener('workspace:records-changed',()=>{for(const month of new Set([...collectionReadCache.keys(),...collectionReadRequests.keys()]))collectionInvalidateSnapshot(month);});
window.addEventListener('workspace:clear-private',()=>{
 collectionWrites.clear();collectionReadEpoch++;collectionViewRequest++;collectionReadCache.clear();collectionReadRequests.clear();collectionReadVersions.clear();collectionData=null;collectionRefreshing=false;
 for(const drafts of [collectionNoteDrafts,collectionPayrollDrafts,collectionMethodDrafts,collectionQuickDrafts])for(const key of Object.keys(drafts))delete drafts[key];
 const root=$('#page-collection');delete root.dataset.collectionReady;delete root.dataset.collectionMonth;delete root.dataset.collectionStep;
});
async function collectionUpdate(data){
 const month=collectionMonth,epoch=collectionReadEpoch,identity=collectionWorkspaceEpoch(),payload={...data};
 const payroll=collectionPayrollDrafts[month];
 if(payroll!==undefined){
  const saved=await api('/api/collection',{month,action:'payroll',payroll});collectionRememberWrite(saved,month,epoch,identity);
  if(epoch!==collectionReadEpoch||identity!==collectionWorkspaceEpoch())return saved;
  if(collectionPayrollDrafts[month]===payroll)delete collectionPayrollDrafts[month];if(payload.action==='flows')payload.signature=saved.flow_signature;
 }
 const notes=collectionNoteDrafts[month];
 if(payload.action!=='notes'&&notes!==undefined){
  const saved=await api('/api/collection',{month,action:'notes',notes});collectionRememberWrite(saved,month,epoch,identity);
  if(epoch!==collectionReadEpoch||identity!==collectionWorkspaceEpoch())return saved;
  if(collectionNoteDrafts[month]===notes)delete collectionNoteDrafts[month];
 }
 const r=await api('/api/collection',{month,...payload});collectionRememberWrite(r,month,epoch,identity);
 if(epoch!==collectionReadEpoch||identity!==collectionWorkspaceEpoch())return r;
 if(payload.action==='quick_amounts'){
  for(const [id,amount] of Object.entries(payload.amounts)){
   const key=month+'|'+id,draft=collectionQuickDrafts[key];
   if(draft&&draft.signature===payload.signatures[draft.account]&&Number(draft.value)===amount)delete collectionQuickDrafts[key];
  }
 }
 if(payload.action==='notes'&&collectionNoteDrafts[month]===payload.notes)delete collectionNoteDrafts[month];
 if(currentPage==='collection'&&collectionMonth===month)await collectionPage();return r;
}
async function collectionRefresh(){
 if(collectionRefreshing)return;collectionRefreshing=true;
 const month=collectionMonth,epoch=collectionReadEpoch,identity=collectionWorkspaceEpoch(),sameIdentity=()=>epoch===collectionReadEpoch&&identity===collectionWorkspaceEpoch();
 try{await collectionUpdate({action:'start'});if(!sameIdentity()||!state?.adapters?.includes('market'))return;await api('/api/sync',{});let settled=false;for(let i=0;i<90;i++){await new Promise(r=>setTimeout(r,1000));if(!sameIdentity())return;const ok=await refresh({background:true});if(!sameIdentity())return;if(ok===false)throw Error('读取更新状态失败，请稍后重新读取');if(!state.sync.running){settled=true;break;}}toast(pendingAccountRead()?'账户读取已发起，仍在等待回报。':settled?'自动更新已结束，请核对各账户数据状态；失败项目需补充':'更新仍在后台进行，请稍后核对。');}
 finally{if(sameIdentity()){collectionRefreshing=false;collectionInvalidateSnapshot(month);if(currentPage==='collection')await collectionPage();}}
}
document.addEventListener('input',e=>{
 if(e.target.matches('[data-quick-id]')){
  const {quickId,account,signature}=e.target.dataset,key=collectionMonth+'|'+quickId;
  if(e.target.value==='')delete collectionQuickDrafts[key];
  else collectionQuickDrafts[key]={account,signature,value:e.target.value};
 }
 if(e.target.id==='collection-notes')collectionNoteDrafts[collectionMonth]=e.target.value;if(e.target.matches('[data-payroll],[data-grant]'))collectionPayrollDrafts[collectionMonth]=readCollectionPayroll();});
document.addEventListener('change',async e=>{
 if(e.target.matches('[data-payroll],[data-grant]'))collectionPayrollDrafts[collectionMonth]=readCollectionPayroll();
 if(e.target.matches('[data-collection-method]'))collectionMethodDrafts[collectionMonth+'|'+e.target.dataset.collectionMethod]=e.target.value;
 if(e.target.id==='collection-month'){collectionMonth=e.target.value;collectionStep=collectionMonth===dateToday().slice(0,7)?0:2;collectionPage();}
 if(!e.target.matches('.collection-file'))return;const input=e.target,files=[...input.files],month=collectionMonth,epoch=collectionReadEpoch,identity=collectionWorkspaceEpoch();input.disabled=true;
 try{for(const file of files){if(file.size>6000000)throw Error('单张截图请小于6MB');const image=await new Promise((resolve,reject)=>{const reader=new FileReader();reader.onload=()=>resolve(reader.result);reader.onerror=()=>reject(Error('截图读取失败'));reader.readAsDataURL(file);});if(epoch!==collectionReadEpoch||identity!==collectionWorkspaceEpoch())return;await api('/api/collection/upload',{month,account_id:input.dataset.account,image});if(epoch===collectionReadEpoch&&identity===collectionWorkspaceEpoch())collectionInvalidateSnapshot(month);}if(epoch===collectionReadEpoch&&identity===collectionWorkspaceEpoch()&&currentPage==='collection'&&collectionMonth===month){input.value='';await collectionPage();}toast('截图已保存，请对照补录后明确确认账户');}catch(error){input.disabled=false;toast(error.message);}
});
document.addEventListener('click',async e=>{
 const b=e.target.closest('#page-collection button');if(!b)return;
 if(b.dataset.receipt)return openCollectionReceipt(b);
 const month=collectionMonth,epoch=collectionReadEpoch,identity=collectionWorkspaceEpoch();
 const stillSelected=()=>epoch===collectionReadEpoch&&identity===collectionWorkspaceEpoch()&&collectionMonth===month&&currentPage==='collection';
 if(!stillSelected())return;
 if(b.hasAttribute('data-collection-retry')){
  collectionInvalidateSnapshot(month);return withBusyButton(b,collectionPage);
 }
 const lock=b.matches('[data-save-amounts],[data-payroll-save],[data-payroll-record],[data-collection-step],[data-collection-flows],[data-collection-notes],[data-collection-confirm],[data-collection-unconfirm],[data-collection-freeze],[data-collection-close],[data-collection-refresh]');
 if(collectionWrites.has(month))return;
 const release=lock?busyControl(b):null;
 if(lock)collectionWrites.add(month);
 try{
  const quick=$$('[data-quick-id]').filter(el=>el.value!==''||el.validity.badInput);
  if(b.hasAttribute('data-save-amounts')){
   if(!quick.length)throw Error('请先填写本期金额');
   const amounts={},signatures={};
   for(const el of quick){
    if(!el.reportValidity())return;
    amounts[el.dataset.quickId]=Number(el.value);signatures[el.dataset.account]=el.dataset.signature;
   }
   await collectionUpdate({action:'quick_amounts',amounts,signatures});
   if(!stillSelected())return;
   await refresh({committed:true});
   if(stillSelected()){collectionFeedback('本期金额已保存，请对照账单确认账户。');toast('本期金额已保存');}
   return;
  }
  if(quick.length&&lock)throw Error('请先保存快填金额，或清空未提交的输入。');
  if(b.hasAttribute('data-payroll-add')){const p=readCollectionPayroll();p.stock_grants.push({symbol:'',quantity:'',date:'',currency:'HKD',vested_value:''});collectionPayrollDrafts[collectionMonth]=p;await collectionPage();return;}
  if(b.hasAttribute('data-payroll-remove')){const p=readCollectionPayroll();p.stock_grants.splice(Number(b.dataset.payrollRemove),1);collectionPayrollDrafts[collectionMonth]=p;await collectionPage();return;}
  if(b.hasAttribute('data-payroll-save')){await saveCollectionPayroll();if(!stillSelected())return;await collectionPage();if(stillSelected()){collectionFeedback('工资与激励明细已保存，未登记流水，请重新确认本期收支。',false,b);toast('明细已保存，尚未登记流水');}return;}
  if(b.hasAttribute('data-payroll-record')){const d=await saveCollectionPayroll();if(!stillSelected())return;
   if(collectionPayrollDrafts[month]!==undefined)throw Error('明细已更改，请再次核对后保存。');
   collectionFeedback('明细已保存，仍需确认收款账户并保存流水。',false,b);
   if(d.payroll_summary.cash_received==null||d.payroll_summary.cash_received<=0)throw Error('请填写实际到账金额，明确长期现金的税后口径');if(d.ledger.some(x=>x.kind==='income'&&x.currency==='CNY'&&x.note?.includes(`${collectionMonth}工资与长期现金实际到账`)))throw Error('本期已登记过工资到账流水，请先到收支与交易核对，避免重复');openTransaction();const f=$('#transaction-form');f.dataset.payroll='1';field(f,'account_id').value='';field(f,'currency').value='CNY';field(f,'kind').value='income';field(f,'record_only').checked=true;field(f,'amount').value=d.payroll_summary.cash_received;field(f,'date').value=d.payroll.payment_date||dateToday();field(f,'note').value=`${collectionMonth}工资与长期现金实际到账（股票归属另计）`;updateTransaction();return;}
  if(b.hasAttribute('data-collection-step')){if(collectionPayrollDrafts[month]!==undefined)await saveCollectionPayroll();if(!stillSelected())return;if(collectionNoteDrafts[month]!==undefined)await collectionUpdate({action:'notes',notes:collectionNoteDrafts[month]});if(!stillSelected())return;
   if(collectionPayrollDrafts[month]!==undefined||collectionNoteDrafts[month]!==undefined)throw Error('内容已更改，请核对后再继续。');
   collectionStep=Number(b.dataset.collectionStep);await collectionPage();return;}
  if(b.hasAttribute('data-collection-refresh'))return await collectionRefresh();
  if(b.dataset.collectionClose){
   const accountId=b.closest('[data-collection-account]')?.dataset.collectionAccount;
   const account=collectionData?.accounts.find(item=>item.id===accountId);
   const position=account?.positions.find(item=>item.id===b.dataset.collectionClose);
   if(!position?.can_close)throw Error('请重新读取当前持仓后再操作');
   if(!confirm(`确认已全部卖出或赎回「${productName(position)}」？此操作会把它移出当前持仓。成交金额和账户现金需按账单核对。`))return;
   await collectionUpdate({action:'close_position',account_id:account.id,position_id:position.id,signature:account.signature,confirmed:true});
   if(epoch!==collectionReadEpoch||identity!==collectionWorkspaceEpoch())return;
   await refresh({committed:true});
   if(stillSelected())toast('已标记清仓，请重新核对账户与收支');
   return;
  }
  if(b.dataset.collectionAdd){openPosition();field($('#position-form'),'account_id').value=b.dataset.collectionAdd;field($('#position-form'),'currency').value=collectionData.accounts.find(a=>a.id===b.dataset.collectionAdd).currency;updateSnapshotOptions();return;}
  const id=b.dataset.collectionConfirm||b.dataset.collectionUnconfirm;
  if(id){
   const a=collectionData.accounts.find(a=>a.id===id),method=$(`[data-collection-method="${id}"]`).value;
   if(b.dataset.collectionConfirm&&!method)throw Error('自动数据尚未核验，请对照账单后选择手动核对方式。');
   await collectionUpdate({action:'account',account_id:id,signature:a.signature,confirmed:!!b.dataset.collectionConfirm,method});
   if(stillSelected())toast(b.dataset.collectionConfirm?'账户已确认':'已取消确认');return;
  }
  if(b.hasAttribute('data-collection-notes')){await collectionUpdate({action:'notes',notes:$('#collection-notes').value});toast('说明已保存');}
  if(b.hasAttribute('data-collection-flows')){await collectionUpdate({action:'flows',signature:collectionData.flow_signature,confirmed:!collectionData.flow_checked});if(stillSelected())toast('收支核对状态已更新');}
  if(b.hasAttribute('data-collection-expense')){openTransaction();field($('#transaction-form'),'kind').value='expense';field($('#transaction-form'),'record_only').checked=true;updateTransaction();return;}
  if(b.hasAttribute('data-collection-income')){openTransaction();field($('#transaction-form'),'kind').value='income';field($('#transaction-form'),'record_only').checked=true;updateTransaction();}
  if(b.hasAttribute('data-collection-freeze')){
   const check=$('#collection-freeze-confirm'),digest=$('#page-collection').dataset.previewDigest;
   if(!check?.checked)throw Error('请勾选最终确认');
   if(!digest||digest!==collectionData?.preview_digest||!collectionData.ready||collectionPayrollDrafts[month]!==undefined||collectionNoteDrafts[month]!==undefined){
    throw Object.assign(Error('请重新核对终稿'),{code:'preview_stale'});
   }
   check.checked=false;
   await collectionUpdate({action:'freeze',confirmed:true,preview_digest:digest});
   if(epoch!==collectionReadEpoch||identity!==collectionWorkspaceEpoch())return;
   await refresh({committed:true});
   if(stillSelected())toast('正式节点已保存，下期将以此生成模板');
  }
  if(b.dataset.collectionArchive){selectedMonth=collectionMonth;selectedArchive=b.dataset.collectionArchive;changePage('monthly');}
 }catch(error){
  if(!stillSelected())return;
  if(error.code==='preview_stale'){
   collectionInvalidateSnapshot(month);collectionReadCache.delete(month);
   collectionData=null;delete $('#page-collection').dataset.collectionReady;
   await collectionPage();
   if(stillSelected()){
    toast('终稿已变更，请重新核对','error');
    collectionFeedback('终稿已变更，本次未归档。请查看最新金额、估值与收支，重新勾选确认。',true);
    const note=$('[data-collection-feedback]');note.tabIndex=-1;note.focus();
   }
  }else{
   collectionFeedback(error.message,true,b);toast(error.message,'error');
  }
 }finally{
  if(lock&&epoch===collectionReadEpoch&&identity===collectionWorkspaceEpoch()){
   collectionWrites.delete(month);
   release();
  }
 }
});
