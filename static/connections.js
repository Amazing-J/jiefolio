'use strict';
let connectionState=null, connectionPreviews=[];
let connectionPageCache=null,connectionPageRequest=0,connectionPageEpoch=0,connectionReadOrder=0,connectionReadPromise=null,connectionReadGeneration=0;
const connectionIdentityEpoch=()=>typeof workspaceIdentityEpoch==='number'?workspaceIdentityEpoch:0;
const connectionDirtyForms=new Set();
function connectionFormKey(form){return form.id||("preview:"+(form.dataset.snapshot||""));}
function connectionFormClean(form){connectionDirtyForms.delete(connectionFormKey(form));}
function connectionPagePatch(root,markup){
 const next=document.createElement("template");next.innerHTML=markup;
 for(const form of root.querySelectorAll("form"))form.dataset.liveKey="connection-form-"+connectionFormKey(form);
 for(const form of next.content.querySelectorAll("form")){
  const key=connectionFormKey(form);form.dataset.liveKey="connection-form-"+key;
  if(connectionDirtyForms.has(key)&&[...root.querySelectorAll("form")].some(old=>connectionFormKey(old)===key)){form.replaceChildren();form.setAttribute("data-live-retain","");}
 }
 updateViewHTML(root,next.innerHTML);
}
function connectionReadError(root,message){
 root.querySelector(".connections-read-error")?.remove();
 const notice=`<div class="notice amber connections-read-error" role="status">${esc(message)}${root.dataset.connectionReady?"；仍显示上次已读取的连接资料，日期保持原值。":"；暂时无法读取连接资料，可稍后重试。"} <button type="button" class="button" data-connections-retry>重新读取</button></div>`;
 if(root.dataset.connectionReady)root.insertAdjacentHTML("afterbegin",notice);else root.innerHTML=notice;
}
for(const type of ["input","change"])document.addEventListener(type,event=>{const form=event.target.closest?.("#page-connections form");if(form)connectionDirtyForms.add(connectionFormKey(form));});
window.addEventListener("workspace:clear-private",()=>{connectionPageEpoch++;connectionPageRequest++;connectionReadPromise=null;connectionPageCache=null;connectionState=null;connectionPreviews=[];connectionDirtyForms.clear();const root=$('#page-connections');if(root){delete root.dataset.connectionReady;delete root.dataset.connectionVersion;}});
function connectionTime(value,shanghai=false){
  if(!value)return '尚未记录';
  const text=String(value).trim();
  if(/^\d{4}-\d{2}-\d{2}$/.test(text))return text;
  const local=/^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?$/.test(text);
  if(local&&!shanghai)return '尚未记录';
  const stamp=new Date(local?text.replace(' ','T')+'+08:00':text);
  return Number.isFinite(stamp.getTime())?stamp.toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false}):'尚未记录';
}
const connectorName=id=>connectionState?.providers.find(p=>p.id===id)?.name||connectionState?.file_platforms[id]||id;
function isActiveConnection(p){
 return Boolean(p.configured||p.authorized);
}
function connectionCardMarkup(p){
 const isOauth=p.id==='schwab'||p.id==='ths_ledger';
 const pillText=p.error?'需要处理':isOauth&&p.authorized?'已授权':p.configured?'已配置':'未启用';
 const statusHtml=p.error?`<span class="status-error">${esc(p.error)}</span>`:p.last_sync?`最近检测 / 读取 ${esc(p.last_sync.slice(0,19).replace('T',' '))}`:p.id==='ths_ledger'&&p.authorized?'已完成官方只读授权，可点击「获取持仓」读取海通等绑定账本':p.id==='ths_ledger'?'无需申请开发者密钥；点击「官方只读授权」登录同花顺即可连接':'尚未配置连接';
 const canTest=p.id==='ths_ledger'?Boolean(p.authorized):Boolean(p.configured);
 const fetchDisabled=p.id==='ths_ledger'?!p.authorized:!p.configured;
 return `<article class="panel connection-card${isActiveConnection(p)?'':' connection-card-optional'}" data-provider="${esc(p.id)}"><div class="panel-head"><div><div class="eyebrow">${p.type==='broker'?'ACCOUNT CONNECTION':'MARKET DATA'}</div><h2>${esc(p.name)}</h2></div><span class="pill ${p.error?'amber':''}">${pillText}</span></div><p class="help">${esc(p.description)}</p><div class="connection-status" ${p.id==='tos'?'role="status"':''}>${statusHtml}</div><div class="connection-actions">${p.id==='ths_ledger'&&!p.authorized?'<button class="button primary" data-connection-ths-auth>官方只读授权</button>':''}${p.desktop?'':`<button class="button" data-connection-config="${p.id}">${p.id==='ths_ledger'?'账本筛选':'配置'}</button>`}<button class="button" data-connection-test="${p.id}" ${!canTest?'disabled':''}>测试连接</button>${p.type==='broker'?`<button class="button${p.id==='ths_ledger'&&!p.authorized?'':' primary'}" data-connection-fetch="${p.id}" ${fetchDisabled?'disabled':''}>${p.id==='tos'?'手动更新':'获取持仓'}</button>`:''}${p.id==='schwab'?`<button class="text-button" data-connection-auth ${!p.configured?'disabled':''}>授权 / 续期</button>`:''}${p.id==='ths_ledger'&&p.authorized?'<button class="text-button" data-connection-ths-auth>重新授权</button>':''}</div><a class="small" href="${esc(p.url)}" target="_blank" rel="noopener noreferrer">官方接入说明 ↗</a></article>`;
}
let connectionTarget='';
function connectionSyncLabel(link){
 const check=link.sync_status;
 if(!check)return '';
 const level=syncOutcome(check.outcome,link.account_id);
 if(!level)return '';
 const observed=check.as_of?esc(connectionTime(check.as_of)):'未取得';
 const source=updateSources(state.asset_update_summary||{}).find(s=>s.account_id===link.account_id&&s.provider===link.provider);
 return `<p class="${level.warning?'status-warning':'status-muted'}">${esc(level.label)} · 接管快照采集 ${observed}
  ${check.uploaded_at?' · 账本上传 '+esc(connectionTime(check.uploaded_at,link.provider==='ths_ledger')):''}
  ${check.verified_at?' · 最近核验 '+esc(connectionTime(check.verified_at)):''}
  ${check.applied_at?' · 最近写入 '+esc(connectionTime(check.applied_at)):''}
  ${check.no_new_upload?' · 手机账本未见新上传':check.valuation_only?' · 份额和原币余额未变':''}
  ${check.last_attempt_at?' · 最近检查 '+esc(connectionTime(check.last_attempt_at)):''}
  ${check.last_success_at?' · 上次成功 '+esc(connectionTime(check.last_success_at)):''}</p>
  ${level.warning&&check.error?`<p class="status-error">${esc(check.error)}</p>`:''}
  ${level.warning&&source?retrySourceButton(source):''}
  ${level.warning?sourceAction(source||{...check,account_id:link.account_id,provider:link.provider,mode:'account_sync'}):''}`;
}
window.addEventListener('workspace:clear-private',()=>{connectionTarget='';});
window.addEventListener('workspace:navigate',()=>{if(currentPage!=='connections')connectionTarget='';});
function personalSyncActive(s){
 return Boolean(s?.enabled&&s.matches&&!s.disconnect_only);
}
function renderConnectionPage(entry){
 const root=$('#page-connections'),{previews,activity}=entry;
 // Older connection responses may still include the retired desktop provider.
 const visible=id=>!['tos','richeasy'].includes(id);
 const data={...entry.data,providers:entry.data.providers.filter(p=>p.id!=='richeasy'&&visible(p.id)),
  links:entry.data.links.filter(l=>l.provider!=='richeasy')};
 const single=personalSyncActive(data.snaptrade);
 const personalLink=l=>single&&l.provider==='tos'&&l.account_id===data.snaptrade.account_id;
 connectionState=data;connectionPreviews=previews.snapshots.filter(p=>p.provider!=='richeasy'&&!personalLink(p));
 const activeProviders=data.providers.filter(p=>isActiveConnection(p)&&!(single&&p.id==='tos')),optionalProviders=data.providers.filter(p=>!isActiveConnection(p));
 const issues=new Set(activeProviders.filter(p=>p.error).map(p=>p.id));
 if(single&&data.snaptrade.failed)issues.add('snaptrade');
 for(const link of data.links){
  if(syncOutcome(link.sync_status?.outcome,link.account_id)?.warning)issues.add(personalLink(link)?'snaptrade':link.provider);
 }
 const issueCount=issues.size;
    connectionPagePatch(root,`
      <div class="toolbar"><button type="button" class="button" data-go="data">查看数据状态与汇率 →</button></div><div class="connection-hero"><div><div class="eyebrow">YOUR ACCOUNTS, ONE VIEW</div><h2>账户与数据来源</h2><p>默认仅本地录入，启用外部来源需服务管理员明确授权。首次同步前请核对账户映射。</p></div><span class="pill">${state.adapters.map(esc).join(' · ')}</span></div>
      <div class="cards"><article class="card hero"><div class="metric-label">已接管本地账户</div><div class="metric">${data.links.length}<span class="unit">个</span></div><div class="metric-note">${data.links.filter(l=>l.auto_apply).length}个已开启自动持仓同步<br>每日北京时间09:05／16:30尝试</div></article><article class="card"><div class="metric-label">已启用连接状态</div><div class="metric ${issueCount?'amber':''}">${issueCount?issueCount+'<span class="unit">项需关注</span>':activeProviders.length||single||data.links.length?'正常':'尚未启用'}</div><div class="metric-note">活跃连接 ${activeProviders.length+Number(single)} 项<br>异常时保留上次已核验持仓</div></article><article class="card"><div class="metric-label">近期外部成交凭证</div><div class="metric">${data.activity_count}<span class="unit">条</span></div><div class="metric-note">留作对账，不重复改变现金<br>完整收益仍需核对资金流</div></article></div>
      ${personalPortfolioMarkup(data.snaptrade)}
      ${activeProviders.length?`<div class="connection-grid">${activeProviders.map(connectionCardMarkup).join('')}</div>`:''}
      ${optionalProviders.length?`<section class="connection-optional-section section-space"><div class="panel-head"><div><h2>可选扩展连接（未启用）</h2><p>当前未使用的官方开发者 API 或付费行情接口，按需配置即可；不影响上方已接通的数据同步。</p></div></div><div class="connection-grid">${optionalProviders.map(connectionCardMarkup).join('')}</div></section>`:''}
      <article class="panel section-space"><div class="panel-head"><div><h2>行情与净值的首选来源</h2><p>保存后用于持仓、自选与产品档案；报价币种、日期和来源仍逐项校验。</p></div></div><form id="connection-sources-form"><div class="form-grid"><label>股票 / 上市ETF<select name="stock_source">${[['yahoo','公开备用源（A股腾讯 / 港美股券商有效价与离线缓存）'],['hithink','同花顺金融数据 (Financial-API) · 官方A股/ETF行情与估值；港美股用券商有效价/离线缓存'],['futu','富途 · 港美A股，依账户行情权限'],['schwab','嘉信 · 美股；其他市场用券商有效价/离线缓存'],['tushare','Tushare · A股日线；其他市场用券商有效价/离线缓存'],['ifind','iFinD · 依订阅市场权限']].filter(([id])=>visible(id)).map(([k,v])=>`<option value="${k}" ${data.stock_source===k?'selected':''}>${v}</option>`).join('')}</select></label><label>人民币场外基金净值<select name="fund_source"><option value="eastmoney" ${data.fund_source==='eastmoney'?'selected':''}>东方财富 / 天天基金 · 公开净值</option><option value="hithink" ${data.fund_source==='hithink'?'selected':''}>同花顺金融数据 (Financial-API) · 官方正式单位净值</option>${visible('tushare')?`<option value="tushare" ${data.fund_source==='tushare'?'selected':''}>Tushare Pro · 正式单位净值</option>`:''}</select></label></div><p class="help">选择的接口失败时保留旧值并提示错误。港美股优先复用同账券商有效价或离线公共缓存；场外基金按正式净值更新，货币基金份额增加仍需账户记录。同花顺 Financial-API Key 可在 fuyao.aicubes.cn/admin 获取。</p><div class="form-error" role="alert"></div><button class="button primary" type="submit">保存首选数据源</button></form></article>
      <article class="panel section-space"><div class="panel-head"><div><h2>银行、基金平台与券商文件导入</h2><p>国泰海通请使用「同花顺投资账本」官方只读同步。已接管的账户无需重复导入。银行、且慢和蚂蚁财富等可用完整持仓文件补齐。</p></div><a class="button" href="/platform-template.csv" download>下载通用模板</a></div><form id="connection-import-form"><div class="form-grid"><label>文件所属平台<select name="provider">${Object.entries(data.file_platforms).map(([k,v])=>`<option value="${k}">${esc(v)}</option>`).join('')}</select></label><label>产品代码类型<select name="kind"><option value="stock">股票 / 上市ETF</option><option value="fund">人民币场外基金（6位份额代码）</option><option value="wealth">银行理财（手工/账单净值）</option></select></label><label>账户快照日期<input name="as_of" type="date" value="${dateToday()}" max="${dateToday()}" required></label><label>未提供币种时使用<select name="currency"><option>CNY</option><option>HKD</option><option>USD</option></select></label><label class="span2">CSV / 制表符文件<input name="file" type="file" accept=".csv,.tsv,.txt" required></label></div><p class="help">支持嘉信常见持仓表头、中文代码/份额/净值/市值列及通用模板；各平台格式尚需真实样本验证。请导入完整账户持仓，并独立列出现金。消费账单、交割流水、截图、PDF不能当作持仓快照。金额不足以确定基金份额。</p><div class="form-error" role="alert"></div><button type="submit" class="button primary">识别并预览</button></form></article>
      <div class="section-space" id="connection-preview-list" data-live-retain></div>
      ${data.links.length?`<article class="panel section-space"><div class="panel-head"><h2>已关联账户</h2></div>${data.links.map(l=>`<div class="mini-row" data-link-id="${esc(l.account_id)}" tabindex="-1"><div><strong>${esc(l.account)}</strong><span class="asset-code">${personalLink(l)?'嘉信 · SnapTrade Personal':esc(connectorName(l.provider))} · ${l.provider==='tos'?(personalLink(l)?'只读同步':'历史关联'):l.provider==='ths_ledger'?'官方只读 MCP ('+esc(l.external_id)+')':'尾号 '+esc(l.external_id.slice(-4))} · ${l.auto_apply?'自动同步已开启':'手动预览同步'}</span>${connectionSyncLabel(l)}</div><button class="button small action-danger" data-connection-unlink="${esc(l.provider)}" data-external-id="${esc(l.external_id)}">停止关联</button></div>`).join('')}</article>`:''}
      ${activity.items.length?`<article class="panel section-space"><div class="panel-head"><div><h2>近期外部流水凭证</h2><p>富途成交近30日、资金流水近7日；嘉信交易近30日。用于核对，未重复改变现金；不是完整历史。</p></div></div><div class="table-wrap"><table><thead><tr><th>日期</th><th>平台 / 账户尾号</th><th>类型 / 证券</th><th class="numeric">原币净额</th><th>备注</th></tr></thead><tbody>${activity.items.map(e=>`<tr><td>${esc(e.date||'—')}</td><td>${esc(connectorName(e.provider))}<span class="asset-code">${esc(e.account)}</span></td><td>${esc(e.type||'未分类')}<span class="asset-code">${esc(e.symbol||'')}</span></td><td class="numeric">${e.amount==null?'—':fmt(e.amount)} ${esc(e.currency||'')}</td><td>${esc(e.note||'—')}</td></tr>`).join('')}</tbody></table></div><p class="help">成交和资金流水可能描述同一笔交易，不应相加记账。已包含在接管余额中的收入、买卖和股息，不要再次增加现金；当前作为同步差额待核对。</p></article>`:''}
      <div class="callout section-space">密钥与授权Token加密存于本机私有目录，不在界面回显或JSON导出中。首次接管会替换所选账户的当前余额/持仓，保留既有历史月份、快照与流水；请勿将两个不同的真实账户合并接管。同步中的资金变化先作为待核对差额，不会自动伪装成投资收益。同花顺账本由服务端读取。${single?'':''}</div>`);
    for(const [id,enabled] of [['connection-sources-form',state.adapters.includes('market')],['connection-import-form',!state.demo&&state.adapters.includes('csv')]]){
      const section=root.querySelector('#'+id)?.closest('article');
      if(section)section.hidden=!enabled;
    }
    renderConnectionPreviews();
 root.dataset.connectionReady='true';root.dataset.connectionVersion=String(entry.request);
 // A prefetched snapshot can render before navigation reveals this section.
 if(connectionTarget&&!root.hidden){
  const card=[...root.querySelectorAll('[data-link-id]')].find(el=>el.dataset.linkId===connectionTarget);
  if(card)revealCard(card,card);
  connectionTarget='';
 }
}
function readConnectionPage(force=false){
 if(!force&&connectionReadPromise)return connectionReadPromise;
 if(!force&&connectionPageCache&&Date.now()-connectionPageCache.readAt<15000)return Promise.resolve(connectionPageCache);
 const epoch=connectionPageEpoch,identity=connectionIdentityEpoch(),generation=connectionReadGeneration,order=++connectionReadOrder;
 const promise=(async()=>{
  const [data,previews,activity]=await Promise.all([api('/api/connections'),api('/api/connections/previews'),api('/api/connections/activity')]);
  if(epoch!==connectionPageEpoch||identity!==connectionIdentityEpoch()||generation!==connectionReadGeneration)return null;
  if(!connectionPageCache||order>=connectionPageCache.request)connectionPageCache={data,previews,activity,request:order,readAt:Date.now()};
  return connectionPageCache;
 })();
 connectionReadPromise=promise;
 promise.then(()=>{if(connectionReadPromise===promise)connectionReadPromise=null;},()=>{if(connectionReadPromise===promise)connectionReadPromise=null;});
 return promise;
}
function invalidateConnectionRead(){connectionReadGeneration++;if(connectionPageCache)connectionPageCache.readAt=0;connectionReadPromise=null;}
function prefetchConnectionsPage(){return readConnectionPage();}
window.addEventListener('workspace:records-changed',invalidateConnectionRead);
async function connectionsPage(force=false){
 const root=$('#page-connections'),request=++connectionPageRequest,epoch=connectionPageEpoch,identity=connectionIdentityEpoch(),generation=connectionReadGeneration;
 if(connectionPageCache&&(!root.dataset.connectionReady||Number(root.dataset.connectionVersion)<connectionPageCache.request))renderConnectionPage(connectionPageCache);
 if(!root.dataset.connectionReady&&!root.children.length)root.innerHTML='<div class="panel empty" role="status">正在读取已保存的连接状态…</div>';
 try{
  const entry=await readConnectionPage(force);
  if(!entry||epoch!==connectionPageEpoch||identity!==connectionIdentityEpoch()||generation!==connectionReadGeneration||request!==connectionPageRequest||currentPage!=='connections')return;
  renderConnectionPage(connectionPageCache||entry);
 }catch(error){if(epoch===connectionPageEpoch&&identity===connectionIdentityEpoch()&&generation===connectionReadGeneration&&request===connectionPageRequest&&currentPage==='connections')connectionReadError(root,error.message);}
}

document.addEventListener('click',e=>{
 const button=e.target.closest('[data-connections-retry]');if(button)withBusyButton(button,()=>connectionsPage(true));
});
function connectionPreservedNote(p){
 const count=p.preserved_count??p.preserved_non_cny_count;
 return count?`（另保留账户内已有 ${count} 项未接管持仓不变）`:'';
}

function connectionReconciliationNote(p){
  if(p.reconciliation_difference_native==null)return '';
  const difference=p.valuation_difference_cny==null?'待估':money(p.valuation_difference_cny);
  const detail=p.provider==='tos'
    ?`${esc(p.reconciliation_method)}。账本估值与客户端净资产折算后相差 ${difference}。`
    :p.provider==='ths_ledger'
    ?`${esc(p.reconciliation_method)}。采用统一行情和汇率后与账本报告额相差 ${difference}；不会补造差额资产。`
    :`本软件按独立行情与统一汇率估值，因此与来源账户净资产可能相差 ${difference}；不会补造差额资产。`;
  return `<p class="help">来源报告额 ${fmt(p.reported_total,4)} ${esc(p.reconciliation_currency)}。来源明细核对差 ${fmt(p.reconciliation_difference_native,4)} ${esc(p.reconciliation_currency)}。${detail}</p>`;
}

function renderConnectionPreviews(){
  const root=$('#connection-preview-list');if(!root)return;
  connectionPagePatch(root,`<div class="toolbar"><div><h2>持仓预览与账户接管</h2><p class="help">获取外部数据不会立即修改资产。接管前核对代码、份额、现金、总额与对应账户。</p></div><button class="button small" data-action="account">＋ 添加本地账户</button></div>${connectionPreviews.map(p=>`<article class="panel connection-preview" data-live-key="connection-preview-${p.id}" data-preview="${p.id}"><div class="panel-head"><div><h3>${esc(p.account_label)}</h3><p>${esc(connectorName(p.provider))} · ${esc(p.as_of.slice(0,19).replace('T',' '))}${p.uploaded_at?' · 账本上传 '+esc(p.uploaded_at):''}</p></div><span class="pill ${p.blocked?'amber':''}">${p.blocked?'待核对':p.applied?'已接管本期':'待确认'}</span></div>${p.blocked?`<div class="notice amber">${esc(p.error)}</div>`:''}${p.warnings.map(w=>`<p class="help">${esc(w)}</p>`).join('')}<div class="table-wrap"><table><thead><tr><th>产品</th><th>代码 / 币种</th><th class="numeric">数量 / 份额</th><th class="numeric">价格 / 净值</th><th class="numeric">市值</th></tr></thead><tbody>${p.positions.map(r=>`<tr><td>${esc(r.name)}</td><td>${esc(r.symbol||'现金')} · ${esc(r.currency)}</td><td class="numeric">${fmt(r.quantity,4)}</td><td class="numeric">${r.price==null?'待估':fmt(r.price,4)}${r.symbol&&r.quote_date?'<small class="asset-code">'+esc(r.quote_date)+'</small>':''}</td><td class="numeric">${r.price==null?'待估':fmt(r.quantity*r.price*(r.asset_class==='liability'?-1:1))}</td></tr>`).join('')}</tbody></table></div><div class="mini-row"><strong>本期折算合计 ${p.total_cny==null?'待估值':money(p.total_cny)}</strong><span class="help">${p.reconciliation_difference==null?(p.reported_total!=null?'项目估值待补':'文件未提供券商总额，请手工核对'):`${p.reconciliation_difference_native!=null?'按券商折算口径核对差':'与券商总额差'} ${money(p.reconciliation_difference)}`}</span></div>${connectionReconciliationNote(p)}<form class="connection-apply-form" data-snapshot="${p.id}"><label>接管到哪个已有账户<select name="account_id" required><option value="">请选择；不会猜测账户</option>${state.accounts.map(a=>`<option value="${a.id}" ${p.account_id===a.id?'selected':''}>${esc(a.name)} (${a.currency})</option>`).join('')}</select></label><button class="button small" type="button" data-connection-diff="${p.id}">核对本地差异</button><p class="connection-difference help">${p.account_id?`该账户当前可替换${p.existing_count}项，合计${(p.existing_total==null?'待估值':money(p.existing_total))}；接管后${p.total_cny==null?'待核对':money(p.total_cny)}${connectionPreservedNote(p)}`:'选择真实对应账户后查看将被接管的本地余额与持仓。'}</p><div class="checks"><label><input name="confirmed" type="checkbox" required>确认这是完整账户快照，替换所选账户对应持仓；历史快照与流水保留</label></div>${['futu','schwab','tos','ths_ledger'].includes(p.provider)?`<div class="checks"><label><input name="auto_apply" type="checkbox" ${p.auto_apply?'checked':''}>此后每日自动同步该账户的份额与现金${p.provider==='tos'?'':p.provider==='ths_ledger'?'（券商交易后需先在手机同花顺刷新账本）':''}</label></div>`:''}<div class="form-error" role="alert"></div><button class="button primary" type="submit" ${p.blocked?'disabled':''}>${p.applied?'保存同步设置':'确认接管本期持仓'}</button></form></article>`).join('')||'<div class="panel empty">还没有外部持仓预览。配置连接后获取持仓，或导入一份账户文件。</div>'}`);
}

function openConnectionConfig(id){
  const p=connectionState.providers.find(p=>p.id===id);
  let dialog=$('#connection-config-dialog');
  if(!dialog){document.body.insertAdjacentHTML('beforeend','<dialog id="connection-config-dialog" class="modal"><form id="connection-config-form"></form></dialog>');dialog=$('#connection-config-dialog');}
  $('#connection-config-form').innerHTML=`<div class="modal-head"><div><div class="eyebrow">CONNECTION SETTINGS</div><h2>${esc(p.name)}</h2></div><button type="button" class="icon-button close" aria-label="关闭">×</button></div><input name="provider" type="hidden" value="${id}"><p class="help">${esc(p.description)}</p>${p.fields.map(([key,label,defaultValue])=>`<label>${esc(label)}<input name="${key}" value="${esc(p.config[key]??defaultValue)}" autocomplete="off" ${id==='futu'&&key==='port'?'type="number" min="1024" max="65535"':''}></label>`).join('')}${p.secrets.map(([key,label])=>`<label>${esc(label)} ${p.secret_saved[key]?'<span class="pill">已保存</span>':''}<input type="password" name="${key}" autocomplete="new-password" placeholder="${p.secret_saved[key]?'留空保留原值':'可稍后填写'}"></label>`).join('')}${id==='futu'?'<div class="callout">OpenD须在本机127.0.0.1监听并完成官方登录。无需在此填写牛牛密码或交易密码。需先安装可选依赖并启用对应连接。</div>':''}${id==='schwab'?'<div class="callout">回调地址须与嘉信开发者应用完全一致。这里使用手动回填URL授权；浏览器回到本机地址后即使显示无法连接，也可以复制完整地址回来完成授权。无需在本软件输入嘉信登录密码。</div>':''}${id==='ths_ledger'?'<div class="callout">如果同花顺投资账本里只有一个普通股票账本（例如绑定的海通），上方账本 ID 留空即可自动识别；有多个账本时可填写账本名称或 ID 指定。</div>':''}${id==='hithink'?'<div class="callout">打开 <a href="https://fuyao.aicubes.cn/admin/" target="_blank" rel="noopener noreferrer">fuyao.aicubes.cn/admin ↗</a> 登录同花顺账号即可获取 API Key。保存后可在下方「行情与净值的首选来源」中将 A 股行情或公募基金净值切换为同花顺金融数据。</div>':''}<div class="form-error" role="alert"></div><div class="modal-actions"><button type="button" class="button close">取消</button><button type="submit" class="button primary">保存配置</button></div>`;
  dialog.showModal();
}

async function openSchwabAuthorization(){
  const result=await api('/api/connections/schwab/start',{});
  let d=$('#connection-auth-dialog');
  if(!d){document.body.insertAdjacentHTML('beforeend','<dialog id="connection-auth-dialog" class="modal"><form id="connection-auth-form"></form></dialog>');d=$('#connection-auth-dialog');}
  $('#connection-auth-form').innerHTML=`<div class="modal-head"><h2>在嘉信官方页面授权</h2><button type="button" class="icon-button close" aria-label="关闭">×</button></div><p class="help">1. 打开官方页面，完成登录与账户授权。<br>2. 浏览器回到 ${esc(result.redirect_uri)} 后，复制地址栏完整URL。<br>3. 在下方粘贴，10分钟内完成；软件不会读取你的登录密码。</p><a class="button primary" target="_blank" rel="noopener noreferrer" href="${esc(result.url)}">打开嘉信官方授权 ↗</a><label class="section-space">授权后的完整回调URL<input name="callback_url" type="password" autocomplete="off" required placeholder="https://127.0.0.1:8182?code=…&state=…"></label><div class="form-error" role="alert"></div><div class="modal-actions"><button type="submit" class="button primary">完成授权</button></div>`;
  d.showModal();
}

async function openThsLedgerAuthorization(){
  const result=await api('/api/connections/ths_ledger/start',{});
  let d=$('#ths-auth-dialog');
  if(!d){document.body.insertAdjacentHTML('beforeend','<dialog id="ths-auth-dialog" class="modal"><form id="ths-auth-form"></form></dialog>');d=$('#ths-auth-dialog');}
  $('#ths-auth-form').innerHTML=`<div class="modal-head"><h2>在同花顺官方页面只读授权</h2><button type="button" class="icon-button close" aria-label="关闭">×</button></div><p class="help">1. 点击下方按钮打开同花顺投资账本官方授权页并登录。<br>2. 确认授予只读查询权限（tools.read）后，浏览器会自动跳回本页完成连接；同花顺或海通交易密码全程不经过本软件。<br>3. 授权后可读取国泰海通等已绑定账本的人民币可用现金、A 股、场内 ETF 和港股通持仓（HKD 原币价格与成本）。</p><a class="button primary" target="_blank" rel="noopener noreferrer" href="${esc(result.url)}">打开同花顺官方授权页 ↗</a><details class="section-space"><summary>未自动跳回？手动粘贴回调URL完成</summary><label class="section-space">授权后的完整回调URL<input name="callback_url" type="password" autocomplete="off" required placeholder="${esc(result.redirect_uri)}?code=…&state=…"></label><div class="form-error" role="alert"></div><div class="modal-actions"><button type="submit" class="button primary">手动完成授权</button></div></details>`;
  d.showModal();
}

try{
  const thsOauthChannel=new BroadcastChannel('jiefolio-oauth');
  thsOauthChannel.addEventListener('message',async event=>{
    if(event.data?.type!=='ths_ledger_authorized')return;
    $('#ths-auth-dialog')?.close();
    invalidateConnectionRead();
    try{
      await api('/api/connections/fetch',{provider:'ths_ledger'});
      invalidateConnectionRead();
      await connectionsPage(true);
      toast('同花顺投资账本已授权并读取最新持仓预览');
    }catch(e){
      await connectionsPage(true);
      toast('同花顺投资账本已授权：'+(e.message||'可点击获取持仓'));
    }
  });
}catch(_){}

document.addEventListener('click',async event=>{
  const b=event.target.closest('button');if(!b)return;
  if(b.dataset.connectionConfig)return openConnectionConfig(b.dataset.connectionConfig);
  if(b.dataset.connectionTest||b.dataset.connectionFetch||b.hasAttribute('data-connection-auth')||b.hasAttribute('data-connection-ths-auth')||b.dataset.connectionDiff||b.dataset.connectionUnlink){
    const release=busyControl(b);
    try{
      if(b.dataset.connectionTest){const r=await api('/api/connections/test',{provider:b.dataset.connectionTest});toast(r.message);await connectionsPage(true);}
      else if(b.dataset.connectionFetch){const r=await api('/api/connections/fetch',{provider:b.dataset.connectionFetch});invalidateConnectionRead();await connectionsPage(true);if(r.committed&&typeof refresh==='function')await refresh({background:true});toast(r.message||'已读取外部持仓；尚未接管本地账户');}
      else if(b.hasAttribute('data-connection-auth'))await openSchwabAuthorization();
      else if(b.hasAttribute('data-connection-ths-auth'))await openThsLedgerAuthorization();
      else if(b.dataset.connectionDiff){const f=b.closest('form'),p=await api('/api/connections/preview',{snapshot_id:b.dataset.connectionDiff,account_id:field(f,'account_id').value});if(!p.account_id)throw new Error('请先选择本地账户');if(p.blocked)throw new Error(p.error||'未能核实完整持仓，请核对');$('.connection-difference',f).textContent=`将接管此账户现有可替换 ${p.existing_count} 项、${(p.existing_total==null?'待估值':money(p.existing_total))}，替换为 ${p.positions.length} 项、${p.total_cny==null?'待核对':money(p.total_cny)}${connectionPreservedNote(p)}。请核对是否为同一个真实账户。`;}
      else if(b.dataset.connectionUnlink){if(!confirm('停止自动同步并解除关联？现有持仓、历史与流水都会保留。'))return;await api('/api/connections/unlink',{provider:b.dataset.connectionUnlink,external_id:b.dataset.externalId});await finishWrite(null,'已解除关联，原持仓与流水已保留');}
    }catch(e){toast(e.message,'error');}finally{release();}
  }
});

document.addEventListener('submit',event=>{
  const form=event.target;
  if(form.id==='connection-config-form')return submit(form,async()=>{await api('/api/connections/save',formData(form));form.reset();$('#connection-config-dialog').close();await connectionsPage(true);toast('配置已保存；可稍后补密钥并测试');});
  if(form.id==='connection-auth-form')return submit(form,async()=>{await api('/api/connections/schwab/finish',formData(form));form.reset();$('#connection-auth-dialog').close();await connectionsPage(true);toast('嘉信授权已保存，可获取持仓');});
  if(form.id==='ths-auth-form')return submit(form,async()=>{await api('/api/connections/ths_ledger/finish',formData(form));form.reset();$('#ths-auth-dialog').close();invalidateConnectionRead();await connectionsPage(true);toast('同花顺投资账本只读授权已保存，可获取持仓');});
  if(form.id==='connection-sources-form')return submit(form,async()=>{await api('/api/connections/sources',formData(form));connectionFormClean(form);await finishWrite(null,'行情来源已保存，下次更新生效');});
  if(form.id==='connection-import-form')return submit(form,async()=>{const f=field(form,'file').files[0];if(!f)throw new Error('请选择文件');let text=await f.text();if(text.includes('\ufffd'))text=new TextDecoder('gb18030').decode(await f.arrayBuffer());await api('/api/connections/import',{...formData(form),csv:text,file:undefined});connectionFormClean(form);await connectionsPage(true);toast('已生成持仓预览，尚未改变本地资产');});
  if(form.classList.contains('connection-apply-form'))return submit(form,async()=>{
    const result=await api('/api/connections/apply',{...formData(form),snapshot_id:form.dataset.snapshot});
    invalidateConnectionRead();connectionFormClean(form);
    await finishWrite(result,'本期持仓已接管，历史数据保留，资金流请继续核对');
  });
});

document.addEventListener('change',event=>{
  const el=event.target;
  if(el.closest('#connection-import-form')&&el.name==='provider'){
    const form=el.closest('form');
    if(['ant','qieman'].includes(el.value)){field(form,'kind').value='fund';field(form,'currency').value='CNY';}
    else if(el.value==='cmb'){field(form,'kind').value='wealth';field(form,'currency').value='CNY';}
    else if(el.value==='schwab_file'){field(form,'kind').value='stock';field(form,'currency').value='USD';}
    else field(form,'kind').value='stock';
  }
  if(el.closest('.connection-apply-form')&&el.name==='account_id'){const f=el.closest('form');field(f,'confirmed').checked=false;$('.connection-difference',f).textContent='账户已变化，请重新核对本地差异并确认。';}
});

function decorateProductProfile(p){
  if(!p)return;
  const a=p.analyst_target||{};
  if(p.pe_ttm!=null||p.pb!=null||a.average!=null){
    $('#product-content').insertAdjacentHTML('beforeend',`<div class="subpanel section-space"><h3>平台估值与分析师参考</h3><div class="mini-row"><span>PE TTM / PB</span><strong>${p.pe_ttm==null?'—':fmt(p.pe_ttm)} / ${p.pb==null?'—':fmt(p.pb)}</strong></div><div class="mini-row"><span>分析师平均目标价<small class="asset-code">${esc(a.update_time_str||'')} · ${a.total==null?'人数未知':fmt(a.total,0)+'位分析师'}</small></span><strong>${optionalMoney(a.average,activeProduct.data.currency)}</strong></div><div class="mini-row"><span>目标价最低 / 最高</span><strong>${optionalMoney(a.lowest)} / ${optionalMoney(a.highest)}</strong></div><p class="help">平台研究数据是参考，与「我的买入目标价」分别保存，不视为确定回报。</p></div>`);
  }
  if(p.dividend_calendar?.length){
    $('#product-content').insertAdjacentHTML('beforeend',`<h3 class="section-space">平台公告派息日程</h3><p class="help">按官方接口返回的分配方案展示，保留预案/实施状态。未知每股金额不猜测、不自动记入现金。</p><div class="table-wrap"><table><thead><tr><th>公告日</th><th>方案 / 状态</th><th>除息日</th><th>登记日</th><th>派息日</th></tr></thead><tbody>${p.dividend_calendar.map(e=>`<tr><td>${esc(e.pub_date||'—')}</td><td>${esc(e.statement||'—')}<span class="asset-code">${esc(e.process||'进展未提供')}</span></td><td>${esc(e.ex_date||'—')}</td><td>${esc(e.record_date||'—')}</td><td>${esc(e.pay_date||'—')}</td></tr>`).join('')}</tbody></table></div>`);
  }
  if(p.calendar_error)$('#product-content').insertAdjacentHTML('beforeend',`<p class="help">派息日程：${esc(p.calendar_error)}</p>`);
};

const personalClock=value=>value?value.replace('T',' ').replace(/\+08:00$/,''):'未取得';
function personalPortfolioMarkup(s) {
  if (!s) return '';
  const button=(id,text)=>`<button type="button" class="button" data-snap-action="${id}">${text}</button>`;
  const single=personalSyncActive(s);
  const phase=s.disconnect_only?'入口停用 · 可断开':!s.authorized?'未授权':!s.bound?'已授权 · 待核对':!s.matches?'原关联已变化':s.enabled?'已启用':'已绑定 · 同步关闭';
  return `<section class="panel section-space" id="personal-portfolio">
    <div class="panel-head"><h2>嘉信 · SnapTrade Personal</h2><span class="pill">${phase}</span></div>
    <p class="help">${single?'持仓与美元现金仅从 SnapTrade 只读获取。数据过旧或读取失败时保留原值。':'仅关联已由 thinkorswim 托管的同一嘉信账户。请先核对持仓和现金，再决定是否启用。'}不能交易或强制刷新券商数据。</p>
    <p>${s.account?'当前托管账户 · '+esc(s.account):'此功能需要已有兼容的嘉信账户关联。'}</p>
    <p class="help">立即同步只更新本账户，不改变定时计划。持仓与余额须在同日，最多相差 5 分钟。时间不同或净资产疑似滞后时会复读，两次读取的账户、证券、股数、成本和美元现金须一致。每次差额上限为券商净资产的 1%，最低为 1 美元。月结自动核验会按同一标准复核两次记录。</p>
    ${single&&s.positions_as_of?`<p>SnapTrade 日常复读 · 持仓 ${esc(personalClock(s.positions_as_of))} · 余额 ${esc(personalClock(s.balances_as_of))}（北京时间）</p>
      <p class="help">${Number.isFinite(s.reconciliation_difference_native)?'持仓与现金合计减券商净资产为 '+esc(s.reconciliation_difference_native.toLocaleString('zh-CN',{signDisplay:'exceptZero',minimumFractionDigits:2,maximumFractionDigits:10}))+' 美元。':''}按复读原价和实际现金估值，未补差额。月结时将严格核验。</p>`:single&&s.applied_at?`<p>现有记录来源 · ${s.applied_source==='snaptrade'?'SnapTrade':'thinkorswim'} · ${esc(connectionTime(s.applied_at))}（北京时间）</p>`:''}
    ${single&&s.verified_at?`<p>最近读取 ${esc(personalClock(s.checked_read_at))} · 核验 ${esc(personalClock(s.verified_at))} · 写入持仓 ${esc(personalClock(s.written_at))}</p>`:''}
    ${s.message?`<p role="status">最近同步尝试 ${esc(connectionTime(s.last_attempt))} · ${esc(s.message)}</p>`:''}
    <div class="connection-actions">
    ${single?button('review','立即只读复核'):''}
    ${single?'<button type="button" class="button primary" data-snap-action="sync">立即同步日常估值</button>':''}
    ${!s.authorized&&s.account_id?button('start','前往 SnapTrade 只读授权'):''}
    ${!s.disconnect_only&&s.authorized&&!s.bound&&s.account_id?button('discover','选择只读账户'):''}
    ${!s.disconnect_only&&s.bound&&s.matches&&!s.enabled?button('enable','开启同步'):''}
    ${s.authorized?button('disconnect','断开 SnapTrade'):''}</div>
    ${single?`<div role="status" data-snap-review data-live-retain data-live-key="review-${esc(s.version)}-${esc(s.last_attempt||'')}"></div>`:''}
    <div data-snap-preview data-live-retain></div>
  </section>`;
}

async function reviewPersonal(button,data){
  const panel=$('[data-snap-review]'),identity=connectionIdentityEpoch(),epoch=connectionPageEpoch;
  if(!panel||panel.pending)return;
  const current=()=>panel.isConnected&&identity===connectionIdentityEpoch()&&epoch===connectionPageEpoch
    &&data.version===connectionState?.snaptrade?.version&&personalSyncActive(connectionState.snaptrade);
  panel.pending=true;const release=busyControl(button);
  panel.textContent='正在按日常条件只读复核，必要时再读一次，不入账…';
  try{
    const result=await api('/api/connections/snaptrade/review',data);
    if(!current())return;
    // Source clocks are normalized on the server. Preserve fractional seconds.
    const rows=result.rounds.map((r,i)=>`<p class="help">${i?'复读':'首读'}（北京时间） · 持仓 ${esc(personalClock(r.positions_as_of))} · 余额 ${esc(personalClock(r.balances_as_of))}</p>`);
    toast(result.passed?'只读复核通过，未入账':'只读复核未通过，未入账');
    panel.innerHTML=`<p><strong>只读复核${result.passed?'通过':'未通过'} · ${result.repeated?'已复读':'未复读'}</strong> · ${esc(result.message)}。本次未入账，不改变同步计划。</p>`+rows.join('');
  }catch{
    if(current())panel.textContent='只读复核未完成，请核对会话、账户关联和授权后重试。本次未入账。';
  }finally{panel.pending=false;release();}
}

document.addEventListener('click',async e=>{
  const button=e.target.closest('[data-snap-action]');
  if(!button)return;
  const action=button.dataset.snapAction, s=connectionState?.snaptrade;
  if(!s)return;
  const preview=$('[data-snap-preview]');
  const data={version:s.version,account_id:s.account_id};
  if(action==='review')return reviewPersonal(button,data);
  if(action==='preview'){
    data.choice=$('select',preview).value;
    if(!data.choice)return toast('请选择对应的嘉信只读账户');
  }
  if(action==='bind'){
    data.ticket=button.dataset.ticket;
    if(!confirm('确认预览与「'+s.account+'」是同一真实嘉信账户？仅保存对应关系，预览不入账，同步仍关闭。'))return;
    data.confirmed=true;
  }
  if(action==='enable'){
    if(!confirm('确认「'+s.account+'」仅从 SnapTrade 更新？立即同步、定时和补查仅在同日相差不超过 5 分钟且复读核对通过时接受异时数据。复读差额上限为净资产的 1%，最低为 1 美元。月结自动核验按同一标准严格对账。失败保留原值。'))return;
    data.confirmed=true;
  }
  if(action==='disconnect'){
    if(!confirm('删除本地 SnapTrade 令牌和绑定？保留现有持仓，后续请手工核对持仓。平台授权需在 SnapTrade 另行撤销。'))return;
    data.confirmed=true;
  }
  const release=busyControl(button);
  try {
    const result=await api('/api/connections/snaptrade/'+action,data);
    if(action==='sync'){
      const identity=connectionIdentityEpoch();
      invalidateConnectionRead();
      await connectionsPage(true);
      if(identity!==connectionIdentityEpoch())return;
      if(result.committed)await refresh({background:true,committed:true});
      if(identity===connectionIdentityEpoch())toast(result.warning||result.message);
      return;
    }
    if(action==='start'){location.assign(result.url);return;}
    if(action==='discover'){
      preview.innerHTML=`<label>只读账户（标识末四位）<select><option value="">请选择</option>${result.choices.map(c=>`<option value="${esc(c.key)}">${esc(c.label)}</option>`).join('')}</select></label>
        <button class="button" data-snap-action="preview">只读预览</button>`;
      return;
    }
    if(action==='preview'){
      const selected=$('select',preview).selectedOptions[0].textContent;
      preview.innerHTML=`<h3>${esc(selected)} → ${esc(result.account)}</h3>
       <p class="help">持仓来源时间 ${esc(connectionTime(result.positions_as_of))} · 余额来源时间 ${esc(connectionTime(result.balances_as_of))}（北京时间）。两项独立读取。</p>
       <p role="status">${result.matching_clocks?'两项来源时间相同。':'持仓与余额时间不同。'}本次仅供预览，不入账。启用后立即同步、定时和补查会重新读取并核验，跨日、相差超过 5 分钟或复读未通过时保留原值。</p>
       <div class="table-wrap"><table><thead><tr><th>标的</th><th>份额</th><th>单价 / 现金（USD）</th></tr></thead><tbody>${result.positions.map(row=>`<tr><td>${esc(row.symbol||'美元现金')}</td><td>${esc(row.quantity)}</td><td>${esc(row.price)}</td></tr>`).join('')}</tbody></table></div>
       <p>来源报告额 ${esc(result.total)} USD · 项目统一估值 ${esc(result.project_total)} USD。若无法确认是同一账户，请勿绑定。</p>
       <button class="button" data-snap-action="bind" data-ticket="${esc(result.ticket)}">确认对应账户，仅绑定</button>`;
      return;
    }
    toast(({bind:'账户已绑定，同步仍关闭',enable:'同步已开启',disconnect:'已断开连接'})[action]);
    preview.replaceChildren();
    invalidateConnectionRead();
    await connectionsPage(true);
  } catch(error) {toast(error.message);}
  finally{release();}
});
