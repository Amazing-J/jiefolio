'use strict';
let stockAnalysisData=null,stockAnalysisFetched=0,stockAnalysisFetching=false,stockAnalysisError='',stockAnalysisTimer=null,stockAnalysisRefreshPending=false;
let stockResearch=null,stockResearchRequest=0,stockResearchDirty=false,stockResearchSnapshot='';
let stockAnalysisForcePending=false;
// Page memory only: private notes and portfolio context never enter browser storage.
const stockDetailCache=new Map(),stockDetailRequests=new Map();
let stockDetailOrder=0,stockDetailEpoch=0,stockDetailWarmQueue=[],stockDetailWarmActive=0;
const stockDetailWarmAttempts=new Map(),stockDetailTTL=30000;
const stockNumber=v=>v!==''&&v!=null&&Number.isFinite(Number(v));
const stockList=v=>Array.isArray(v)?v.filter(Boolean):v?[String(v)]:[];
const stockPct=(v,d=1)=>stockNumber(v)?`${Number(v)>0?'+':''}${fmt(Number(v)*100,d)}%`:'—';
const stockWeight=v=>stockNumber(v)?fmt(Number(v)*100,1)+'%':'—';
const stockValue=(v,d=2)=>stockNumber(v)?fmt(v,d):'—';
const stockSourceURL=v=>{try{const u=new URL(v);return /^https?:$/.test(u.protocol)?u.href:'#';}catch{return '#';}};
function stockCanonicalCode(symbol,currency){
  const raw=String(symbol||'').trim().toUpperCase();
  if(currency==='HKD'){const m=/^(?:HK\.)?(\d+)(?:\.HK)?$/.exec(raw);if(m)return String(Number(m[1])).padStart(4,'0')+'.HK';}
  if(currency==='USD')return raw.replace(/^US\./,'').replace(/\.US$/,'');
  if(currency==='CNY'){const m=/^(?:(SH|SZ)\.)?(\d{6})(?:\.(SS|SZ|SH))?$/.exec(raw);if(m)return m[2]+'.'+(m[1]==='SZ'||m[3]==='SZ'?'SZ':m[1]==='SH'||['SS','SH'].includes(m[3])?'SS':m[2].startsWith('6')?'SS':'SZ');}
  return raw;
}
function stockDetailKey(symbol,currency){return stockCanonicalCode(symbol,currency)+'|'+currency;}
function stockHasResearch(item){return !!(item&&(item.updated_at||item.price?.history?.length||item.price?.raw_history?.length||stockNumber(item.price?.value)||item.financials?.reports?.length||item.company?.description));}
function stockRememberDetail(item,order=++stockDetailOrder){
  if(!item?.symbol||!['CNY','HKD','USD'].includes(item.currency))return null;
  const key=stockDetailKey(item.symbol,item.currency),old=stockDetailCache.get(key);
  if(old&&(old.order>order||stockHasResearch(old.item)&&!stockHasResearch(item)))return old.item;
  stockDetailCache.delete(key);stockDetailCache.set(key,{item,read_at:Date.now(),order});
  while(stockDetailCache.size>80)stockDetailCache.delete(stockDetailCache.keys().next().value);
  return item;
}
function stockReadDetail(symbol,currency,force=false){
  const canonical=stockCanonicalCode(symbol,currency),key=stockDetailKey(canonical,currency),cached=stockDetailCache.get(key);
  if(!force&&cached&&Date.now()-cached.read_at<stockDetailTTL)return Promise.resolve(cached.item);
  if(!force&&stockDetailRequests.has(key))return stockDetailRequests.get(key);
  const epoch=stockDetailEpoch,order=++stockDetailOrder;
  const request=(async()=>{
    const result=await api('/api/stock-analysis?symbol='+encodeURIComponent(canonical)+'&currency='+encodeURIComponent(currency));
    if(epoch!==stockDetailEpoch)return null;
    const item=(result.items||[]).find(x=>x.currency===currency&&stockCanonicalCode(x.symbol,currency)===canonical);
    if(!item)throw new Error('返回的研究资料与当前股票不匹配');
    return stockRememberDetail(item,order);
  })();
  stockDetailRequests.set(key,request);
  request.then(()=>{if(stockDetailRequests.get(key)===request)stockDetailRequests.delete(key);},()=>{if(stockDetailRequests.get(key)===request)stockDetailRequests.delete(key);});
  return request;
}
function prefetchStockResearch(symbol,currency){return stockReadDetail(symbol,currency);}
function warmStockResearchEntries(){
  if(currentPage!=='products'||document.hidden)return;
  const entries=new Map();
  for(const button of document.querySelectorAll('#dividend-discovery-panel [data-stock-analysis]')){const item={symbol:button.dataset.stockSymbol,currency:button.dataset.stockCurrency};entries.set(stockDetailKey(item.symbol,item.currency),item);}
  stockDetailWarmQueue=[...entries.values()].slice(0,6).filter(item=>{
    const key=stockDetailKey(item.symbol,item.currency),cached=stockDetailCache.get(key);
    return !stockDetailRequests.has(key)&&(!cached||Date.now()-cached.read_at>=stockDetailTTL)&&Date.now()-(stockDetailWarmAttempts.get(key)||0)>=stockDetailTTL;
  });
  drainStockResearchWarmQueue();
}
function drainStockResearchWarmQueue(){
  while(stockDetailWarmActive<2&&stockDetailWarmQueue.length&&currentPage==='products'&&!document.hidden){
    const item=stockDetailWarmQueue.shift(),key=stockDetailKey(item.symbol,item.currency),epoch=stockDetailEpoch;
    const cached=stockDetailCache.get(key);
    if(stockDetailRequests.has(key)||cached&&Date.now()-cached.read_at<stockDetailTTL)continue;
    stockDetailWarmAttempts.set(key,Date.now());stockDetailWarmActive++;
    prefetchStockResearch(item.symbol,item.currency).catch(()=>{}).finally(()=>{if(epoch===stockDetailEpoch){stockDetailWarmActive--;drainStockResearchWarmQueue();}});
  }
}
function clearStockResearchMemory(){
  stockDetailEpoch++;stockDetailCache.clear();stockDetailRequests.clear();stockDetailWarmAttempts.clear();stockDetailWarmQueue=[];stockDetailWarmActive=0;
  stockAnalysisData=null;stockResearch=null;stockResearchRequest++;stockAnalysisForcePending=false;clearTimeout(stockAnalysisTimer);
}
window.addEventListener('workspace:clear-private',clearStockResearchMemory);
function stockItemFor(p){
  return stockDetailCache.get(stockDetailKey(p.quote_symbol||p.symbol,p.currency))?.item||(stockAnalysisData?.items||[]).find(x=>(x.position_ids||[]).includes(p.id)||(x.watch_ids||[]).includes(p.id)||x.currency===p.currency&&stockCanonicalCode(x.symbol,x.currency)===stockCanonicalCode(p.quote_symbol||p.symbol,p.currency));
}
function canResearchStock(p){
  const known=stockItemFor(p);if(known)return true;
  return p.asset_class==='equity'&&p.strategy==='direct'&&p.provider!=='fund_nav'&&!p.is_snapshot&&!p.amount_only&&!!(p.quote_symbol||p.symbol)&&!/(ETF|基金|杠杆|反向)/i.test(p.name||'')&&(p.quantity==null||Number(p.quantity)>0);
}
function stockAnalysisButtonMarkup(p){
  if(!canResearchStock(p))return '';
  const item=stockItemFor(p);return `<button type="button" class="text-button stock-analysis-entry" data-stock-analysis data-stock-symbol="${esc(item?.symbol||p.quote_symbol||p.symbol)}" data-stock-currency="${esc(p.currency)}" data-stock-name="${esc(item?.name||p.name)}">个股分析</button>`;
}
function decorateStockAnalysisEntries(positions=new Map((state?.positions||[]).map(p=>[String(p.id),p]))){
  $$('#holding-body .holding-leaf').forEach(row=>{const id=$('[data-remove]',row)?.dataset.remove,p=positions.get(id);if(!p)return;
    const actions=$('.row-actions',row);if(actions&&!$('[data-stock-analysis]',actions)){const markup=stockAnalysisButtonMarkup(p);if(markup)actions.insertAdjacentHTML('afterbegin',markup);}
    const cell=$('.asset-cell>div',row);if(cell&&!$('.holding-stock-mobile',cell)&&canResearchStock(p))cell.insertAdjacentHTML('beforeend',`<span class="holding-stock-mobile">${stockAnalysisButtonMarkup(p)}</span>`);
  });
}
function stockAnalysisCoverage(){
  const c=stockAnalysisData?.coverage||{},items=stockAnalysisData?.items||[],held=items.filter(x=>x.held||x.position_ids?.length);
  return {total:c.total??items.length,held:c.held??held.length,available:(c.ready!=null?Number(c.ready)+Number(c.partial||0):c.available??c.analyzed)??items.filter(x=>x.updated_at||x.price?.date||x.quote?.date).length,pending:c.pending??items.filter(x=>!x.updated_at).length};
}
function decorateStockAnalysis(){
  if(!state)return;
  renderStockAnalysisSurfaces();
  if(['overview','holdings','products'].includes(currentPage))loadStockAnalysis();
}
function stockHeadline(item){
  const first=stockList(item.changes)[0];return typeof first==='string'?first:first?.detail||first?.label||item.summary||'查看公司资料、价格表现与组合影响';
}
function stockAttentionRows(){
  const items=stockAnalysisData?.items||[],attention=stockAnalysisData?.attention||[];
  return attention.map(a=>{if(typeof a==='string')return items.find(x=>x.key===a);const item=items.find(x=>x.key===a.key||x.symbol===a.symbol&&x.currency===a.currency);return item?{...item,attention_label:a.label||a.title,attention_detail:a.detail||a.message,attention_severity:a.severity}:a;}).filter(x=>x?.symbol).slice(0,3);
}
function stockCompactItem(item){
  const p=item.price||{},w=item.portfolio||{};
  return `<button class="stock-compact-row" data-stock-analysis data-stock-symbol="${esc(item.symbol)}" data-stock-currency="${esc(item.currency)}" data-stock-name="${esc(item.name||item.symbol)}" data-live-key="stock-${esc(item.key||item.symbol+'-'+item.currency)}"><span class="stock-compact-identity"><strong>${esc(item.name||item.symbol)}</strong><small>${esc(item.symbol)} · ${esc(item.currency)}${item.held||item.position_ids?.length?' · 已持有':item.watched||item.watch_ids?.length?' · 已收藏':' · 榜单候选'}</small><small class="stock-compact-entry-label">个股分析 →</small></span><span class="stock-compact-reading"><strong>${esc(item.attention_label||stockHeadline(item))}</strong><small>${esc(item.attention_detail||item.portfolio?.note||'')} ${stockNumber(w.weight)?'组合占比 '+stockWeight(w.weight):''}</small></span><span class="stock-compact-price"><strong>${stockValue(p.value??p.price)} <small>${esc(item.currency)}</small></strong><small>${esc(p.date||p.quote_date||'价格待更新')}</small></span><span class="stock-compact-arrow">→</span></button>`;
}
function renderStockAnalysisSurfaces(){
  const c=stockAnalysisCoverage(),busy=stockAnalysisData?.running||stockAnalysisRefreshPending,items=stockAnalysisData?.items||[],hasStock=items.length||state?.positions?.some(canResearchStock);
  if($('#holding-stock-analysis'))updateViewHTML('#holding-stock-analysis',hasStock?`<article class="panel holding-stock-analysis"><div class="panel-head"><div><h2>持仓个股分析</h2><p>点击“个股分析”查看公司、财报与组合影响</p></div><button class="button small" data-stock-refresh ${busy?'disabled':''}>${busy?'正在更新…':'↻ 更新持仓研究'}</button></div><div class="stock-coverage"><span><strong>${c.held}</strong> 只持仓个股</span><span><strong>${c.available}</strong> 只已有资料</span><span>${esc(stockAnalysisData?.updated_at?.replace('T',' ').slice(0,16)||'尚未取得研究资料')}</span></div>${busy?stockProgressMarkup():''}${stockAnalysisError?`<p class="help stock-error">${esc(stockAnalysisError)}，已有数据保留。</p>`:''}${items.filter(x=>x.held||x.position_ids?.length).slice(0,3).map(stockCompactItem).join('')||`<p class="help">${!stockAnalysisData&&!stockAnalysisError?'正在读取后台已保存的个股研究…':'后台尚未生成个股研究结果，可等待定时更新或手动更新。'}</p>`}</article>`:'');
  if($('#home-stock-attention')){
    const attention=stockAttentionRows();
    updateViewHTML('#home-stock-attention',hasStock?`<article class="panel home-stock-attention"><div class="panel-head"><div><h2>个股分析与复核</h2><p>点击股票查看资料、财务质量与组合变化</p></div><button class="text-button" data-go="holdings">持仓个股分析 →</button></div>${attention.length?attention.map(stockCompactItem).join(''):`<p class="help">${busy?'正在更新持仓个股资料…':items.length?'当前没有新的复核提示。可在持仓页查看每只股票的资料与风险。':!stockAnalysisData&&!stockAnalysisError?'正在读取后台已保存的个股研究…':'后台尚未生成个股研究结果，可等待定时更新或手动更新。'}</p>`}${stockAnalysisError?`<p class="help stock-error">${esc(stockAnalysisError)}</p>`:''}</article>`:'');
  }
}
function stockProgressMarkup(){const p=stockAnalysisData?.progress||{};return `<p class="stock-update-progress" role="status"><i></i>${esc(p.message||'正在获取个股资料')}${p.total!=null?' · '+(p.processed??0)+' / '+p.total:''}</p>`;}
async function loadStockAnalysis(force=false){
  if(stockAnalysisFetching){if(force)stockAnalysisForcePending=true;return;}
  if(!force&&Date.now()-stockAnalysisFetched<20000)return;
  stockAnalysisFetching=true;const epoch=stockDetailEpoch,order=++stockDetailOrder;
  try{const response=await api('/api/stock-analysis');if(epoch!==stockDetailEpoch)return;stockAnalysisData={...response,items:(response.items||[]).map(item=>stockRememberDetail(item,order)||item)};stockAnalysisFetched=Date.now();stockAnalysisError='';renderStockAnalysisSurfaces();decorateStockAnalysisEntries();
    if(stockResearch){
      const research=stockResearch,request=stockResearchRequest;
      let latest=(stockAnalysisData.items||[]).find(x=>x.currency===research.currency&&stockCanonicalCode(x.symbol,x.currency)===stockCanonicalCode(research.symbol,research.currency));
      // Public candidates are fetched only while their own dialog is open;
      // they are not added to the user's tracked list or refreshed in bulk.
      if(!latest&&!research.loading){try{
        latest=await stockReadDetail(research.symbol,research.currency,force);
        if(stockResearch===research&&stockResearchRequest===request)research.error='';
      }catch(e){if(stockResearch===research&&stockResearchRequest===request)research.error=e.message;}}
      if(stockResearch===research&&stockResearchRequest===request){if(latest)research.item=stockDetailCache.get(stockDetailKey(research.symbol,research.currency))?.item||latest;if(!stockResearchDirty)renderStockResearch();}
    }
    if(stockAnalysisData.running)scheduleStockAnalysisPoll();
  }catch(e){stockAnalysisError=e.message;renderStockAnalysisSurfaces();}
  finally{stockAnalysisFetching=false;if(epoch===stockDetailEpoch&&stockAnalysisForcePending){stockAnalysisForcePending=false;queueMicrotask(()=>loadStockAnalysis(true));}}
}
function scheduleStockAnalysisPoll(){clearTimeout(stockAnalysisTimer);stockAnalysisTimer=setTimeout(()=>{if(['overview','holdings','products'].includes(currentPage)||$('#stock-analysis-dialog')?.open)loadStockAnalysis(true);},2500);}
async function refreshStockAnalysis(symbol,currency){
  if(stockAnalysisRefreshPending||stockAnalysisData?.running)return;stockAnalysisRefreshPending=true;renderStockAnalysisSurfaces();if(stockResearch&&!stockResearchDirty)renderStockResearch();
  try{await api('/api/stock-analysis/refresh',symbol?{symbol,currency}:{});if(symbol){const old=stockDetailCache.get(stockDetailKey(symbol,currency));if(old)old.read_at=0;}toast('正在更新个股研究资料');await loadStockAnalysis(true);scheduleStockAnalysisPoll();}
  catch(e){stockAnalysisError=e.message;toast(e.message);}
  finally{stockAnalysisRefreshPending=false;renderStockAnalysisSurfaces();if(stockResearch&&!stockResearchDirty)renderStockResearch();}
}
function ensureStockDialog(){
  if($('#stock-analysis-dialog'))return;
  document.body.insertAdjacentHTML('beforeend','<dialog id="stock-analysis-dialog" class="modal stock-research-modal" aria-labelledby="stock-research-title"><div id="stock-research-content"></div></dialog>');
  $('#stock-analysis-dialog').addEventListener('close',()=>{if($('#stock-analysis-dialog').open)return;stockResearchRequest++;stockResearch=null;stockResearchDirty=false;stockResearchSnapshot='';});
}
async function openStockResearch(symbol,currency,name){
  symbol=stockCanonicalCode(symbol,currency);
  ensureStockDialog();const request=++stockResearchRequest,epoch=stockDetailEpoch,cached=stockItemFor({symbol,currency});
  stockResearch={symbol:cached?.symbol||symbol,currency,name:name||cached?.name||symbol,item:cached,tab:'overview',loading:true,error:''};stockResearchDirty=false;stockResearchSnapshot='';renderStockResearch();$('#stock-analysis-dialog').showModal();
  try{const item=await stockReadDetail(symbol,currency);if(epoch!==stockDetailEpoch||request!==stockResearchRequest||!stockResearch)return;
    if(item)stockResearch.item=stockDetailCache.get(stockDetailKey(symbol,currency))?.item||item;stockResearch.loading=false;if(!stockResearchDirty)renderStockResearch();
  }catch(e){if(epoch!==stockDetailEpoch||request!==stockResearchRequest||!stockResearch)return;stockResearch.loading=false;stockResearch.error=e.message;if(!stockResearchDirty)renderStockResearch();}
}
function stockArchiveLinks(item){
 const positions=(item.position_ids||[]).map(id=>state.positions.find(p=>p.id===id)).filter(Boolean);
 if(positions.length)return positions.map(p=>`<button type="button" class="text-button" data-holding-open="${esc(p.id)}">${esc(p.account)} · 持仓档案</button>`).join('');
 const watch=item.watch_ids?.[0];
 return watch?`<button type="button" class="text-button" data-watch-detail="${esc(watch)}">自选档案</button>`:'';
}
function stockResearchHeader(item){return `<div class="modal-head stock-research-head"><div><span class="stock-research-eyebrow">个股分析 · ${item.held||item.position_ids?.length?'持仓':item.watched||item.watch_ids?.length?'已收藏':'榜单候选'}</span><h2 id="stock-research-title">${esc(item.name||stockResearch.name||item.symbol)}</h2><p>${esc(item.symbol||stockResearch.symbol)} · ${esc(item.currency||stockResearch.currency)} · ${esc(item.updated_at?.replace('T',' ').slice(0,16)||'资料待更新')}</p>${stockArchiveLinks(item)}</div><button type="button" class="icon-button close" aria-label="关闭个股分析">×</button></div>`;}
function renderStockResearch(){
  if(!stockResearch||!$('#stock-research-content'))return;const r=stockResearch,item=r.item||{symbol:r.symbol,currency:r.currency,name:r.name};
  const loading=r.loading&&!stockHasResearch(r.item);
  const body=loading?'<div class="stock-research-loading" role="status"><strong>正在读取已保存的研究资料</strong><p>公司资料、财报和来源正在加载，请稍候。</p><div class="stock-loading-placeholder" aria-hidden="true"><span></span><span></span><span></span></div></div>':r.tab==='thesis'?stockThesisMarkup(item):r.tab==='history'?stockHistoryMarkup(item):stockOverviewMarkup(item);
  updateViewHTML('#stock-research-content',`${stockResearchHeader(item)}<div class="stock-research-tabs" role="tablist" aria-label="个股研究内容">${[['overview','研究概览'],['thesis','关注与复核'],['history','历史对照']].map(([key,label])=>`<button type="button" role="tab" aria-selected="${r.tab===key}" data-stock-tab="${key}">${label}</button>`).join('')}</div>${r.loading&&stockHasResearch(r.item)?'<p class="help" role="status">正在检查资料版本，已有研究仍可查看…</p>':''}${r.error?`<div class="notice amber">${esc(r.error)}，已有资料仍可查看。</div>`:''}<section id="stock-research-panel" role="tabpanel">${body}</section>`);
}
function stockMetric(label,value,note=''){return `<div><span>${esc(label)}</span><strong>${value}</strong>${note?`<small>${esc(note)}</small>`:''}</div>`;}
const stockSourceModules={history:'历史日线',company:'公司资料',financials:'财务报表',events:'资讯与事件'};
function stockResearchSourceURL(value){try{if(typeof value!=='string'||/\s/.test(value))return '';const u=new URL(value);return u.protocol==='https:'&&u.hostname&&!u.username&&!u.password?u.href:'';}catch{return '';}}
function stockSourceReason(value,status){
  const text=typeof value==='string'?value.trim():'';
  if(/(?:\b403\b|forbidden)/i.test(text))return '来源拒绝服务器访问，当前资料未能取得。';
  if(/(?:\b401\b|unauthori[sz]ed|access token|api key|认证|权限不足)/i.test(text))return '来源需要有效访问权限，当前资料未能取得。';
  if(/(?:\b429\b|too many requests|限流)/i.test(text))return '来源请求受限，稍后可重试。';
  if(/(?:timed?\s*out|timeout|超时)/i.test(text))return '来源请求超时，已有资料仍保留。';
  if(/(?:HTTP\s*(?:Error)?\s*\d{3}|Traceback|stack trace|\/private\/|\/opt\/)/i.test(text))return '来源暂时不可用，详细原因见下方诊断。';
  if(text)return text.slice(0,220);
  return ({blocked:'来源拒绝访问，当前资料未能取得。',error:'来源访问失败，已有资料仍保留。',missing:'尚未取得这类资料。',pending:'尚未完成这类资料的获取。',partial:'只取得部分字段，仍需补充核验。',stale:'已有记录的资料日期偏旧。'})[status]||'';
}
function stockSourceDate(value,time=false){
  if(typeof value!=='string')return '';
  if(!time)return /^\d{4}-\d{2}-\d{2}$/.test(value)&&Number.isFinite(Date.parse(value))&&new Date(value+'T00:00:00Z').toISOString().slice(0,10)===value?value:'';
  if(!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}.*(?:Z|[+-]\d{2}:\d{2})$/.test(value))return '';
  const date=new Date(value);if(!Number.isFinite(date.getTime()))return '';
  return new Intl.DateTimeFormat('sv-SE',{timeZone:'Asia/Shanghai',year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hourCycle:'h23'}).format(date);
}
function stockSourceRows(item){
  const explicit=Array.isArray(item.source_status)?item.source_status.filter(row=>row&&typeof row==='object'&&Object.hasOwn(stockSourceModules,row.key)):[],indexed=new Map(explicit.map(row=>[row.key,row]));
  const p=item.price||{},company=item.company||{},f=item.financials||{},report=f.latest||f.reports?.[0]||{},events=stockList(item.events),eventDates=events.map(e=>stockSourceDate(e.date)).filter(Boolean).filter(day=>day<=dateToday());
  const old={history:{present:!!p.history?.length,as_of:p.history_date||p.history?.at(-1)?.date,source:p.source,source_url:item.evidence?.find?.(e=>e.label==='已收盘调整日线')?.url,status:p.quality==='stale'?'stale':'cached'},company:{present:!!(company.description||company.business||company.sector||company.industry||Object.keys(company.metrics||{}).length),as_of:company.as_of,source:company.source,source_url:company.source_url,status:company.identity_only?'partial':'cached'},financials:{present:!!f.reports?.length,as_of:report.period_end,source:report.source||f.source,source_url:report.source_url||f.source_url,status:'cached'},events:{present:!!events.length,as_of:eventDates.sort().at(-1),source:[...new Set(events.map(e=>e.source).filter(x=>typeof x==='string'&&x))].join('；'),source_url:events.find(e=>stockResearchSourceURL(e.url))?.url,status:'cached'}};
  return Object.entries(stockSourceModules).map(([key,label])=>{const row=indexed.get(key);if(row)return {...row,key,label:typeof row.label==='string'&&row.label?row.label:label};const fallback=old[key];const modulePatterns={history:/调整日线|历史日线|价格历史/,company:/公司档案|公司简介|公司资料|公司与财报/,financials:/财报|报表/,events:/新闻|资讯|报道/},failure=stockList(item.gaps).map(g=>typeof g==='string'?g:g?.label||g?.message||'').find(text=>modulePatterns[key].test(text)&&/(?:HTTP\s*(?:Error)?\s*\d{3}|forbidden|unauthori[sz]ed|timeout|来源.*失败)/i.test(text)),failureStatus=failure?/(?:\b403\b|forbidden)/i.test(failure)?'blocked':'error':null;return {key,label,status:failureStatus||(fallback.present?fallback.status:'missing'),source:fallback.source,source_url:fallback.source_url,as_of:fallback.as_of,via:fallback.present?'stored_record':'',reason:failure?failureStatus==='blocked'&&fallback.present?'来源拒绝本次访问，已有记录仍保留。':failure:fallback.present?'状态来自已有研究记录，尚无本次逐模块连接结果。':'尚未取得这类资料。'};});
}
function stockSourceDiagnostics(item,rows){
  const result=[];
  for(const row of rows){for(const detail of stockList(row.diagnostics)){const text=typeof detail==='string'?detail:detail?.detail||detail?.reason||'';if(text)result.push({label:row.label,text});}if(typeof row.reason==='string'&&stockSourceReason(row.reason,row.status)!==row.reason.trim())result.push({label:row.label,text:row.reason});}
  for(const gap of stockList(item.gaps)){const text=typeof gap==='string'?gap:gap?.label||gap?.message||'';if(/(?:HTTP\s*(?:Error)?\s*\d{3}|forbidden|unauthori[sz]ed|Traceback|stack trace|\/private\/|\/opt\/)/i.test(text))result.push({label:'原始获取记录',text});}
  const seen=new Set();return result.filter(row=>{const key=row.label+'|'+row.text;if(seen.has(key))return false;seen.add(key);return true;});
}
function stockSourceViaLabel(value){return ({public_cache:'公共原始缓存',local_public_cache:'公共原始缓存',cache:'已有缓存',cached:'已有缓存',previous_cache:'保留旧资料',retained:'保留旧资料',stored_record:'已有记录',direct:'公开源直取',live:'来源直取',fallback:'备用来源',native_opend:'当前账号OpenD'})[value]||'';}
function stockSourceLinksMarkup(row){
  const links=Array.isArray(row.source_links)?row.source_links.filter(link=>link&&typeof link==='object'&&!Array.isArray(link)):[];
  if(!links.length)return '';
  const labels={revenue:'营业收入',net_income:'净利润',operating_cash_flow:'经营现金流',capital_expenditure:'资本开支'};
  return `<ul class="stock-source-links" aria-label="${esc(row.label)}逐项来源">${links.map((link,index)=>{const url=stockResearchSourceURL(link.source_url),source=typeof link.source==='string'&&link.source?link.source:'来源待确认',date=stockSourceDate(link.as_of),fetched=stockSourceDate(link.fetched_at,true),via=stockSourceViaLabel(link.via),fields=Array.isArray(link.fields)?[...new Set(link.fields.filter(field=>typeof field==='string'&&field).map(field=>labels[field]||field.slice(0,80)))]:[];return `<li data-source-index="${index}"><p class="stock-source-link-name">${url?`<a href="${esc(url)}" target="_blank" rel="noopener noreferrer">${esc(source)} ↗</a>`:esc(source)}</p>${fields.length?`<small class="stock-source-fields">${fields.map(esc).join(' · ')}</small>`:''}<dl><div><dt>${row.key==='financials'?'报告期末':'资料日期'}</dt><dd>${esc(date||'待取得')}</dd></div><div><dt>来源采集时间</dt><dd>${esc(fetched?fetched+' 北京时间':'未记录')}</dd></div></dl>${via?`<span class="stock-source-via">${esc(via)}</span>`:''}</li>`;}).join('')}</ul>`;
}
function stockSourceStatusMarkup(item){
  const rows=stockSourceRows(item),statuses={available:'已取得',partial:'部分资料',missing:'尚未取得',blocked:'来源拒绝访问',forbidden:'来源拒绝访问',permission_denied:'权限待开通',error:'获取失败',stale:'日期偏旧',pending:'待获取',cached:'缓存可用'},diagnostics=stockSourceDiagnostics(item,rows);
  return `<article class="stock-research-card stock-source-status" aria-label="研究数据来源" data-live-key="stock-source-status"><div class="stock-card-head"><h3>研究数据来源</h3><span>行情、报告期与采集时间分别列示</span></div><div class="stock-source-grid">${rows.map(row=>{const key=Object.hasOwn(statuses,row.status)?row.status:'missing',url=stockResearchSourceURL(row.source_url),date=stockSourceDate(row.as_of),fetched=stockSourceDate(row.fetched_at,true),source=typeof row.source==='string'&&row.source?row.source:'来源待确认',via=stockSourceViaLabel(row.via),reason=stockSourceReason(row.reason,key),links=stockSourceLinksMarkup(row),clockLabel=row.fetched_at_basis==='latest_recorded_source_time'?'最近来源采集记录':'采集时间';return `<section class="stock-source-module" data-source-module="${esc(row.key)}" data-source-state="${key}" data-live-key="stock-source-${esc(row.key)}"><div><strong>${esc(row.label)}</strong><span class="stock-source-badge">${row.via==='stored_record'&&key==='cached'?'已有资料':statuses[key]}</span></div><p class="stock-source-name">${url&&!links?`<a href="${esc(url)}" target="_blank" rel="noopener noreferrer">${esc(source)} ↗</a>`:esc(source)}</p><dl class="stock-source-summary-dates"><div><dt>${row.key==='financials'?'报告期末':row.key==='events'?'最近事件日期':'资料日期'}</dt><dd>${esc(date||'待取得')}</dd></div><div><dt>${clockLabel}</dt><dd>${esc(fetched?fetched+' 北京时间':'未记录')}</dd></div></dl>${via?`<span class="stock-source-via">${esc(via)}</span>`:''}${links}${reason?`<p class="stock-source-reason">${esc(reason)}</p>`:''}</section>`;}).join('')}</div>${diagnostics.length?`<details class="stock-source-diagnostics" data-live-key="stock-source-diagnostics"><summary>查看来源诊断 <span>${diagnostics.length}项</span></summary>${diagnostics.map(row=>`<div><strong>${esc(row.label)}</strong><pre>${esc(row.text)}</pre></div>`).join('')}</details>`:''}</article>`;
}
function stockResearchGapsMarkup(item){
  const technical=/(?:HTTP\s*(?:Error)?\s*\d{3}|forbidden|unauthori[sz]ed|Traceback|stack trace|\/private\/|\/opt\/)/i,personal=[],gaps=[],seen=new Set();
  for(const gap of stockList(item.gaps)){const text=typeof gap==='string'?gap:gap?.label||gap?.message||'资料待核验';if(technical.test(text)||seen.has(text))continue;seen.add(text);if(/尚未填写.*(?:持有|关注).*理由|尚未保存.*(?:持有|关注).*理由/.test(text))personal.push(text);else gaps.push(text);}
  return `${gaps.length?`<div class="stock-research-gaps"><strong>仍需核验的资料</strong><ul>${gaps.map(text=>`<li>${esc(text)}</li>`).join('')}</ul></div>`:''}${personal.length?`<div class="stock-personal-review-note"><strong>个人复核准备</strong>${personal.map(text=>`<p>${esc(text)}</p>`).join('')}<button type="button" class="text-button" data-stock-tab="thesis">填写关注理由 →</button></div>`:''}`;
}
function stockOverviewMarkup(item){
  const p=item.price||{},v=item.valuation||{},d=item.dividend||{},company=item.company||{},portfolio=item.portfolio||{},gaps=stockList(item.gaps),changes=stockList(item.changes),thesis=item.thesis||{};
  const desc=company.description||company.business||company.summary,hasEvidence=Array.isArray(p.history)&&p.history.length>0||Array.isArray(p.raw_history)&&p.raw_history.length>0||stockNumber(p.value)||Array.isArray(item.financials?.reports)&&item.financials.reports.length>0||Array.isArray(item.events)&&item.events.length>0||!!desc||!!Object.keys(company.metrics||{}).length,empty=!item.updated_at||!hasEvidence,busy=!!(stockAnalysisRefreshPending||stockAnalysisData?.running||stockResearch?.loading);
  return `<div class="stock-research-summary"><span>${empty?'个股资料待获取':'最新观察'}</span><p>${esc(empty?'后台尚未生成这只股票的研究结果，可等待定时更新或手动更新。':item.summary||stockHeadline(item))}</p><button type="button" class="button primary stock-research-fetch" data-stock-refresh-current ${busy?'disabled':''}>${busy?'正在读取个股资料…':empty?'获取这只股票研究':'更新个股资料'}</button>${empty?'<small class="stock-research-empty-note">无需先收藏；获取研究资料不会新增持仓或修改目标价。</small>':''}</div>${stockSourceStatusMarkup(item)}<div class="stock-research-metrics">${stockMetric('最新可得价格',stockValue(p.value??p.price)+' <em>'+esc(item.currency)+'</em>',p.date||p.quote_date||'价格日期待核验')}${stockMetric('市盈率 TTM',stockValue(v.pe_ttm??v.pe),'估值口径以证据来源为准')}${stockMetric('税前TTM股息率',stockWeight(d.ttm_yield??d.yield),'过去12个月派息口径')}${stockMetric('组合占比',stockWeight(portfolio.weight),portfolio.note||portfolio.denominator||'当前持仓合并')}</div><div class="stock-research-grid"><article class="stock-research-card"><h3>公司资料</h3><div class="stock-company-classification">${[company.sector,company.industry,company.country].filter(Boolean).map(x=>`<span>${esc(x)}</span>`).join('')||'<span>行业资料待取得</span>'}</div><p>${esc(desc||'公司业务资料尚未取得，保留缺口。')}</p><div class="stock-fact-row"><span>市净率</span><strong>${stockValue(v.pb)}</strong></div><div class="stock-fact-row"><span>市值</span><strong>${stockNumber(v.market_cap)?fmt(v.market_cap/1e8,2)+' 亿 '+esc(item.currency):'—'}</strong></div><div class="stock-fact-row"><span>过去12个月每股现金派息</span><strong>${stockValue(d.ttm_dividend,4)} ${esc(item.currency)}</strong></div></article><article class="stock-research-card"><h3>组合影响</h3>${stockPortfolioMarkup(item)}<p class="help">${esc(portfolio.risk_note||'复核个股和同一发行人的合计暴露，结合自己的持有期限与现金安排。')}</p></article></div><article class="stock-research-card stock-price-panel"><div class="stock-card-head"><h3>价格走势</h3><span>${esc(!p.history?.length&&p.raw_history?.length?'备用未复权收盘价':p.adjustment||p.method||'使用同一来源已收盘价格')}</span></div>${stockPriceChartMarkup(p.history?.length?p.history:p.raw_history?.length?p.raw_history:item.price_history||[])}<div class="stock-price-stats"><span>近30日 <strong class="${profitClass(p.return_30d)}">${stockPct(p.return_30d)}</strong></span><span>近一年 <strong class="${profitClass(p.return_1y)}">${stockPct(p.return_1y)}</strong></span><span>距观察期高点 <strong>${stockNumber(p.drawdown)?'−'+fmt(Math.abs(p.drawdown)*100,1)+'%':'—'}</strong></span></div><p class="help">${esc(!p.history?.length&&p.raw_history?.length?p.raw_history_note||'未复权日线仅供价格观察，区间回报与回撤待核验。':'调整收盘价包含来源的分红与拆分调整，未计入个人税费及汇率影响。')}</p></article><article class="stock-research-card"><h3>最新变化与复核事项</h3>${changes.map(c=>typeof c==='string'?`<p class="stock-change">${esc(c)}</p>`:`<div class="stock-change ${c.severity==='high'||c.severity==='warning'?'warning':''}"><strong>${esc(c.label||c.title||'观察事项')}</strong><p>${esc(c.detail||c.message||'')}</p>${c.date?`<small>${esc(c.date)}</small>`:''}</div>`).join('')||'<p class="help">尚无可核验的变化记录。更新资料后，与上一次研究快照对照。</p>'}${thesis.text||thesis.thesis?`<div class="stock-thesis-preview"><span>我的持有理由</span><p>${esc(thesis.text||thesis.thesis)}</p>${thesis.review_date?`<small>计划复核 ${esc(thesis.review_date)}</small>`:''}</div>`:''}<button type="button" class="text-button" data-stock-tab="thesis">编辑关注理由与复核条件 →</button></article>${stockFinancialsMarkup(item)}${stockFinancialReviewMarkup(item)}${earningsChangesMarkup(item)}${stockEventsMarkup(item)}${stockEvidenceMarkup(item)}${stockResearchGapsMarkup(item)}<p class="stock-research-method">${esc((typeof item.method==='string'?item.method:item.method?.note)||stockAnalysisData?.method?.note||typeof stockAnalysisData?.method==='string'&&stockAnalysisData.method||'按已取得的公司、行情和持仓资料整理观察事项；尚未取得的资料保持未知。')}</p>`;
}
function stockPortfolioMarkup(item){
  const p=item.portfolio||{},granted=p.employer_grant||p.all_employer_grants,accounts=stockList(p.accounts);
  return `<div class="stock-fact-row"><span>合并人民币市值</span><strong>${stockNumber(p.value_cny)?money(p.value_cny):'—'}</strong></div><div class="stock-fact-row"><span>占整体组合</span><strong>${stockWeight(p.weight)}</strong></div><div class="stock-fact-row"><span>同一发行人合计占比</span><strong>${stockWeight(p.issuer_weight)}</strong></div><div class="stock-fact-row"><span>现仓浮动盈亏</span><strong class="${granted?'':profitClass(p.profit_cny)}">${granted?'公司激励成本不适用':stockNumber(p.profit_cny)?signMoney(p.profit_cny):'成本待补'}</strong></div><div class="stock-portfolio-accounts">${accounts.map(a=>`<span>${esc(typeof a==='string'?a:a.name||a.account||'账户')}${typeof a==='object'&&stockNumber(a.value_cny)?' '+money(a.value_cny):''}</span>`).join('')}</div>`;
}
function stockPriceChartMarkup(points){
  const valid=stockList(points).map(x=>({date:x.date||x.time,close:Number(x.close??x.price??x.value)})).filter(x=>x.date&&Number.isFinite(x.close)&&x.close>0).sort((a,b)=>String(a.date).localeCompare(String(b.date)));
  if(valid.length<2)return '<div class="stock-chart-empty">暂无足够的同口径历史价格</div>';
  const values=valid.map(x=>x.close),lo=Math.min(...values),hi=Math.max(...values),pad=Math.max((hi-lo)*.15,hi*.005),min=lo-pad,max=hi+pad,coords=valid.map((x,i)=>[42+i/(valid.length-1)*560,145-(x.close-min)/(max-min)*120]);
  return `<div class="stock-price-chart"><svg viewBox="0 0 640 175" role="img" aria-label="${esc(valid[0].date+'至'+valid.at(-1).date+'价格走势，首日'+valid[0].close+'，末日'+valid.at(-1).close)}"><line x1="42" y1="25" x2="603" y2="25" stroke="#e9eef5" stroke-dasharray="3 4"/><line x1="42" y1="85" x2="603" y2="85" stroke="#e9eef5" stroke-dasharray="3 4"/><line x1="42" y1="145" x2="603" y2="145" stroke="#e9eef5"/><text x="0" y="29">${fmt(max,1)}</text><text x="0" y="149">${fmt(min,1)}</text><polyline points="${coords.map(x=>x.join(',')).join(' ')}" stroke="#4779b7" stroke-width="2.1" fill="none" stroke-linecap="round" stroke-linejoin="round"/><circle cx="${coords.at(-1)[0]}" cy="${coords.at(-1)[1]}" r="3.5" fill="#4779b7"/><text x="42" y="170">${esc(valid[0].date)}</text><text x="603" y="170" text-anchor="end">${esc(valid.at(-1).date)}</text></svg></div>`;
}
function stockFinancialsMarkup(item){
  const f=item.financials||{},r=f.latest||f.reports?.[0],annual=stockList(f.reports).filter(x=>x.period_type==='annual').slice(0,4);
  if(!r)return `<article class="stock-research-card"><h3>业绩与现金流</h3><p class="help">尚未取得可核验的公司财务报表，经营变化保持待核验。</p></article>`;
  const fields={revenue:'营业收入',net_income:'净利润',operating_cash_flow:'经营活动现金流',capital_expenditure:'资本开支（报表原值）'},finite=value=>typeof value==='number'&&Number.isFinite(value);
  const known=row=>row.unit==='currency_units'&&typeof row.currency==='string'&&/^[A-Z]{3}$/.test(row.currency),amount=(row,key,withCurrency=true)=>!finite(row[key])?'—':known(row)?fmt(row[key]/1e8,2)+(withCurrency?' 亿 '+esc(row.currency):''):'<span class="stock-financial-unit-pending">单位待核</span>';
  const raw=row=>`<dl>${Object.entries(fields).map(([key,label])=>`<div><dt>${label}</dt><dd>${finite(row[key])?esc(String(row[key]))+(known(row)?' '+esc(row.currency):'（单位待核）'):'未取得'}</dd></div>`).join('')}</dl>`;
  return `<article class="stock-research-card stock-financials"><div class="stock-card-head"><h3>业绩与现金流</h3><span>${esc(r.period_end||'报告期待核验')} · ${r.period_type==='annual'?'年度':r.period_type==='quarterly'||r.period_type==='quarter'?'季度':r.period_type==='half_year'?'半年度':r.period_type==='year_to_date'?'年初至今累计':'原报告期'}</span></div><div class="stock-financial-values">${Object.entries(fields).map(([key,label])=>stockMetric(label,amount(r,key))).join('')}</div>${!known(r)?'<p class="help stock-financial-unit-note">原始金额单位尚未明确，暂不换算为亿元；下方保留来源原值供核对。</p>':''}${known(r)&&stockNumber(f.revenue_growth_yoy)?`<p class="help">最近可比年度营收同比 <strong class="${profitClass(f.revenue_growth_yoy)}">${stockPct(f.revenue_growth_yoy)}</strong></p>`:''}<p class="help">${esc(f.note||'金额按原财报币种及报告期列示，未与其他上市份额的每股指标混算。')}${f.source_url?` <a href="${esc(stockSourceURL(f.source_url))}" target="_blank" rel="noopener noreferrer">报表来源 ↗</a>`:''}</p><details class="stock-financial-raw"><summary>查看本期报表原始值</summary>${raw(r)}</details>${annual.length?`<details class="stock-financial-history"><summary>查看最近 ${annual.length} 期年度报表</summary><p class="help">金额单位已明确的记录按亿元展示；其余显示单位待核，可展开查看未经缩放的原值。</p><div class="table-wrap"><table><thead><tr><th>报告期 / 币种</th><th class="numeric">营业收入（亿）</th><th class="numeric">净利润（亿）</th><th class="numeric">经营现金流（亿）</th><th class="numeric">资本开支（亿）</th></tr></thead><tbody>${annual.map(x=>`<tr><td>${esc(x.period_end)}<small class="asset-code">${esc(x.currency||'币种待核验')}</small>${!known(x)?`<details class="stock-financial-raw stock-financial-raw-row"><summary>查看原始值</summary>${raw(x)}</details>`:''}</td>${Object.keys(fields).map(key=>`<td class="numeric">${amount(x,key,false)}</td>`).join('')}</tr>`).join('')}</tbody></table></div></details>`:''}</article>`;
}
function stockFinancialReviewMarkup(item){
  const review=item.financial_review;if(!review||typeof review!=='object'||!Array.isArray(review.checks))return '';
  const finite=value=>typeof value==='number'&&Number.isFinite(value),currency=typeof review.currency==='string'&&/^[A-Z]{3}$/.test(review.currency)?review.currency:'',knownUnits=review.unit==='currency_units';
  const statuses={calculated:'已核算',partial:'部分可核算',missing:'资料不足',conflict:'口径冲突',stale:'报告期偏旧',not_applicable:'不适用'},status=value=>statuses[value]||'待核验',statusKey=value=>Object.hasOwn(statuses,value)?value:'missing';
  const amount=value=>finite(value)&&currency&&knownUnits?`${fmt(value/1e8,2)} 亿 ${esc(currency)}`:'—';
  const reading=check=>check.status!=='calculated'||!finite(check.value)?'—':check.unit==='percent'?(finite(check.value*100)?fmt(check.value*100,2)+'%':'—'):check.unit==='multiple'?fmt(check.value,2)+' 倍':check.unit==='amount'?amount(check.value):'—';
  const safeURL=value=>{try{const url=new URL(value);return url.protocol==='https:'&&!url.username&&!url.password&&!/\s/.test(value)?url.href:'';}catch{return '';}};
  const sourceURL=safeURL(review.source_url);
  const inputLabels={net_income:'净利润',revenue:'营业收入',operating_cash_flow:'经营活动现金流',capital_expenditure:'资本支出（报表原值）'},checks=review.checks.filter(check=>check&&typeof check==='object');
  const raw=value=>finite(value)?fmt(value,2)+(currency&&knownUnits?' '+esc(currency):'（金额单位待确认）'):'未取得';
  const fieldEvidence=(check,key)=>{
    const evidence=check.status==='calculated'&&check.evidence&&typeof check.evidence==='object'&&!Array.isArray(check.evidence)?check.evidence[key]:null;
    if(!evidence||typeof evidence!=='object'||Array.isArray(evidence))return '';
    const url=safeURL(evidence.source_url),sign=evidence.capital_expenditure_convention==='cash_flow_signed'?'现金流量表带符号原值':evidence.capital_expenditure_convention==='outflow_positive'?'支出记正值':evidence.capital_expenditure_convention?'支出符号待核验':'';
    return `<small class="stock-financial-field-evidence">${url?`<a href="${esc(url)}" target="_blank" rel="noopener noreferrer">${esc(evidence.source||'该字段来源')} ↗</a>`:esc(evidence.source||'该字段来源待确认')}<span>${esc(evidence.period_end||'报告期待确认')} · ${evidence.period_type==='annual'?'年度':evidence.period_type==='quarterly'?'季度':'报告期间待确认'} · ${esc(evidence.currency||'币种待确认')}</span><span>${evidence.unit==='currency_units'?'原币金额单位':'金额单位待确认'}${sign?' · '+sign:''}</span></small>`;
  };
  return `<article class="stock-research-card stock-financial-review" aria-label="财务质量复核"><div class="stock-card-head"><div><h3>财务质量复核</h3><p class="stock-financial-review-period">${esc(review.period_end||'报告期待确认')} · ${review.period_type==='annual'?'年度报表':'报告期间待确认'} · ${esc(currency||'财报币种待确认')}</p></div><span class="stock-financial-review-status" data-financial-review-status="${statusKey(review.status)}">${status(review.status)}</span></div><div class="stock-financial-review-checks">${checks.map(check=>`<section class="stock-financial-review-check" data-financial-review-key="${esc(check.key||'unknown')}"><span class="stock-financial-review-label">${esc(check.label||'报表复核项')}</span><strong data-financial-review-value>${reading(check)}</strong><span class="stock-financial-review-check-status" data-check-status="${statusKey(check.status)}">${status(check.status)}</span><p>${esc(check.reason||'计算依据待核验。')}</p></section>`).join('')}</div>${review.applicability_note?`<p class="stock-financial-review-applicability">${esc(review.applicability_note)}</p>`:''}${Array.isArray(review.notes)&&review.notes.length?`<ul class="stock-financial-review-notes">${review.notes.filter(note=>typeof note==='string').map(note=>`<li>${esc(note)}</li>`).join('')}</ul>`:''}<p class="stock-financial-review-verification">这里核对算术与口径，来源数据仍待对照公司原始披露。</p><p class="stock-financial-review-source">报表来源：${sourceURL?`<a href="${esc(sourceURL)}" target="_blank" rel="noopener noreferrer">${esc(review.source||'查看报表来源')} ↗</a>`:esc(review.source||'待取得')}${!sourceURL?' · 原文链接待核验':''}</p><details class="stock-financial-review-details"><summary>查看公式与报表依据</summary><dl class="stock-financial-review-metadata"><div><dt>报告起止日</dt><dd>${review.period_start?esc(review.period_start)+' → '+esc(review.period_end||'期末待确认'):'完整起止日未取得；报告期末 '+esc(review.period_end||'待确认')}</dd></div><div><dt>披露日期</dt><dd>${esc(review.published_at||'未取得，不能视为报告期末已知')}</dd></div><div><dt>金额口径</dt><dd>${currency&&knownUnits?'原财报 '+esc(currency)+'，未换算报价币种':'原财报金额单位或币种待确认'}</dd></div><div><dt>复核方法</dt><dd>${esc(review.version||'版本待确认')}</dd></div></dl>${checks.map(check=>`<section class="stock-financial-review-formula"><strong>${esc(check.label||'报表复核项')}</strong><p>${esc(check.formula||'公式待确认')}</p><dl>${Object.entries(check.inputs&&typeof check.inputs==='object'&&!Array.isArray(check.inputs)?check.inputs:{}).map(([key,value])=>`<div><dt>${esc(inputLabels[key]||key)}</dt><dd>${raw(value)}${fieldEvidence(check,key)}</dd></div>`).join('')||'<div><dt>原始金额</dt><dd>所需输入尚未取得或未通过口径核验</dd></div>'}</dl></section>`).join('')}</details></article>`;
}
function stockEventsMarkup(item){
  const events=stockList(item.events);
  return `<article class="stock-research-card stock-events"><h3>近期资讯与事件</h3>${events.length?events.slice(0,8).map(e=>`<div class="stock-event"><span>${esc(e.date||'日期待核验')} · ${esc(e.source||'来源待核验')}</span>${e.url?`<a href="${esc(stockSourceURL(e.url))}" target="_blank" rel="noopener noreferrer">${esc(e.title||'查看事件原文')} ↗</a>`:`<strong>${esc(e.title||'事件待核验')}</strong>`}${e.document_url?`<a href="${esc(stockSourceURL(e.document_url))}" target="_blank" rel="noopener noreferrer">公告PDF ↗</a>`:''}${e.original_verified===false?`<small>${esc(e.note||'原文内容待核验')}</small>`:''}</div>`).join(''):'<p class="help">暂无已取得的可核验资讯；不表示没有重要事件。</p>'}<p class="help">媒体报道待核实。按发布时间与原始来源核对，未自动判断利好、利空或交易结论。</p></article>`;
}

function stockEvidenceStatus(value){return ({available:'已取得',missing:'未取得',not_supported:'暂不支持',stale:'日期偏旧',partial:'资料不全',conflict:'资料有冲突',pending:'待更新'})[value]||'待核验';}
function stockEvidenceMarkup(item){
  const evidence=stockList(item.evidence);
  return `<details class="stock-evidence"><summary>本次使用的证据与日期 <span>${evidence.length} 项</span></summary>${evidence.length?`<div class="stock-evidence-list">${evidence.map(e=>`<div><strong>${esc(e.label||e.name||e.field||'资料')}</strong><span>${esc(e.value??stockEvidenceStatus(e.status))}<small>${esc(e.date||e.as_of||'日期待核验')} · ${esc(e.source||'来源待补')}${e.note?' · '+esc(e.note):''}</small></span>${e.url?`<a href="${esc(stockSourceURL(e.url))}" target="_blank" rel="noopener noreferrer">来源 ↗</a>`:''}</div>`).join('')}</div>`:'<p class="help">尚未取得可展示的证据明细；价格、估值、公司资料按各自实际日期核验。</p>'}</details>`;
}
function stockThesisMarkup(item){
  const t=stockResearch?.draft||item.thesis||{},c=t.conditions||{},text=t.text||t.thesis||'';
  return `<form id="stock-thesis-form" class="stock-thesis-form"><p class="help">记录为什么持有、什么变化值得复核。持仓与自选共用这份研究记录。</p><label>关注 / 持有理由<textarea name="thesis" rows="5" maxlength="2000" placeholder="例如：关注现金流与持续分红；复核公司业务是否符合最初判断">${esc(text)}</textarea></label><div class="stock-thesis-fields"><label>计划复核日期<input name="review_date" type="date" min="${esc(dateToday())}" value="${esc(t.review_date||'')}"></label><label>组合占比超过多少时复核（%）<input name="max_weight_percent" type="number" min="0.01" max="100" step="any" value="${c.max_weight_percent??''}" placeholder="选填"></label><label>距近一年高点回落多少时复核（%）<input name="max_drawdown_percent" type="number" min="0.01" max="100" step="any" value="${c.max_drawdown_percent??''}" placeholder="选填"></label></div><p class="help">阈值用来提醒你重新检查持有理由，实际回撤口径见价格资料。这里保存研究条件，不改变配置目标。</p><div class="form-error" role="alert"></div><div class="stock-thesis-actions"><span>${t.updated_at?'上次保存 '+esc(t.updated_at.replace('T',' ').slice(0,16)):'尚未保存关注理由'}</span><button class="button primary" type="submit">保存关注与复核</button></div></form>`;
}
function stockHistoryMarkup(item){
  const history=stockList(item.history),selected=history.find((x,i)=>String(x.id??x.at??x.date??i)===stockResearchSnapshot),current=item.price||{};
  return `<div class="stock-history-intro"><h3>研究记录与历史对照</h3><p>保留每次取得资料时的快照，查看价格、估值与组合影响的变化。</p></div>${selected?stockCompareMarkup(item,selected):''}<div class="table-wrap stock-history-table"><table><thead><tr><th>记录日期</th><th class="numeric">价格</th><th class="numeric">PE TTM</th><th class="numeric">组合占比</th><th>当时观察</th><th></th></tr></thead><tbody>${history.map((x,i)=>{const p=x.price||{},v=x.valuation||{},port=x.portfolio||{},id=String(x.id??x.at??x.date??i);return `<tr data-live-key="stock-history-${esc(id)}"><td>${esc((x.at||x.created_at||x.date||'日期待核验').replace('T',' ').slice(0,16))}</td><td class="numeric">${stockValue(typeof x.price==='number'?x.price:p.value??p.price)}</td><td class="numeric">${stockValue(x.pe_ttm??v.pe_ttm)}</td><td class="numeric">${stockWeight(x.weight??port.weight)}</td><td class="stock-history-summary">${esc(x.summary||stockHeadline(x))}</td><td><button type="button" class="text-button" data-stock-snapshot="${esc(id)}">对照</button></td></tr>`;}).join('')||'<tr><td colspan="6" class="empty">尚无历史研究记录。更新资料后会保留可对照的快照。</td></tr>'}</tbody></table></div><p class="help">历史研究中的价格及仓位按当时记录展示，实际资产仍以当前持仓账本为准。</p>`;
}
function stockCompareMarkup(item,previous){
  const p=item.price||{},old=typeof previous.price==='number'?previous.price:previous.price?.value??previous.price?.price,oldVal=previous.valuation||{},oldPort=previous.portfolio||{};
  return `<div class="stock-history-compare"><strong>与 ${esc((previous.at||previous.created_at||previous.date||'所选记录').slice(0,10))} 对照</strong><div>${[['价格',stockValue(old),stockValue(p.value??p.price)],['市盈率 TTM',stockValue(previous.pe_ttm??oldVal.pe_ttm),stockValue(item.valuation?.pe_ttm)],['组合占比',stockWeight(previous.weight??oldPort.weight),stockWeight(item.portfolio?.weight)]].map(([label,a,b])=>`<p><span>${label}</span><span>${a} <i>→</i> ${b}</span></p>`).join('')}</div><p class="help">${esc(previous.summary||stockHeadline(previous))}</p></div>`;
}
document.addEventListener('click',e=>{
  const b=e.target.closest('button');if(!b)return;
  if(b.hasAttribute('data-stock-analysis')){if($('#product-dialog')?.open)$('#product-dialog').close();return openStockResearch(b.dataset.stockSymbol,b.dataset.stockCurrency,b.dataset.stockName);}
  if(b.hasAttribute('data-stock-refresh'))return withBusyButton(b,()=>refreshStockAnalysis());
  if(b.hasAttribute('data-stock-refresh-current')&&stockResearch)return withBusyButton(b,()=>refreshStockAnalysis(stockResearch.symbol,stockResearch.currency));
  if(b.dataset.stockTab&&stockResearch){stockResearch.tab=b.dataset.stockTab;renderStockResearch();return;}
  if(b.dataset.stockSnapshot&&stockResearch){stockResearchSnapshot=b.dataset.stockSnapshot;renderStockResearch();}
});
document.addEventListener('input',e=>{const f=e.target.closest('#stock-thesis-form');if(f&&stockResearch){stockResearchDirty=true;const conditions={};for(const key of ['max_weight_percent','max_drawdown_percent']){const v=field(f,key).value;if(v!=='')conditions[key]=Number(v);}stockResearch.draft={text:field(f,'thesis').value,review_date:field(f,'review_date').value,conditions};}});
document.addEventListener('submit',e=>{
  if(e.target.id!=='stock-thesis-form'||!stockResearch)return;e.preventDefault();const f=e.target,r=stockResearch;
  submit(f,async()=>{const conditions={};for(const key of ['max_weight_percent','max_drawdown_percent']){const v=field(f,key).value;if(v!=='')conditions[key]=Number(v);}
    const result=await api('/api/stock-analysis/thesis',{symbol:r.symbol,currency:r.currency,thesis:field(f,'thesis').value,review_date:field(f,'review_date').value,conditions});
    if(stockResearch!==r)return;stockResearchDirty=false;delete stockResearch.draft;if(result.item)stockResearch.item=result.item;else{stockResearch.item={...(stockResearch.item||{}),thesis:result.thesis||{text:field(f,'thesis').value,review_date:field(f,'review_date').value,conditions}};}
    stockRememberDetail(stockResearch.item);toast('已保存关注理由与复核条件');renderStockResearch();await loadStockAnalysis(true);
  });
});
