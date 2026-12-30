'use strict';
let productsSection='discovery',fundDiscoveryData=null,fundDiscoveryFetching=false,fundDiscoveryFetched=0,fundDiscoveryCategory='short_bond',fundDiscoverySearch='',fundDiscoveryRankedOnly=false,fundDiscoveryScope='all',fundDiscoveryError='',fundDiscoveryPending=false,fundDiscoveryTimer=null,fundDiscoveryWindow=1,fundDiscoveryDataWindow=1,fundDiscoveryRequest=0,fundDiscoveryLoadingWindow=null;
let fundDiscoveryCompare=[],fundValuationWindow='5y',productDiscoveryKind='dividend';
const fundDiscoveryShareChoices={};
const bondCategoryNames={short_bond:'短债 / 中短债',intermediate_bond:'中长期纯债',fixed_plus:'固收+',bond_index:'债券指数',unknown:'类型待核验'};
const discoveryNumber=v=>typeof v!=='boolean'&&v!==''&&v!=null&&Number.isFinite(Number(v));
const discoveryPct=(v,d=2)=>discoveryNumber(v)?`${Number(v)>0?'+':''}${fmt(Number(v)*100,d)}%`:'—';
const discoveryDrawdown=v=>discoveryNumber(v)?`${Number(v)===0?'':'−'}${fmt(Math.abs(Number(v))*100,2)}%`:'—';
const discoveryList=v=>Array.isArray(v)?v.filter(Boolean):v?[String(v)]:[];
function discoveryFundWatches(){return watchItems.filter(w=>typeof isDiscoveryFundWatch==='function'&&isDiscoveryFundWatch(w));}
function discoveryWatchForCode(code){return discoveryFundWatches().filter(w=>w.symbol===code).sort((a,b)=>Number(b.active)-Number(a.active))[0];}
function discoveryFunds(){
 const rows=[...(fundDiscoveryData?.items||[]),...(fundDiscoveryData?.unranked||[])].map(f=>({...f,watch_records:[]}));
 for(const watch of discoveryFundWatches()){
  let row=rows.find(f=>f.code===watch.symbol||(f.share_classes||[]).some(s=>s.code===watch.symbol));
  if(!row){row={code:watch.symbol,name:watch.name,category:'unknown',score:null,rankable:false,_watch_only:true,metrics:{nav_date:watch.profile?.quote_date},share_classes:[{code:watch.symbol,name:watch.name}],rank_issues:['自选资料尚未形成当前窗口的可核验债基评分'],watch_records:[]};rows.push(row);}
  row.watch_records.push(watch);
 }
 return rows;
}
function discoveryFund(code){return discoveryFunds().find(x=>x.code===code||(x.share_classes||[]).some(c=>c.code===code));}
function productWorkspaceMarkup(){
  if(productsSection==='watch')productsSection='discovery';
  return `<div class="products-tabs" role="tablist" aria-label="产品研究"><button id="products-tab-discovery" role="tab" aria-controls="products-discovery" aria-selected="${productsSection==='discovery'}" tabindex="${productsSection==='discovery'?0:-1}" data-products-section="discovery">统一排行榜<span>${watchItems.filter(w=>w.active).length}项已收藏</span></button><button id="products-tab-dividends" role="tab" aria-controls="products-dividends" aria-selected="${productsSection==='dividends'}" tabindex="${productsSection==='dividends'?0:-1}" data-products-section="dividends">分红记录</button></div><section id="products-discovery" role="tabpanel" aria-labelledby="products-tab-discovery" ${productsSection==='discovery'?'':'hidden'}><div class="unified-products-toolbar"><p>同类按分数统一排名，收藏与持仓标记不影响分数和名次。</p><div><button class="button" data-action="product-sync">↻ 更新产品数据</button><button class="button primary" data-action="add-watch">＋ 添加标的</button></div></div>${productDiscoveryWorkspaceMarkup()}${typeof otherWatchWorkspaceMarkup==='function'?otherWatchWorkspaceMarkup():''}</section><section id="products-dividends" role="tabpanel" aria-labelledby="products-tab-dividends" ${productsSection==='dividends'?'':'hidden'}>${productDividendsMarkup()}</section>`;
}
function productDiscoveryWorkspaceMarkup(){
 return `<div class="discovery-asset-tabs" role="group" aria-label="产品发现类别"><button type="button" data-discovery-kind="dividend" aria-pressed="${productDiscoveryKind==='dividend'}">股票 / 红利</button><button type="button" data-discovery-kind="fund" aria-pressed="${productDiscoveryKind==='fund'}">基金 / 债基</button></div><section id="fund-discovery-panel" ${productDiscoveryKind==='fund'?'':'hidden'}>${fundDiscoveryMarkup()}</section><section id="dividend-discovery-panel" ${productDiscoveryKind==='dividend'?'':'hidden'}>${typeof dividendDiscoveryMarkup==='function'?dividendDiscoveryMarkup():''}</section>`;
}
function setProductDiscoveryKind(kind){
 if(!['fund','dividend'].includes(kind))return;productDiscoveryKind=kind;
 for(const name of ['fund','dividend']){const panel=$('#'+(name==='fund'?'fund':'dividend')+'-discovery-panel');if(panel)panel.hidden=name!==kind;const button=$('[data-discovery-kind="'+name+'"]');if(button)button.setAttribute('aria-pressed',String(name===kind));}
 if(kind==='fund')loadFundDiscovery();else if(typeof loadDividendDiscovery==='function')loadDividendDiscovery();
}

function productDividendsMarkup(){
  const sleeve=state.dividend_sleeve,receipts=(state.ledger||[]).filter(l=>l.kind==='dividend').sort((a,b)=>String(b.date).localeCompare(String(a.date)));
  const products=[],seen=new Set();
  for(const p of state.positions||[]){if(!p.symbol||p.asset_class==='cash')continue;const key=`${p.symbol}|${p.currency}`;if(seen.has(key))continue;seen.add(key);products.push({...p,detailSource:'position'});}
  for(const w of watchItems.filter(w=>w.active)){const key=`${w.symbol}|${w.currency}`;if(seen.has(key))continue;seen.add(key);products.push({...w,detailSource:'watch'});}
  return `<div class="notice">公告派息与实际到账分开核对。打开产品档案可登记分红公告及已核实的到账记录。 <button type="button" class="text-button" data-dividend-discover>查看红利股票榜 →</button></div><div class="cards"><article class="card hero"><div class="metric-label">红利股票 / ETF策略仓</div><div class="metric">${pct(sleeve.weight)}</div><div class="metric-note">${money(sleeve.value)} · 股票类的子集</div></article><article class="card"><div class="metric-label">红利策略目标</div><div class="metric">${fmt(sleeve.target_percent,1)}<span class="unit">%</span></div><div class="metric-note">${sleeve.confirmed?'已确认':'尚未确认'} · 配置缺口 ${money(sleeve.gap)}</div></article></div><article class="panel"><div class="panel-head"><div><h2>已记录分红 / 利息流水</h2><p>仅列出已入账记录，完整性以账户核对为准</p></div><button class="text-button" data-go="ledger">全部收支 →</button></div><div class="table-wrap"><table><thead><tr><th>日期</th><th>账户 / 备注</th><th class="numeric">到账金额</th></tr></thead><tbody>${receipts.map(l=>`<tr data-live-key="dividend-${esc(l.id)}"><td>${esc(l.date)}</td><td>${esc((state.accounts||[]).find(a=>a.id===l.account_id)?.name||'—')}<span class="asset-code">${esc(l.note||l.description||'分红 / 利息')}</span></td><td class="numeric">${fmt(l.amount)} ${esc(l.currency)}</td></tr>`).join('')||'<tr><td colspan="3" class="empty">尚无已记录的分红或利息到账。</td></tr>'}</tbody></table></div></article><article class="panel section-space"><div class="panel-head"><div><h2>按产品核对公告与到账</h2><p>历史股息率不代表未来派息</p></div></div><div class="dividend-product-list">${products.map(p=>`<button class="dividend-product" ${p.detailSource==='position'?'data-position-detail':'data-watch-detail'}="${esc(p.id)}"><span>${esc(p.identity?.display_name||p.name)}<small>${esc(p.symbol)} · ${esc(p.currency)}</small></span><span>查看档案 →</span></button>`).join('')||'<p class="help">添加自选或持仓后，在这里查看产品分红档案。</p>'}</div></article>`;
}
function setProductsSection(section){
  if(section==='watch')section='discovery';
  if(!['discovery','dividends'].includes(section))return;productsSection=section;
  for(const name of ['discovery','dividends']){const panel=$(`#products-${name}`),tab=$(`#products-tab-${name}`);if(panel)panel.hidden=name!==section;if(tab){tab.setAttribute('aria-selected',String(name===section));tab.tabIndex=name===section?0:-1;}}
  if(section==='discovery')setProductDiscoveryKind(productDiscoveryKind);
}
function marketDiscoveryMarkup(){
  const m=fundDiscoveryData?.market;
  const items=Array.isArray(m?.items)?m.items:[];
  return `<article class="panel discovery-market"><div class="panel-head"><div><h2>债市环境</h2><p>${esc(m?.date||'待获取')} ${m?.source?'· '+esc(m.source):''}</p></div><span class="pill ${m?.available&&!m?.stale?'':'amber'}">${m?.stale?'数据日期偏旧':m?.available?'市场观察':'数据待更新'}</span></div>${items.length?`<div class="discovery-market-values">${items.map(x=>`<div><span>${esc(x.label)}</span><strong>${discoveryNumber(x.value)?fmt(x.value,x.unit==='bp'?1:3):esc(x.value??'—')}<small>${esc(x.unit||'')}</small></strong><p>${esc(x.note||'')}</p></div>`).join('')}</div>`:'<p class="help">收益率曲线与期限利差将在数据取得后显示。</p>'}<p class="help discovery-market-note">${esc(m?.note||'结合利率与期限利差观察债市，产品排名单独比较历史表现。')}${m?.error?' '+esc(m.error):''}${m?.source_url?` <a href="${esc(safeDiscoveryURL(m.source_url))}" target="_blank" rel="noopener noreferrer">曲线来源 ↗</a>`:''}</p></article>`;
}
function discoveryMarketContextMarkup(){
  if(!fundDiscoveryData?.market_context)return '';
  return `<article id="fund-market-context" class="panel discovery-market-context">${discoveryMarketContextInnerMarkup()}</article>`;
}
function discoveryOwnSource(source){
  const text=typeof source==='string'?source:[source?.id,source?.provider,source?.name,source?.label,source?.source_url,source?.url].filter(Boolean).join(' ');
  return !/banma_reference|huyuming09-collab|班马/i.test(text);
}
function discoveryMarketContextInnerMarkup(){
  const context=fundDiscoveryData?.market_context||{},valuations=discoveryList(context.valuations);
  return `<details id="fund-market-context-fold" class="fund-market-context-fold"><summary class="panel-head"><div><h2>市场估值观察</h2><p>${valuations[0]?esc(valuations[0].name||valuations[0].code)+' '+(['pe','pe_ttm'].includes(valuations[0].metric)?'PE':esc(valuations[0].metric||'估值'))+' '+(discoveryNumber(valuations[0].value)?fmt(valuations[0].value,2):'—'):'中证原始估值序列 · 历史分位在本地计算'}</p></div><span class="pill">展开来源与读数 ↓</span></summary><div class="fund-market-context-body"><section class="fund-valuation-section"><div class="fund-market-subhead"><h3>中证指数估值位置</h3><div class="fund-valuation-window" role="group" aria-label="估值回看窗口">${['1y','3y','5y'].map(window=>`<button type="button" data-fund-valuation-window="${window}" class="${fundValuationWindow===window?'active':''}" aria-pressed="${fundValuationWindow===window}">${window.slice(0,-1)}年</button>`).join('')}</div></div><p class="fund-market-context-note">基于中证原始序列计算历史位置。分位越低，表示当前估值在该指数自身历史中相对较低；不直接代表买入机会。</p>${valuations.length?`<div class="fund-valuation-list">${valuations.map(discoveryValuationMarkup).join('')}</div>`:'<p class="help">尚未取得可核验的指数估值序列，历史分位暂缺。</p>'}</section><details class="fund-market-context-sources"><summary>市场数据来源与更新状态</summary>${discoveryList(context.sources).filter(discoveryOwnSource).map(source=>`<div><strong>${esc(source.name||source.label||source.id||'市场数据来源')}</strong><span>${esc(discoverySourceStatus(source.status))} · 基准 ${esc(source.as_of||'未提供')} · 最近检查 ${esc(source.checked_at?.replace('T',' ').slice(0,16)||'未提供')}</span>${source.error?`<p>${esc(source.error)}</p>`:''}${source.source_url?`<a href="${esc(safeDiscoveryURL(source.source_url))}" target="_blank" rel="noopener noreferrer">来源 ↗</a>`:''}</div>`).join('')||'<p>来源详情见各项原始数据链接。</p>'}</details></div></details>`;
}

function discoveryValuationMarkup(index){
  const window=index.windows?.[fundValuationWindow]||{},percentile=window.percentile??index.percentiles?.[fundValuationWindow],count=window.sample_count??index.sample_count,available=discoveryNumber(percentile),tone=available?(percentile<=20?'low':percentile>=80?'high':'middle'):'';
  const method=['pe','pe_ttm'].includes(index.metric)?'PE':index.metric==='pb'?'PB':index.metric||'估值';
  const note=index.note||(['pe','pe_ttm'].includes(index.metric)?'盈利计算口径待核验':'');
  return `<article class="fund-valuation-item ${tone}"><div><strong>${esc(index.name||index.code)}</strong><small>${esc(index.code||'')} · ${esc(method)} ${discoveryNumber(index.value)?fmt(index.value,2):'—'}</small><span>来源日期 ${esc(index.as_of||'待核验')}${index.stale?' · 日期偏旧或更新失败':''}</span></div><div class="fund-valuation-reading"><strong>${available?fmt(percentile,1)+'%':'—'}</strong><small>${fundValuationWindow.slice(0,-1)}年历史分位</small></div><p>${available?'历史位置 '+(percentile<=20?'相对较低':percentile>=80?'相对较高':'处于中间区间'):'窗口历史不足，暂不计算分位'}${count!=null?' · '+esc(count)+'个样本':''}${window.complete===false?' · 窗口覆盖不足':''}${window.start&&window.end?' · '+esc(window.start)+' 至 '+esc(window.end):''}${index.error?' · '+esc(index.error):''}${note?' · '+esc(note):''}</p>${index.source_url?`<a href="${esc(safeDiscoveryURL(index.source_url))}" target="_blank" rel="noopener noreferrer">中证来源 ↗</a>`:''}</article>`;
}

function safeDiscoveryURL(value){try{const u=new URL(value,location.origin);return ['https:','http:'].includes(u.protocol)?u.href:'#';}catch{return '#';}}
function discoveryFitMarkup(){
  const fit=fundDiscoveryData?.fit;
  if(!fit)return '';
  const f=fit[fundDiscoveryCategory]||discoveryFunds().find(x=>x.category===fundDiscoveryCategory)?.fit||fit;
  return `<div class="discovery-fit"><div><span class="pill">与你的配置</span><strong>${esc(f.label||'结合目标仓位观察')}</strong><span>${esc(f.note||'')}</span></div><button class="text-button" data-go="allocation">查看资产配置 →</button></div>`;
}
function discoveryWindowMetrics(f){
  const m=f?.metrics||{},years=Number(f?.window_years||fundDiscoveryData?.window_years||fundDiscoveryDataWindow||1);
  if(years!==fundDiscoveryWindow)return {return:null,drawdown:null,volatility:null};
  return {return:m.window_return??(fundDiscoveryWindow===1?m.return_1y:null),drawdown:m.window_max_drawdown??(fundDiscoveryWindow===1?m.max_drawdown:null),volatility:m.window_volatility??(fundDiscoveryWindow===1?m.volatility:null)};
}
function discoveryRankChangeMarkup(f){
  const c=f.rank_change;if(!c)return '';
  const names={new:'新上榜',up:'↑ '+Math.abs(Number(c.delta)||0),down:'↓ '+Math.abs(Number(c.delta)||0),same:'持平',incomparable:'较上期不可比'};
  if(!names[c.status])return '';
  return `<span class="fund-rank-change ${['up','down','new'].includes(c.status)?c.status:''}" title="${esc([c.previous_date?'对照 '+c.previous_date:'',c.reason].filter(Boolean).join(' · '))}">${esc(names[c.status])}</span>`;
}
function discoveryWindowBasis(){
  const label=`近${fundDiscoveryWindow}年`;
  if(fundDiscoveryCategory==='bond_index')return `${label}观察 · 统计日期见各产品`;
  if(!fundDiscoveryData||fundDiscoveryDataWindow!==fundDiscoveryWindow)return `${label} · 共同比较区间待读取`;
  const period=fundDiscoveryData.metadata?.category_windows?.[fundDiscoveryCategory];
  return period?.start&&period?.end?`${label}共同窗口 · ${period.start} 至 ${period.end}`:`${label} · 尚无共同比较区间`;
}
function discoveryRefreshRecord(){
  const attempt=fundDiscoveryData?.last_attempt_at,record=attempt||fundDiscoveryData?.updated_at;
  return record?`${attempt?'最近刷新尝试':'最近刷新记录'} ${record.replace('T',' ').slice(0,16)}`:'';
}
function fundDiscoveryMarkup(){
  const d=fundDiscoveryData,c=d?.coverage||{},busy=!!(d?.running||fundDiscoveryPending),all=discoveryFunds(),categoryItems=all.filter(x=>x.category===fundDiscoveryCategory),isIndex=fundDiscoveryCategory==='bond_index',ranked=categoryItems.filter(x=>x.rankable!==false&&discoveryNumber(x.score));
  const coverageText=`${c.ranked??all.filter(x=>discoveryNumber(x.score)).length} 只已评分 · ${c.pending??(d?.unranked||[]).length} 只待核验`;
  const refreshRecord=discoveryRefreshRecord();
  return `<div class="discovery-intro"><div><h2>先看市场，再选产品</h2><p>本地计算 · 可解释因子 · 人民币债基同类粗筛</p></div><button class="button primary" data-fund-refresh ${busy?'disabled':''}>${busy?'正在更新…':'↻ 更新榜单'}</button></div>${marketDiscoveryMarkup()}${discoveryMarketContextMarkup()}${discoveryFitMarkup()}<article class="panel discovery-ranking"><div class="panel-head"><div><h2>${isIndex?'债券指数观察':'基金本地历史表现榜'}</h2><p>${esc(discoveryWindowBasis())}</p>${refreshRecord?`<p>${esc(refreshRecord)}</p>`:''}</div><span class="pill">${isIndex?'独立观察 · 不评分':'同类排名'}</span></div><div class="discovery-category" role="group" aria-label="债基类别">${Object.entries(bondCategoryNames).filter(([key])=>key!=='unknown').map(([key,label])=>`<button class="${fundDiscoveryCategory===key?'active':''}" data-fund-category="${key}" aria-pressed="${fundDiscoveryCategory===key}">${esc(label)}</button>`).join('')}</div><div class="discovery-window-row"><div class="discovery-window" role="group" aria-label="排名观察窗口">${[1,3,5].map(years=>`<button type="button" data-fund-window="${years}" class="${fundDiscoveryWindow===years?'active':''}" aria-pressed="${fundDiscoveryWindow===years}">近${years}年</button>`).join('')}</div><p>${isIndex?'债指单列观察收益与风险，不与主动债基合并评分。':fundDiscoveryCategory==='fixed_plus'?'固收+单独比较，具体股票、可转债及信用暴露仍需核验。':'同币种、同类别、同一统计截止日比较。'}</p></div><div class="discovery-toolbar"><input id="fund-discovery-search" type="search" value="${esc(fundDiscoverySearch)}" aria-label="搜索债基名称或代码" placeholder="搜索基金名称或代码"><label ${isIndex?'hidden':''}><input id="fund-discovery-ranked" type="checkbox" ${fundDiscoveryRankedOnly?'checked':''}>只看已评分</label><select id="fund-discovery-scope" aria-label="基金榜单范围">${[['all','全部候选'],['watched','只看收藏'],['archived','已归档']].map(([value,label])=>`<option value="${value}" ${fundDiscoveryScope===value?'selected':''}>${label}</option>`).join('')}</select><span>${coverageText}</span></div>${busy?`<div class="discovery-progress" role="status"><i></i><span>正在获取公开档案与历史净值${c.processed!=null&&c.total!=null?' · '+c.processed+' / '+c.total:''}，保留已有结果</span></div>`:''}${fundDiscoveryError||d?.error?`<div class="notice amber" role="status">${esc(fundDiscoveryError||d.error)}${all.length?' · 保留上次有效结果':''}</div>`:''}${discoveryFunnelMarkup()}<div id="fund-compare-area">${discoveryCompareMarkup()}</div><div id="fund-discovery-results">${fundDiscoveryResultsMarkup()}</div><div class="discovery-coverage">${isIndex?`当前类别 ${categoryItems.length} 只观察产品`:ranked.length?`当前类别 ${ranked.length} 只可评分`:'当前类别尚无可评分产品'}${c.universe?' · 公开目录 '+fmt(c.universe,0)+' 只':''}。排名仅覆盖已取得并通过核验的数据。${d?.schedule?'<br>'+esc(d.schedule):''}</div><div class="discovery-add"><div><strong>补充你关注的基金</strong><span>输入六位代码，获取资料后纳入候选核验</span></div><form id="fund-discovery-add"><input name="code" aria-label="待核验基金代码" inputmode="numeric" pattern="[0-9]{6}" maxlength="6" placeholder="六位基金代码" required><button class="button" type="submit" ${busy?'disabled':''}>获取并核验</button></form></div>${discoverySourcesMarkup()}${discoveryMethodMarkup()}</article>`;
}
function fundDiscoveryResultsMarkup(){
  if(fundDiscoveryDataWindow!==fundDiscoveryWindow||!fundDiscoveryData)return `<div class="discovery-empty" role="status"><h3>${fundDiscoveryError?'暂时无法读取后台结果':'正在读取后台已保存结果'}</h3><p>近${fundDiscoveryWindow}年窗口仅展示后台已有资料，打开页面不会启动更新。</p></div>`;
  const all=discoveryFunds(),query=fundDiscoverySearch.trim().toLowerCase(),isIndex=fundDiscoveryCategory==='bond_index';
  const selected=all.filter(x=>fundDiscoveryScope==='watched'?x.watch_records?.some(w=>w.active):fundDiscoveryScope==='archived'?x.watch_records?.some(w=>!w.active):!x._watch_only||x.watch_records?.some(w=>w.active)).filter(x=>x.category===fundDiscoveryCategory||(!fundDiscoveryRankedOnly&&!isIndex&&x.category==='unknown')).filter(x=>!query||`${x.name} ${x.code} ${(x.share_classes||[]).map(s=>s.code+' '+s.name).join(' ')}`.toLowerCase().includes(query)).filter(x=>isIndex||!fundDiscoveryRankedOnly||discoveryNumber(x.score));
  const ranked=isIndex?selected:selected.filter(x=>discoveryNumber(x.score)).sort((a,b)=>Number(b.score)-Number(a.score)||String(a.code).localeCompare(String(b.code))),unranked=isIndex?[]:selected.filter(x=>!discoveryNumber(x.score));
  if(!selected.length){const hasData=all.length>0,running=fundDiscoveryData.running||fundDiscoveryPending;return `<div class="discovery-empty"><div>⌕</div><h3>${hasData?'暂无符合筛选的产品':running?'后台正在更新榜单':'后台尚未生成榜单结果'}</h3><p>${hasData?'调整搜索或类别，或补充你关注的基金代码。':running?'结果保存后会在这里显示。':'可等待定时更新或手动更新；新增代码可使用下方“获取并核验”。'}</p>${!hasData?'<button class="button" data-fund-refresh '+(running?'disabled':'')+'>手动更新榜单</button>':''}</div>`;}
  return `${ranked.length?`<div class="fund-rank-heading"><span>基金 / ${isIndex?'观察口径':'入选理由'}</span><span>近${fundDiscoveryWindow}年累计回报</span><span>近${fundDiscoveryWindow}年最大回撤</span><span>${isIndex?'观察状态':'历史表现分'}</span><span></span></div><div class="fund-rank-list">${ranked.map(fundRankRowMarkup).join('')}</div>`:''}${unranked.length?`<details id="fund-pending-list" class="fund-pending" open><summary>暂未评分 <span>${unranked.length}</span><small>候选与收藏使用相同核验条件，资料不足时不填0分</small></summary><div>${unranked.map(fundRankRowMarkup).join('')}</div></details>`:''}`;
}
function discoveryFunnelMarkup(){
  const funnel=discoveryList(fundDiscoveryData?.funnel);if(!funnel.length)return '';
  return `<details class="discovery-funnel"><summary>筛选过程与覆盖 <span>${funnel.length} 个环节</span></summary><div>${funnel.map(step=>`<article><strong>${esc(step.label||step.name||({classification:'分类核验',history:'历史覆盖',peers:'同类样本'})[step.key||step.stage]||'资料核验')}</strong><span>${discoveryNumber(step.passed??step.remaining??step.count)?fmt(step.passed??step.remaining??step.count,0):'—'}${discoveryNumber(step.total)?' / '+fmt(step.total,0):''}</span><p>${esc(step.note||step.reason||'')}</p></article>`).join('')}</div></details>`;
}
function discoverySourceStatus(value){return ({active:'已取得',available:'已取得',ready:'已取得',ok:'已取得',unavailable:'暂不可用',requires_credentials:'待配置凭证',credentials_required:'待配置凭证',pending:'待获取',external_reference:'外部参考',missing:'待获取',error:'更新失败',stale:'日期偏旧',cached:'沿用旧值'})[value]||'状态待核验';}

function discoverySourcesMarkup(){
  const sources=discoveryList(fundDiscoveryData?.sources).filter(discoveryOwnSource),m=fundDiscoveryData?.metadata||{},version=fundDiscoveryData?.model_version||m.model_version;
  const quality=fundDiscoveryData?.data_quality;
  const qualityNotices=[];
  if(quality?.missing_ex_date_nav)qualityNotices.push(`${quality.missing_ex_date_nav} 个份额缺少可核验的除息日净值`);
  if(quality?.other_refresh_errors)qualityNotices.push(`${quality.other_refresh_errors} 个份额有其他资料更新错误`);
  return `<details class="discovery-sources"><summary>数据源、覆盖与版本 ${version?`<span>${esc(version)}</span>`:''}</summary><p>${esc(discoveryWindowBasis())}。分红、份额、期限与资料缺口分别核验。基金规模等披露数据以来源报告日为准，抓取日只说明最近读取时间。</p>${qualityNotices.length?`<p>${esc(qualityNotices.join(' · '))}。</p>`:''}${sources.length?`<div class="discovery-source-list">${sources.map(source=>typeof source==='string'?`<div>${esc(source)}</div>`:`<div><strong>${esc(source.name||source.label||source.id||'数据来源')} <small>${esc(discoverySourceStatus(source.status))}</small></strong><span>${source.report_date?'报告日 '+esc(source.report_date):'资料日期 '+esc(source.date||source.as_of||'见具体数据')}${source.coverage!=null?' · '+esc(source.coverage):''}${source.checked_at||source.fetched_at?' · 抓取/检查 '+esc((source.checked_at||source.fetched_at).replace('T',' ').slice(0,16)):''}</span><p>${esc(source.note||source.description||'')}</p>${source.url||source.source_url?`<a href="${esc(safeDiscoveryURL(source.url||source.source_url))}" target="_blank" rel="noopener noreferrer">来源 ↗</a>`:''}</div>`).join('')}</div>`:'<p>历史净值与基金档案来源见各产品展开信息；未取得的元数据不补造。</p>'}${m.universe_method?`<p>候选范围：${esc(m.universe_method)}</p>`:''}${m.candidate_limit!=null?`<p>候选数量上限：${esc(m.candidate_limit)}</p>`:''}${m.performance_basis?`<p>回报口径：${esc(m.performance_basis)}</p>`:''}</details>`;
}
function canCompareDiscoveryFund(f){const w=discoveryWindowMetrics(f);return f.category===fundDiscoveryCategory&&[w.return,w.drawdown,w.volatility].some(discoveryNumber);}
function discoveryCompareMarkup(){
  const funds=fundDiscoveryCompare.map(code=>discoveryFund(code)).filter(f=>f&&f.category===fundDiscoveryCategory);
  if(!funds.length)return '';
  const metricRows=[['近'+fundDiscoveryWindow+'年累计回报',f=>discoveryWindowMetrics(f).return,discoveryPct],['近'+fundDiscoveryWindow+'年最大回撤',f=>discoveryWindowMetrics(f).drawdown,discoveryDrawdown],['近'+fundDiscoveryWindow+'年年化波动',f=>discoveryWindowMetrics(f).volatility,v=>fmt(v*100,2)+'%']];
  if(fundDiscoveryCategory!=='bond_index')metricRows.push(['同类历史表现分',f=>f.score,v=>fmt(v,1)]);
  metricRows.push(['近'+fundDiscoveryWindow+'年卡玛',f=>f.metrics?.window_calmar,v=>fmt(v,2)],['最长回撤持续（天）',f=>f.metrics?.window_max_underwater_days,v=>fmt(v,0)],['季度同类平均分位',f=>f.metrics?.window_quarter_consistency,v=>fmt(v,1)+'%']);
  for(const [key,label] of [['management','管理费率 / 年'],['custody','托管费率 / 年'],['sales_service','销售服务费率 / 年']])metricRows.push([label,f=>f.fees?.[key],v=>fmt(v*100,2)+'%']);
  for(const [key,label] of [['stock_percent','股票占净资产'],['bond_percent','债券占净资产'],['cash_percent','现金占净资产']])metricRows.push([label,f=>discoveryRiskValue(f,key),v=>fmt(v,2)+'%']);
  const rows=metricRows.filter(([,get])=>funds.some(f=>discoveryNumber(get(f))));
  return `<section class="fund-compare-panel"><div class="fund-compare-heading"><strong>同类对比 <span>${funds.length} / 3</span></strong><button type="button" class="text-button" data-fund-compare-clear>清空对比</button></div><div class="fund-compare-picks">${funds.map(f=>`<button type="button" data-fund-compare="${esc(f.code)}">${esc(f.name)} <span>×</span></button>`).join('')}</div>${funds.length<2?'<p>再选一只同类产品，比较已取得的数据。</p>':`<div class="table-wrap"><table><thead><tr><th>比较项目</th>${funds.map(f=>`<th>${esc(f.name)}<small>${esc(f.code)} · 代表份额</small></th>`).join('')}</tr></thead><tbody>${rows.map(([label,get,format])=>`<tr><th>${esc(label)}</th>${funds.map(f=>`<td>${discoveryNumber(get(f))?format(get(f)):'—'}</td>`).join('')}</tr>`).join('')}<tr><th>实际统计截止日</th>${funds.map(f=>`<td>${esc(f.metrics?.as_of||f.as_of||f.nav_date||'待核验')}</td>`).join('')}</tr><tr><th>实仓比例报告日</th>${funds.map(f=>`<td>${esc(f.risk_profile?.code===f.code?f.risk_profile?.as_of||'待取得':'待取得')}</td>`).join('')}</tr><tr><th>资料缺口</th>${funds.map(f=>`<td class="fund-compare-gaps">${esc(discoveryList(f.gaps).join('；')||'见产品详情')}</td>`).join('')}</tr></tbody></table></div>`}<p>同一分类与窗口比较；历史表现和费率对应表中代表份额，具体申赎费用另核对。</p></section>`;
}
function toggleDiscoveryCompare(code){
  const f=discoveryFund(code);if(!f)return;
  if(fundDiscoveryCompare.includes(code))fundDiscoveryCompare=fundDiscoveryCompare.filter(x=>x!==code);
  else{if(!canCompareDiscoveryFund(f))return toast('当前产品缺少本窗口的可比数据');if(fundDiscoveryCompare.length>=3)return toast('同一类别最多对比3只');fundDiscoveryCompare.push(code);}
  updateViewHTML('#fund-compare-area',discoveryCompareMarkup());
  $$('[data-fund-compare]').forEach(button=>{if(button.closest('.fund-detail-footer')){const selected=fundDiscoveryCompare.includes(button.dataset.fundCompare);button.textContent=selected?'移出对比':'＋ 加入对比';button.setAttribute('aria-pressed',String(selected));}});
}

function fundRankRowMarkup(f){
  const chosenCode=fundDiscoveryShareChoices[f.code]||f.code,chosen=(f.share_classes||[]).find(s=>s.code===chosenCode)||f,existingWatch=discoveryWatchForCode(chosenCode),watched=!!(chosen.watched||existingWatch),archived=existingWatch&&!existingWatch.active;
  const m=f.metrics||{},windowMetrics=discoveryWindowMetrics(f),isIndex=f.category==='bond_index',hasScore=!isIndex&&discoveryNumber(f.score),gaps=[...discoveryList(f.rank_issues),...discoveryList(f.gaps),...discoveryList(f.disclosures)],reasons=discoveryList(f.reasons),rank=f.rank??'—';
  return `<details class="fund-rank-row ${hasScore?'':'fund-rank-pending'}" data-live-key="fund-${esc(f.code)}" data-fund-code="${esc(f.code)}"><summary><div class="fund-rank-identity"><span class="fund-rank-place ${rank<=3?'top':''}">${esc(hasScore?rank:isIndex?'指':'·')}</span><div><strong>${esc(f.name||f.code)}</strong><span>${esc(f.code)} · ${esc(bondCategoryNames[f.category]||f.category||'类型待核验')}${f.share_classes?.length>1?' · '+f.share_classes.length+'类份额':''} ${isIndex?'':discoveryRankChangeMarkup(f)}</span><p>${esc(reasons[0]||gaps[0]||'展开查看历史表现与资料依据')}</p></div></div><div class="fund-rank-stat"><small>近${fundDiscoveryWindow}年累计回报</small><strong class="${profitClass(windowMetrics.return)}">${discoveryPct(windowMetrics.return)}</strong></div><div class="fund-rank-stat"><small>近${fundDiscoveryWindow}年最大回撤</small><strong>${discoveryDrawdown(windowMetrics.drawdown)}</strong></div><div class="fund-rank-score"><strong>${hasScore?fmt(f.score,1):isIndex?'观察':'待核验'}</strong><small>${hasScore?'近'+fundDiscoveryWindow+'年历史表现分':isIndex?'不评分':'暂不评分'}</small></div><span class="fund-rank-expand" aria-hidden="true">⌄</span>${fundWatchSummaryMarkup(f)}</summary><div class="fund-rank-detail"><div class="fund-detail-metrics"><div><span>近三年累计回报</span><strong>${discoveryPct(m.return_3y)}</strong></div><div><span>近${fundDiscoveryWindow}年年化波动</span><strong>${discoveryNumber(windowMetrics.volatility)?fmt(windowMetrics.volatility*100,2)+'%':'—'}</strong></div><div><span>近一年回撤恢复</span><strong>${m.drawdown_ongoing?'尚未修复':m.recovery_days!=null?fmt(m.recovery_days,0)+' 天':'—'}</strong></div><div><span>净值日期</span><strong>${esc(m.nav_date||m.as_of||f.nav_date||'待取得')}</strong></div><div><span>近${fundDiscoveryWindow}年最长回撤持续</span><strong>${discoveryNumber(m.window_max_underwater_days)?fmt(m.window_max_underwater_days,0)+' 天':'—'}</strong><small>连续未回到前高 · 含未修复</small></div><div><span>近${fundDiscoveryWindow}年季度同类表现</span><strong>${discoveryNumber(m.window_quarter_consistency)?fmt(m.window_quarter_consistency,1)+'%':'—'}</strong><small>季度收益平均分位 · ${m.window_quarter_count!=null?esc(m.window_quarter_count)+'个季度':'样本待核验'}</small></div></div><p class="help fund-representative">近${fundDiscoveryWindow}年历史表现${isIndex?'':'与评分'}对应代表份额 ${esc(f.code)}，切换份额不改变代表份额的历史数据。${f.model_version?' 模型 '+esc(f.model_version):''}</p>${f.rank_change?`<p class="fund-rank-history">较上期：${esc(({new:'新上榜',up:'名次上升',down:'名次下降',same:'名次持平',incomparable:'当前不可比'})[f.rank_change.status]||'待核验')}${f.rank_change.previous_date?' · '+esc(f.rank_change.previous_date):''}${f.rank_change.reason?' · '+esc(f.rank_change.reason):''}</p>`:''}${isIndex?'':discoveryComponentsMarkup(f)}${reasons.length?`<p class="fund-detail-reasons"><strong>入选依据</strong> ${esc(reasons.join('；'))}</p>`:''}${discoveryScreeningMetadataMarkup(f)}<div class="fund-selected-risk">${discoveryRiskMarkup(chosen,f.category)}</div><div class="fund-selected-fees">${discoveryFeesMarkup(chosen)}</div>${f.share_classes?.length>1?`<div class="fund-share-classes"><label>具体份额 <select aria-label="具体份额选择" data-fund-share="${esc(f.code)}">${f.share_classes.map(s=>`<option value="${esc(s.code)}" ${s.code===chosenCode?'selected':''}>${esc(s.name||s.code)} · ${esc(s.code)}${s.watched?' · 已在自选':''}</option>`).join('')}</select></label><p>费用和加入自选操作对应所选份额；按预计持有期核对申购、销售服务和赎回费用。</p></div>`:''}${gaps.length?`<div class="fund-detail-gaps"><strong>仍需核验</strong><ul>${[...new Set(gaps)].map(x=>`<li>${esc(x)}</li>`).join('')}</ul></div>`:''}${f.fit?.label?`<p class="help">与你的配置：${esc(f.fit.label)} ${esc(f.fit.note||'')}</p>`:''}<div class="fund-detail-footer"><span>${f.source_url?`<a data-fund-source href="${esc(safeDiscoveryURL(chosen.source_url||f.source_url))}" target="_blank" rel="noopener noreferrer">所选份额档案 ↗</a>`:'公开档案来源待补'}${m.window_start?' · 统计起点 '+esc(m.window_start):''}</span><div class="fund-detail-actions"><span class="fund-personal-actions">${existingWatch?watchActionsMarkup(existingWatch):''}</span><button type="button" class="button" data-fund-compare="${esc(f.code)}" aria-pressed="${fundDiscoveryCompare.includes(f.code)}" ${canCompareDiscoveryFund(f)?'':'disabled'}>${fundDiscoveryCompare.includes(f.code)?'移出对比':'＋ 加入对比'}</button><button type="button" class="button ${watched?'':'primary'}" data-fund-watch="${esc(chosenCode)}" ${watched?'disabled':''}>${archived?'已在归档自选':watched?'已在自选（含归档）':'＋ 加入所选份额自选'}</button></div></div></div></details>`;
}
function fundWatchSummaryMarkup(f){
 const rows=(f.watch_records||[]).filter(w=>fundDiscoveryScope==='archived'?!w.active:w.active);if(!rows.length)return '';
 return `<div class="fund-watch-summary">${rows.map(w=>`<div data-fund-watch-summary="${esc(w.id)}"><span><b>${w.active?'已收藏':'已归档'}</b> ${esc(w.symbol)}${w.positions?.length?' · 已持有':''}</span><span>最新净值 <strong>${discoveryNumber(w.profile?.price)?fmt(w.profile.price,4)+' '+esc(w.currency):'待更新'}</strong><small>${esc(w.profile?.quote_date||'日期待取得')}</small></span><span class="fund-watch-targets">${watchTargetsMarkup(w)}</span><span>${esc(conditionNames[w.condition]||'数据待核验')}</span>${w.note?`<small>${esc(w.note)}</small>`:''}</div>`).join('')}</div>`;
}
function discoveryComponentsMarkup(f){
  const rows=f.score_components||f.score_breakdown||[];
  if(!Array.isArray(rows)||!rows.length)return '';
  return `<div class="fund-score-components"><strong>因子评分拆解 · 本地计算</strong>${rows.map(x=>`<div><span>${esc(x.name||x.label||x.key)} <small>权重 ${esc(x.weight??'—')}%</small></span><i><b style="width:${Math.max(0,Math.min(100,Number(x.percentile??x.score??0)))}%"></b></i><span>${discoveryNumber(x.points)?fmt(x.points,1)+' 分':discoveryNumber(x.score)?fmt(x.score,1)+' 分':'—'}</span></div>`).join('')}</div>`;
}
function discoveryScreeningMetadataMarkup(f){
  const metadata=f.screening_metadata||{},value=(key,fallback)=>{const entry=metadata[key];return entry&&typeof entry==='object'&&!Array.isArray(entry)&&'value' in entry?entry.value:entry??fallback;};
  const scale=value('asset_scale',f.asset_scale),scaleField=metadata.asset_scale||{},scaleDate=scaleField.as_of||f.scale_as_of,checked=scaleField.checked_at||metadata.fund_type?.checked_at;
  const amount=discoveryNumber(scale)?Number(scale)>=1e8?fmt(scale/1e8,2)+'亿元':Number(scale)>=1e4?fmt(scale/1e4,2)+'万元':fmt(scale,0)+'元':'待核验';
  const rawManagers=value('managers',f.managers||f.manager),managerNames=Array.isArray(rawManagers)?rawManagers.map(manager=>typeof manager==='string'?manager:manager?.name).filter(Boolean).join('、'):typeof rawManagers==='string'?rawManagers:'';
  const inception=value('inception_date',f.inception_date),fundType=value('fund_type',f.fund_type),status=value('purchase_status',f.purchase_status),tracking=value('tracking_index',f.tracking_index);
  const fact=(label,text,note='')=>`<div><span>${esc(label)}</span><strong>${esc(text||'待核验')}</strong>${note?`<small>${esc(note)}</small>`:''}</div>`;
  const classification=typeof f.classification_evidence==='string'?f.classification_evidence:'',scope=typeof f.scope_evidence==='string'?f.scope_evidence:'';
  return `<section class="fund-screening-metadata"><h4>基金公开档案</h4><div class="fund-screening-facts">${fact('档案净资产规模',amount,'报告日 '+(scaleDate||'待核验'))}${fact('成立日期',inception)}${fact('基金经理',managerNames||'待核验',metadata.managers?.tenure_verified===true?'任期见来源说明':'任期未核验')}${fact('申购状态',status)}${fact('跟踪标的',tracking)}${fact('基金类型',fundType)}</div><p>资料对应代表份额 ${esc(f.code)} 的公开档案${checked?' · 档案读取 '+esc(checked.replace('T',' ').slice(0,16)):''}；规模以报告日为准。</p>${classification||scope?`<details class="fund-classification-evidence"><summary>分类与投资范围依据</summary>${classification?`<p><strong>分类依据：</strong>${esc(classification)}</p>`:''}${scope?`<p><strong>投资范围核验：</strong>${esc(scope)}</p>`:''}</details>`:''}</section>`;
}

function discoveryRiskValue(f,key){
 const p=f?.risk_profile;if(!p||p.code!==f.code||!['available','stale'].includes(p.status))return null;
 const value=p.fields?.[key]?.value;return discoveryNumber(value)&&value>=0&&value<=500?value:null;
}
function discoveryRiskMarkup(f,category){
 const p=f?.risk_profile?.code===f?.code?f.risk_profile:null;
 const notes={short_bond:'短债仍有利率、信用和流动性风险；名称与历史低回撤不能证明实际久期或保本。',intermediate_bond:'中长期纯债对利率变化可能更敏感；利率债与信用债风险不同，需结合久期和评级。',fixed_plus:'固收＋可能同时承担股票、转债及信用风险；历史平稳不代表权益敞口始终较低。',bond_index:'债券指数也有期限、信用与跟踪风险；需核对跟踪标的及实际持仓。'};
 const labels={stock_percent:'股票占净资产',bond_percent:'债券占净资产',cash_percent:'现金占净资产'};
 const facts=Object.entries(labels).map(([key,label])=>{const value=discoveryRiskValue(f,key);return `<div><span>${label}</span><strong>${value==null?'待取得':fmt(value,2)+'%'}</strong></div>`;}).join('');
 const checked=p?.checked_at,source=safeDiscoveryURL(p?.source_url||(/^[0-9]{6}$/.test(f?.code||'')?'https://fundf10.eastmoney.com/zcpz_'+f.code+'.html':''));
 return `<section class="fund-risk-profile"><div class="fund-risk-heading"><h4>风险档案</h4><span class="pill ${p?.status==='available'&&!p?.last_error?'':'amber'}">${p?.status==='available'&&!p?.last_error?'部分资料已取得':p?.status==='stale'?'披露较旧':p?.last_error?'沿用原披露':'资料待补齐'}</span></div><p>${esc(notes[category]||'分类用于比较；实际风险须核对定期报告中的持仓、久期、信用和融资。')}</p><div class="fund-risk-facts">${facts}<div><span>实际久期</span><strong>待核验</strong><small>不能用短债名称代替</small></div><div><span>债券信用结构</span><strong>待核验</strong><small>纯债不等于全部AAA</small></div><div><span>实际杠杆</span><strong>待核验</strong><small>需资产负债与回购融资</small></div></div><p class="fund-risk-source">份额 ${esc(f?.code||'待确认')} · 实仓比例报告日 ${esc(p?.as_of||'待取得')}${checked?' · 读取 '+esc(checked.replace('T',' ').slice(0,16)):''}${source!=='#'?` · <a href="${esc(source)}" target="_blank" rel="noopener noreferrer">资产配置披露 ↗</a>`:''}</p><p class="help">${esc(p?.reason||'旧缓存尚无实际资产配置；下一次后台基金资料更新时准备，打开页面只读取保存结果。')} 净资产口径各项比例不必合计100%，不据比例之和计算杠杆；已取得的配置资料每7天复核，失败保留原披露；这些资料不加入历史表现分。</p>${p?.last_error?`<p class="help fund-risk-warning">${esc(p.last_error)}${p.last_attempt_at?' · 最近尝试 '+esc(p.last_attempt_at.replace('T',' ').slice(0,16)):''}；原报告日和读取日期保留。</p>`:''}</section>`;
}

function discoveryFeesMarkup(f){
  const fees=f.fees||{},labels={management:'管理费',management_rate:'管理费',custody:'托管费',custody_rate:'托管费',sales_service:'销售服务费',sales_service_rate:'销售服务费'};
  const entries=Object.entries(fees).filter(([k,v])=>labels[k]&&discoveryNumber(v));
  return entries.length?`<p class="fund-detail-fees"><strong>已取得的年费率</strong> ${entries.map(([k,v])=>esc(labels[k])+' '+fmt(v*100,2)+'%').join(' · ')}<small>按该份额公开档案；申购与赎回费用另核对。</small></p>`:'';
}
function discoveryMethodMarkup(){
  const m=fundDiscoveryData?.method;
  return `<details class="discovery-method"><summary>评分口径与数据边界</summary><p>${esc(typeof m==='string'?m:m?.note||'在相同分类、币种和观察窗口下，根据已取得的数据在本地计算。因子及权重以实际披露的评分拆解为准，历史表现分用于粗筛，不代表未来收益或胜率。')}</p><p>信用结构、久期、杠杆及完整费率仍需核验；这些资料不足时会保留缺口，不计作优质。中长期纯债分类不代表超长久期利率债。</p>${discoveryList(m?.limitations).map(x=>`<p>${esc(x)}</p>`).join('')}</details>`;
}
function renderFundDiscovery(){
  if(currentPage!=='products'||!$('#fund-discovery-panel'))return;
  updateViewHTML('#fund-discovery-panel',fundDiscoveryMarkup());
}
async function loadFundDiscovery(force=false){
  const requestedWindow=fundDiscoveryWindow;
  if(fundDiscoveryFetching&&fundDiscoveryLoadingWindow===requestedWindow)return;
  if(!force&&fundDiscoveryDataWindow===requestedWindow&&Date.now()-fundDiscoveryFetched<15000)return;
  const request=++fundDiscoveryRequest;fundDiscoveryFetching=true;fundDiscoveryLoadingWindow=requestedWindow;
  try{const data=await api('/api/fund-discovery?window='+requestedWindow);if(request!==fundDiscoveryRequest||requestedWindow!==fundDiscoveryWindow)return;
    fundDiscoveryData=data;fundDiscoveryDataWindow=requestedWindow;fundDiscoveryCompare=fundDiscoveryCompare.filter(code=>{const f=discoveryFund(code);return f&&canCompareDiscoveryFund(f);});fundDiscoveryFetched=Date.now();fundDiscoveryError='';renderFundDiscovery();if(currentPage==='products')renderWatchRows();
    if(data.running)scheduleFundDiscoveryPoll();
  }catch(e){if(request===fundDiscoveryRequest){fundDiscoveryError=e.message;renderFundDiscovery();}}
  finally{if(request===fundDiscoveryRequest){fundDiscoveryFetching=false;fundDiscoveryLoadingWindow=null;}}
}

function scheduleFundDiscoveryPoll(){
  clearTimeout(fundDiscoveryTimer);fundDiscoveryTimer=setTimeout(()=>{if(currentPage==='products')loadFundDiscovery(true);},2500);
}
async function startFundDiscoveryRefresh(body={},quiet=false){
  if(fundDiscoveryPending||fundDiscoveryData?.running)return;
  fundDiscoveryPending=true;fundDiscoveryError='';renderFundDiscovery();
  try{await api('/api/fund-discovery/refresh',body);if(!quiet)toast(body.code?'正在获取基金档案与历史净值':'正在更新债基候选与历史数据');await loadFundDiscovery(true);if(fundDiscoveryData?.running)scheduleFundDiscoveryPoll();}
  catch(e){fundDiscoveryError=e.message;if(!quiet)toast(e.message,'error');}
  finally{fundDiscoveryPending=false;renderFundDiscovery();}
}
function bondWatchRowMarkup(w){
  const f=w.fund_discovery||discoveryFund(w.symbol),m=f?.metrics||{};
  return `<tr data-live-key="${w.id}" class="${w.active?'':'archived-row'}"><td><div class="asset-cell">${assetAvatar(w)}<div><strong class="asset-name">${esc(w.identity?.display_name||w.name)}</strong><span class="asset-code">${esc(w.symbol)} · ${esc(w.currency)} · ${w.positions.length?'已持有':'仅观察'}${w.active?'':' · 已归档'}</span></div></div></td><td class="numeric">${optionalMoney(w.profile?.price,w.currency)}<span class="asset-code">${esc(w.profile?.quote_date||'净值待取得')}</span></td><td class="numeric">${discoveryNumber(f?.score)?fmt(f.score,1):'待核验'}${discoveryNumber(f?.score)?`<span class="asset-code">近${f.window_years||1}年</span>`:''}</td><td class="numeric ${profitClass(m.return_1y)}">${discoveryPct(m.return_1y)}</td><td class="numeric">${discoveryDrawdown(m.max_drawdown)}</td><td><span class="bond-watch-note">${esc(w.note||'未填写')}</span><span class="asset-code">${esc(m.as_of||'历史资料待更新')}</span></td><td>${watchActionsMarkup(w)}</td></tr>`;
}
function updateWatchKind(){
  const f=$('#watch-form');if(!f)return;const bond=['short_bond','bond','long_bond'].includes(field(f,'asset_class').value);
  const target=$('.watch-target-editor',f),yieldLabel=field(f,'target_yield')?.closest('label');if(target)target.hidden=bond;if(yieldLabel)yieldLabel.hidden=bond;
  const notice=$('.notice',f);if(notice)notice.textContent=bond?'债基关注净值表现、回撤与持有期限。自选保留关注理由，确认实际买入后再记账。':'目标价用于分档观察，可逐档编辑和启用提醒。最低股息率使用过去12个月派息，不能保证未来重复。';
}
function decorateBondProduct(d){
  const f=d.fund_discovery||discoveryWatchForCode(d.symbol)?.fund_discovery||discoveryFund(d.symbol),m=f?.metrics||{},metrics=$('.product-metrics',$('#product-content')),first=$('.subpanel',$('#product-content'));
  if(metrics)metrics.innerHTML=`<div><span>最新可得净值</span><strong>${optionalMoney(d.profile?.price??d.price,d.currency)}</strong></div><div><span>历史表现分${f?.window_years?'（近'+f.window_years+'年）':''}</span><strong>${discoveryNumber(f?.score)?fmt(f.score,1):'待核验'}</strong></div><div><span>近一年回报</span><strong>${discoveryPct(m.return_1y)}</strong></div><div><span>近一年最大回撤</span><strong>${discoveryDrawdown(m.max_drawdown)}</strong></div>`;
  if(first)first.innerHTML=`<h3>债基表现与核验</h3><div class="mini-row"><span>年化波动（近一年）</span><strong>${discoveryNumber(m.volatility)?fmt(m.volatility*100,2)+'%':'—'}</strong></div><div class="mini-row"><span>最大回撤恢复</span><strong>${m.drawdown_ongoing?'尚未修复':m.recovery_days!=null?m.recovery_days+' 天':'—'}</strong></div><p class="help">${esc(f?[...discoveryList(f.gaps),...discoveryList(f.disclosures)].join('；')||'继续核对久期、信用结构、费用和申赎限制。':'尚未纳入历史表现榜。可在产品榜单输入代码，获取档案后核验。')}</p><button class="text-button" data-bond-discover>查看债基榜单 →</button>`;
}
document.addEventListener('click',async e=>{
  const b=e.target.closest('button');if(!b)return;
  if(b.dataset.discoveryKind)return setProductDiscoveryKind(b.dataset.discoveryKind);
  if(b.dataset.productsSection)return setProductsSection(b.dataset.productsSection);
  if(b.dataset.fundCategory){fundDiscoveryCategory=b.dataset.fundCategory;fundDiscoveryCompare=[];if(fundDiscoveryCategory==='bond_index')fundDiscoveryRankedOnly=false;renderFundDiscovery();return;}
  if(b.dataset.fundValuationWindow){fundValuationWindow=b.dataset.fundValuationWindow;updateViewHTML('#fund-market-context',discoveryMarketContextInnerMarkup());return;}
  if(b.dataset.fundWindow){fundDiscoveryWindow=Number(b.dataset.fundWindow);fundDiscoveryCompare=[];renderFundDiscovery();loadFundDiscovery(true);return;}
  if(b.dataset.fundCompare)return toggleDiscoveryCompare(b.dataset.fundCompare);
  if(b.hasAttribute('data-fund-compare-clear')){fundDiscoveryCompare=[];renderFundDiscovery();return;}
  if(b.hasAttribute('data-fund-refresh'))return withBusyButton(b,()=>startFundDiscoveryRefresh({category:fundDiscoveryCategory}));
  if(b.hasAttribute('data-bond-discover')){$('#product-dialog')?.close();productDiscoveryKind='fund';setProductsSection('discovery');return;}
  if(b.dataset.fundWatch)return withBusyButton(b,async()=>{const result=await api('/api/fund-discovery/watch',{code:b.dataset.fundWatch,window:fundDiscoveryWindow});toast(result.archived?'该产品已在归档自选中，可在列表筛选“已归档”查看':result.already_exists?'该产品已在自选中':'已加入自选，保留筛选时点与关注理由');await productsPage();await loadFundDiscovery(true);});
});
document.addEventListener('keydown',e=>{
  const tab=e.target.closest('.products-tabs [role=tab]');if(!tab||!['ArrowLeft','ArrowRight','Home','End'].includes(e.key))return;
  const tabs=$$('.products-tabs [role=tab]'),i=tabs.indexOf(tab),j=e.key==='Home'?0:e.key==='End'?tabs.length-1:(i+(e.key==='ArrowRight'?1:-1)+tabs.length)%tabs.length;
  e.preventDefault();setProductsSection(tabs[j].dataset.productsSection);tabs[j].focus();
});
document.addEventListener('input',e=>{if(e.target.id==='fund-discovery-search'){fundDiscoverySearch=e.target.value;updateViewHTML('#fund-discovery-results',fundDiscoveryResultsMarkup());}});
document.addEventListener('change',e=>{if(e.target.matches('[data-fund-share]')){const code=e.target.dataset.fundShare;fundDiscoveryShareChoices[code]=e.target.value;const row=e.target.closest('.fund-rank-row'),fund=discoveryFund(code);if(row&&fund){const chosen=(fund.share_classes||[]).find(s=>s.code===e.target.value)||fund,w=discoveryWatchForCode(chosen.code),button=$('[data-fund-watch]',row),watched=!!(chosen.watched||w);button.dataset.fundWatch=chosen.code;button.disabled=watched;button.classList.toggle('primary',!watched);button.textContent=w&&!w.active?'已在归档自选':watched?'已在自选（含归档）':'＋ 加入所选份额自选';updateViewHTML($('.fund-selected-fees',row),discoveryFeesMarkup(chosen));updateViewHTML($('.fund-selected-risk',row),discoveryRiskMarkup(chosen,fund.category));updateViewHTML($('.fund-personal-actions',row),w?watchActionsMarkup(w):'');const link=$('[data-fund-source]',row);if(link)link.href=safeDiscoveryURL(chosen.source_url||fund.source_url);}return;}if(e.target.id==='fund-discovery-scope'){fundDiscoveryScope=e.target.value;updateViewHTML('#fund-discovery-results',fundDiscoveryResultsMarkup());return;}if(e.target.id==='fund-discovery-ranked'){fundDiscoveryRankedOnly=e.target.checked;updateViewHTML('#fund-discovery-results',fundDiscoveryResultsMarkup());}});
document.addEventListener('submit',e=>{if(e.target.id!=='fund-discovery-add')return;e.preventDefault();const code=String(field(e.target,'code').value).trim();if(!/^\d{6}$/.test(code))return toast('请输入六位基金代码');withBusyButton(e.submitter||$('button',e.target),()=>startFundDiscoveryRefresh({code}));});
