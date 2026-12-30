'use strict';
let dividendDiscoveryMarket='CNY',dividendDiscoverySearch='',dividendDiscoveryScope='all',dividendDiscoverySort='score',dividendDiscoveryMarketChosen=false,dividendDiscoveryPreferenceApplied=false,dividendDiscoveryRequest=0,dividendDiscoveryLoading=null,dividendDiscoveryTimer=null;
const dividendDiscoveryCache={},dividendDiscoveryFetched={},dividendDiscoveryPending=new Set();
const dividendMarketNames={CNY:'A股',HKD:'港股',USD:'美股'};
const dividendPreferenceMarkets={CN_A:'CNY',HK:'HKD',US:'USD'};
const ddNumber=v=>typeof v!=='boolean'&&v!==''&&v!=null&&Number.isFinite(Number(v));
const ddPercent=v=>ddNumber(v)?fmt(v*100,2)+'%':'—';
const ddDrawdown=v=>ddNumber(v)?(Number(v)===0?'':'−')+fmt(Math.abs(v)*100,2)+'%':'—';
const ddList=v=>Array.isArray(v)?v.filter(Boolean):v?[String(v)]:[];
const ddText=v=>typeof v==='string'?v:v?.detail||v?.message||v?.label||'';
function dividendDiscoveryData(){return dividendDiscoveryCache[dividendDiscoveryMarket];}
function ddSymbol(value,currency){
 let symbol=String(value||'').trim().toUpperCase();
 if(/^HK\.\d{1,5}$/.test(symbol))symbol=String(Number(symbol.slice(3))).padStart(4,'0')+'.HK';
 else if(/^(SH|SZ)\.\d{6}$/.test(symbol))symbol=symbol.slice(3)+(symbol.startsWith('SH.')?'.SS':'.SZ');
 else if(symbol.startsWith('US.'))symbol=symbol.slice(3);
 else if(symbol.endsWith('.SH'))symbol=symbol.slice(0,-3)+'.SS';
 else if(/^\d+\.HK$/.test(symbol))symbol=String(Number(symbol.slice(0,-3))).padStart(4,'0')+'.HK';
 else if(currency==='HKD'&&/^\d{4,5}$/.test(symbol))symbol=String(Number(symbol)).padStart(4,'0')+'.HK';
 else if(currency==='CNY'&&/^\d{6}$/.test(symbol))symbol+=/^[569]/.test(symbol)?'.SS':'.SZ';
 return symbol;
}
function ddArchived(w){return !!w&&(w.active===false||w.active===0||w.archived===true);}
function ddWatchLevels(w){const levels=Array.isArray(w?.target_prices)&&w.target_prices.length?w.target_prices:ddNumber(w?.target_price)?[{price:w.target_price,confirmed:true}]:[];return levels.filter(level=>ddNumber(level.price)&&Number(level.price)>0);}
function ddFallbackTarget(f,w){
 const q=f.quote||{},p=w?.profile||{},today=String(state?.as_of||dateToday()).slice(0,10),issues=[];
 const quote=[{price:p.price,date:p.quote_date,currency:p.currency,source:p.quote_source||p.source,error:p.error,symbol:p.symbol,price_basis:p.price_basis,origin:'watch_profile'},{...q,date:q.date||q.quote_date,origin:'ranking_quote'}].filter(v=>ddNumber(v.price)&&Number(v.price)>0&&v.currency===f.currency&&(!v.symbol||ddSymbol(v.symbol,f.currency)===f.symbol)).sort((a,b)=>String(b.date||'').localeCompare(String(a.date||'')))[0]||{};
 const date=quote.date,stamp=typeof date==='string'&&/^\d{4}-\d{2}-\d{2}$/.test(date)?Date.parse(date+'T00:00:00Z'):NaN,age=(Date.parse(today+'T00:00:00Z')-stamp)/86400000;
 const basis=String(quote.price_basis||'').toLowerCase(),adjusted=(basis.includes('adjusted')&&!basis.includes('unadjusted'))||/(?<!未)(?<!非)(?<!不)复权/.test(basis)||/(?<![a-z])(?:qfq|hfq)(?![a-z])/i.test(basis);
 const inferred=f.symbol.endsWith('.HK')?'HKD':/\.(SS|SZ)$/.test(f.symbol)?'CNY':'USD';
 const valid=inferred===f.currency&&ddNumber(quote.price)&&Number(quote.price)>0&&!quote.error&&!!quote.source&&!adjusted&&Number.isFinite(age)&&new Date(stamp).toISOString().slice(0,10)===date&&age>=0&&age<=4;
 if(!valid)issues.push('报价的币种、日期或有效性待核对');
 const confirmed=ddWatchLevels(w).filter(level=>level.confirmed===true).map(level=>Number(level.price)),target=confirmed.length?Math.max(...confirmed):null;
 const ty=ddNumber(w?.target_yield)&&Number(w.target_yield)>0?Number(w.target_yield):null;
 const savedCondition=valid&&quote.origin==='watch_profile'&&['unknown','unset','waiting','reached'].includes(w?.condition)?w.condition:'unknown';
 const condition=ddArchived(w)?'archived':w?savedCondition:'unset';
 const entry=['waiting','reached'].includes(condition)&&ddNumber(w.entry_price)?Number(w.entry_price):null;
 if(ty&&valid&&savedCondition==='unknown')issues.push('最低股息率条件所需的同源TTM资料待核对');
 return {quote_price:inferred===f.currency&&!adjusted&&ddNumber(quote.price)?Number(quote.price):null,quote_date:date||null,quote_source:quote.source||null,quote_currency:quote.currency||null,quote_available:valid,quote_issues:issues,confirmed_target_price:target,price_distance:valid&&target!==null?Number(quote.price)/target-1:null,condition,entry_price:entry,entry_distance:valid&&entry>0?Number(quote.price)/entry-1:null,target_yield:ty,notes:[]};
}
function dividendDiscoveryItems(){
 const d=dividendDiscoveryData(),rows=[...(d?.items||[]),...(d?.unranked||[]),...ddList(d?.excluded).filter(f=>typeof f==='object').map(f=>({...f,_dd_excluded:true}))],result=new Map();
 for(const f of rows){if(f.currency!==dividendDiscoveryMarket)continue;const symbol=ddSymbol(f.symbol,f.currency);result.set(symbol+'|'+f.currency,{...f,symbol,key:symbol+'|'+f.currency,_dd_from_ranking:true});}
 for(const w of typeof watchItems!=='undefined'?watchItems:[]){
  if(w.provider!=='yahoo'||w.currency!==dividendDiscoveryMarket||['short_bond','bond','long_bond'].includes(w.asset_class))continue;
  const symbol=ddSymbol(w.symbol,w.currency),key=symbol+'|'+w.currency,old=result.get(key)||{},profile=w.profile||{},held=!!old.held||!!w.positions?.length;
  const row={...old,key,symbol,currency:w.currency,name:old.name||w.identity?.display_name||w.name||symbol,held,position_ids:old.position_ids||w.positions?.map(p=>p.id)||[],watched:true,watch_id:w.id,archived:ddArchived(w),watch:old.watch||w,watch_profile:old.watch_profile||profile,can_analyze:old.can_analyze??(w.asset_class==='equity'&&w.strategy==='direct'&&!ddArchived(w)),quote:old.quote||{},metrics:old.metrics||{},score:old.score??null,gaps:old.gaps||['派息与价格历史尚待核验'],target_prices:old.target_prices||w.target_prices||[],target_price:old.target_price??w.target_price,target_yield:old.target_yield??w.target_yield,note:old.note??w.note};
  if(!row.target_status)row.target_status=ddFallbackTarget(row,w);
  if(!ddNumber(row.metrics.cash_yield_ttm)&&profile.currency===w.currency&&!profile.error&&!profile.history_error&&ddNumber(w.ttm_yield))row.metrics={...row.metrics,watch_cash_yield_ttm:w.ttm_yield};
  result.set(key,row);
 }
 return [...result.values()].map(f=>{const watch=f.watch||null;return {...f,target_status:f.target_status||ddFallbackTarget(f,watch),target_prices:f.target_prices||watch?.target_prices||[]};});
}
function ddPrimaryMarket(){return dividendPreferenceMarkets[state?.settings?.dividend_market_preference]||'CNY';}
function ddApplyPreference(){if(!dividendDiscoveryPreferenceApplied&&state){dividendDiscoveryPreferenceApplied=true;if(!dividendDiscoveryMarketChosen)dividendDiscoveryMarket=ddPrimaryMarket();}}
function ddIsExcluded(f){return f._dd_excluded||['excluded','ineligible'].includes(f.eligibility?.status);}
function ddHasComparableScore(f){const model=dividendDiscoveryData()?.model_version||dividendDiscoveryData()?.method?.version;return f.currency===dividendDiscoveryMarket&&!ddIsExcluded(f)&&ddNumber(f.score)&&(!model||f.model_version===model);}
function ddCanAnalyze(f){if(f.can_analyze===false)return false;const watch=f.watch||{};if(f.security_type&&f.security_type!=='EQUITY')return false;if(!f.security_type&&watch.strategy&&watch.strategy!=='direct')return false;return f.can_analyze===true||f.security_type==='EQUITY'||ddHasComparableScore(f);}

function dividendDiscoveryMarkup(){
 ddApplyPreference();const d=dividendDiscoveryData(),c=d?.coverage||{},busy=!!(d?.running||dividendDiscoveryPending.has(dividendDiscoveryMarket)),primary=ddPrimaryMarket();
 return `<article class="panel dd-ranking"><div class="panel-head"><div><h2>${esc(dividendMarketNames[dividendDiscoveryMarket])} · 股票统一排行榜</h2><p>主要市场 ${esc(dividendMarketNames[primary])} · 评分基准 ${esc(d?.as_of||'待取得')}</p></div><button type="button" class="button" data-dd-refresh ${busy?'disabled':''}>${busy?'正在更新…':'↻ 更新行情 / 评分'}</button></div><div class="dd-market-line"><div class="dd-markets" role="group" aria-label="红利股票市场">${Object.entries(dividendMarketNames).map(([market,label])=>`<button type="button" data-dd-market="${esc(market)}" aria-pressed="${dividendDiscoveryMarket===market}">${esc(label)} <small>${esc(market)}</small></button>`).join('')}</div>${primary!==dividendDiscoveryMarket?'<button type="button" class="text-button" data-dd-prefer>设为主要市场</button>':''}</div><div class="dd-toolbar"><input type="search" id="dd-search" aria-label="搜索红利股票" placeholder="搜索股票名称或代码" value="${esc(dividendDiscoverySearch)}"><select id="dd-scope" aria-label="筛选红利股票">${[['all','全部股票'],['watched','仅看收藏'],['held','已持仓'],['reached','达到自设条件'],['ranked','已评分'],['archived','已归档']].map(([value,label])=>`<option value="${value}" ${dividendDiscoveryScope===value?'selected':''}>${label}</option>`).join('')}</select><select id="dd-sort" aria-label="股票排序">${[['score','评分从高到低'],['target','距目标价最近']].map(([value,label])=>`<option value="${value}" ${dividendDiscoverySort===value?'selected':''}>${label}</option>`).join('')}</select><span>${dividendDiscoveryItems().filter(f=>f.watched&&!f.archived).length}只收藏 · ${c.scored??d?.items?.length??0}只已评分</span></div>${ddCommunityUpdateMarkup(d)}<p class="dd-ranking-guide">同市场、同模型统一按分数排行；收藏和持仓只作标记，不改变评分与名次。</p><p class="dd-band-guide">黄色仅表示距档位≤8%；每只股票独立刻度，不代表买卖信号。</p>${busy?`<div class="dd-progress" role="status"><i></i>正在获取行情、现金派息与财报${d?.progress?.total?' · '+esc(d.progress.processed??0)+' / '+esc(d.progress.total):''}，保留已有结果</div>`:''}${d?.error?`<div class="notice amber">${esc(d.error)}，保留上次有效资料。</div>`:''}<div id="dd-results">${dividendDiscoveryResultsMarkup()}</div><div class="dd-add"><div><strong>补充候选股票</strong><span>当前${esc(dividendMarketNames[dividendDiscoveryMarket])} · 核验后加入同一列表</span></div><form id="dd-add-form"><input name="symbol" required maxlength="30" aria-label="补充红利股票代码" placeholder="${dividendDiscoveryMarket==='CNY'?'例如 600900.SS':dividendDiscoveryMarket==='HKD'?'例如 0941.HK':'例如 KO'}"><button type="submit" class="button" ${busy?'disabled':''}>获取并核验</button></form></div>${ddPortfolioMarkup(d?.portfolio_context)}${ddMethodMarkup(d)}<details class="dd-sources"><summary>数据源与覆盖</summary><p>历史股息率和评分按上方共同历史基准计算；现价与个人目标条件分别按该行报价日期核对。</p>${d?.universe_method?`<p>${esc(d.universe_method)}</p>`:''}${d?.schedule?`<p>${esc(d.schedule)}</p>`:''}${ddList(d?.sources).map(source=>`<div><strong>${esc(source.name||'数据来源')}</strong><span>${esc(source.date||source.as_of||'日期见具体资料')}</span><p>${esc(source.note||'')}</p>${source.url?`<a href="${esc(safeDiscoveryURL(source.url))}" target="_blank" rel="noopener noreferrer">来源 ↗</a>`:''}</div>`).join('')}</details></article>`;
}
function ddPortfolioMarkup(context){
 if(!context)return '';
 return `<div class="dd-portfolio"><div><span>我的红利策略仓位</span><strong>${ddPercent(context.weight)}</strong><small>目标 ${ddNumber(context.target_percent)?fmt(context.target_percent,1)+'%':'待确认'} · ${context.confirmed?'已确认':'尚未确认'}</small></div><p>${esc(context.note||'红利策略属于股票类子集，结合整体仓位观察。')}${ddNumber(context.gap_cny)?'<small>已记录配置缺口 '+money(context.gap_cny)+'</small>':''}</p><button class="text-button" data-go="allocation">查看配置 →</button></div>`;
}
function dividendDiscoveryResultsMarkup(){
 const query=dividendDiscoverySearch.trim().toLowerCase();
 const rows=dividendDiscoveryItems().filter(f=>!query||`${f.name} ${f.symbol} ${f.note||''}`.toLowerCase().includes(query)).filter(f=>dividendDiscoveryScope==='archived'?f.archived:!f.archived||f._dd_from_ranking).filter(f=>dividendDiscoveryScope==='all'||dividendDiscoveryScope==='archived'||dividendDiscoveryScope==='held'&&f.held||dividendDiscoveryScope==='watched'&&f.watched||dividendDiscoveryScope==='ranked'&&ddHasComparableScore(f)||dividendDiscoveryScope==='reached'&&f.target_status?.condition==='reached');
 const scoreOrder=(a,b)=>(ddHasComparableScore(b)?Number(b.score):-Infinity)-(ddHasComparableScore(a)?Number(a.score):-Infinity)||String(a.symbol).localeCompare(String(b.symbol));
 rows.sort((a,b)=>{if(dividendDiscoverySort==='target'){const ad=ddNumber(a.target_status?.price_distance)?Math.abs(Number(a.target_status.price_distance)):Infinity,bd=ddNumber(b.target_status?.price_distance)?Math.abs(Number(b.target_status.price_distance)):Infinity;if(ad!==bd)return ad-bd;}return scoreOrder(a,b);});
 const main=rows.filter(ddHasComparableScore),pending=rows.filter(f=>!ddIsExcluded(f)&&!ddHasComparableScore(f)),excluded=rows.filter(ddIsExcluded);
 if(!rows.length){const data=dividendDiscoveryData(),hasData=dividendDiscoveryItems().length>0,running=data?.running||dividendDiscoveryPending.has(dividendDiscoveryMarket);return `<div class="dd-empty" role="status"><h3>${!data?'正在读取后台已保存结果':hasData?'暂无符合筛选的股票':running?'后台正在更新榜单':'后台尚未生成榜单结果'}</h3><p>${!data?'打开页面只读取已有资料。':hasData?'可调整市场或筛选，或补充候选代码。':running?'结果保存后会在这里显示。':'可等待定时更新或手动更新；新增代码可使用下方“获取并核验”。'}</p></div>`;}
 return `${main.length?`<div class="dd-rank-list">${main.map(ddRowMarkup).join('')}</div>`:''}${pending.length?`<section class="dd-pending" aria-label="待评分股票"><div class="dd-secondary-heading"><h3>待评分 <span>${pending.length}只</span></h3><p>资料不足或评分口径待核对；保留目标价与社区观点，不以0分代替。</p></div>${pending.map(ddRowMarkup).join('')}</section>`:''}${excluded.length?`<section class="dd-excluded" aria-label="不参与本版评分"><div class="dd-secondary-heading"><h3>不参与本版评分 <span>${excluded.length}只</span></h3><p>按证券类型或适用规则单列，具体原因见各行。</p></div>${excluded.map(ddRowMarkup).join('')}</section>`:''}`;
}
function ddTargetsMarkup(f){const w=f.watch||f,levels=ddWatchLevels(w);return levels.length?levels.map((level,i)=>`<span class="dd-target-chip ${level.confirmed===true?'confirmed':'unconfirmed'}" title="${esc('我的目标价'+(i+1)+' · '+(level.confirmed===true?'已确认':'未启用'))}"><small>目标价${i+1}</small><strong>${fmt(level.price,2)}</strong>${level.confirmed===true?'':'<em>未启用</em>'}</span>`).join(''):`<span class="dd-target-unset">${f.watched?'未设置目标价':'收藏后设置'}</span>`;}
function ddCommunityItems(f){return ddList(f.community_reference?.items).filter(item=>item.original_verified===true&&item.source_readable!==false&&!['unverified','blocked','future','duplicate','superseded'].includes(item.status)&&item.source_url&&safeDiscoveryURL(item.source_url)!=='#');}
function ddCommunityProposals(f){return ddList(f.community_reference?.proposals).filter(p=>p&&typeof p==='object');}
function ddProposalLevels(p){const prices=new Map();for(const level of ddList(p?.target_prices)){if(!ddNumber(level.price)||Number(level.price)<=0)continue;const key=Number(level.price).toPrecision(12),old=prices.get(key);if(!old||old.can_copy!==true&&level.can_copy===true)prices.set(key,level);}return [...prices.values()];}
function ddCopyProposalLevels(p){const seen=new Set();return ddProposalLevels(p).filter(level=>{const key=Number(level.price).toPrecision(12);if(level.can_copy!==true||['blocked','invalid','expired'].includes(level.status)||seen.has(key))return false;seen.add(key);return true;});}
function ddProposalCanDisplay(f,p){
 const today=dateToday(),until=p?.valid_until;
 return f.currency==='CNY'&&ddSymbol(p?.symbol,p?.currency)===f.symbol&&p?.currency===f.currency&&p.can_copy===true&&p.status==='current'&&typeof until==='string'&&/^\d{4}-\d{2}-\d{2}$/.test(until)&&Number.isFinite(Date.parse(until))&&new Date(Date.parse(until)).toISOString().slice(0,10)===until&&until>=today&&ddProposalLevels(p).some(level=>level.can_copy===true&&!['blocked','invalid','expired'].includes(level.status));
}
function ddProposalCanCopy(f,p){return !f.archived&&!ddArchived(f.watch)&&ddProposalCanDisplay(f,p);}
function ddCommunityPrice(item,currency){
 const values=[],seen=new Set();
 if(ddNumber(item.price_low)&&ddNumber(item.price_high))values.push(fmt(item.price_low,2)+'–'+fmt(item.price_high,2));
 for(const price of [item.price_value,...ddList(item.price_levels).map(level=>typeof level==='object'?level.price:level),...ddList(item.target_levels).map(level=>typeof level==='object'?level.price:level)]){if(!ddNumber(price))continue;const key=Number(price).toPrecision(12);if(seen.has(key))continue;seen.add(key);values.push(fmt(price,2));}
 const value=values.join(' / ');
 const operator=({at_or_below:'≤',at_or_above:'≥',below:'<',above:'>',near:'约',approximately:'约',lte:'≤',gte:'≥',lt:'<',gt:'>','<':'<','>':'>','≤':'≤','≥':'≥','约':'约'})[item.price_operator]||'';
 return value?(operator?esc(operator)+' ':'')+value+' '+esc(currency):'价格未明确';
}
function ddCommunityIntent(item){
 if(item.intent==='opinion')return '作者观点（未给价位）';
 const intent=String(item.intent||'');
 if(/cost|executed|transaction|purchase_record|historical_trade/.test(intent))return '历史成本 / 成交';
 if(/take_profit|sell|exit|reduce|trim/.test(intent))return '止盈 / 减仓意愿';
 if(/fair|valuation|theoretical|model/.test(intent))return '作者估值 / 情景价';
 if(/add|accumulate/.test(intent))return '加仓意愿';
 if(/entry|buy/.test(intent))return '愿买意愿';
 return item.original_intent||item.intent||'价格意图待核对';
}
function ddCommunityHistory(item){
 const today=String(state?.as_of||dateToday()).slice(0,10),date=String(item.published_at||'').slice(0,10),age=(Date.parse(today+'T00:00:00Z')-Date.parse(date+'T00:00:00Z'))/86400000;
 return ['historical','stale'].includes(item.status)||Number.isFinite(age)&&age>90;
}
function ddCommunitySourceGroups(items){
 const groups=new Map();
 for(const item of items){let source=item.source_url;try{const url=new URL(source);source=url.origin+url.pathname+(url.pathname==='/s'?url.search:'');}catch{}
  const author=item.author_id||item.platform+'|'+item.author,key=author+'|'+source+'|'+String(item.published_at||'').slice(0,10);
  if(!groups.has(key))groups.set(key,{author:item.author,platform:item.platform,date:String(item.published_at||'').slice(0,10),items:[]});groups.get(key).items.push(item);
 }
 return [...groups.values()];
}
function ddCommunitySourceSummaryMarkup(group,currency){
 const labels=new Map(),notes=group.items.flatMap(item=>ddList(item.quality_notes).map(ddText)),historical=group.items.some(ddCommunityHistory),doubt=notes.some(note=>/错误|矛盾|不一致|不成立|错用|误算|误价|算错/.test(note)),review=group.items.some(item=>ddList(item.quality_notes).length&&(item.eligible===false||item.eligible_for_buy_price_statistics===false||item.eligible_as_recommendation===false));
 for(const item of group.items){const intent=ddCommunityIntent(item),original=String(item.original_intent||''),label=/[\u4e00-\u9fff]/.test(original)&&original!==intent?intent+' · '+original:intent;if(!labels.has(label))labels.set(label,new Set());labels.get(label).add(item.intent==='opinion'?esc(item.reason||''):ddCommunityPrice(item,currency));}
 return `<div class="dd-community-quote ${doubt?'has-doubt':review?'needs-review':''}"><div class="dd-community-quote-author"><strong>${esc(group.author||'作者待核验')}</strong><span>${esc(group.platform||'公开平台')} · <time>${esc(group.date||'日期待核验')}</time></span>${historical?'<b class="historical">历史观点</b>':''}${doubt||review?`<b class="review">${doubt?'有疑点':'待复核'}</b>`:''}</div>${[...labels].map(([label,prices])=>`<div class="dd-community-quote-prices"><span>${esc(label)}</span><strong>${[...prices].join(' / ')}</strong></div>`).join('')}</div>`;
}
function ddCommunitySummaryMarkup(f){
 const items=ddCommunityItems(f),authors=new Set(items.map(item=>item.author_id||item.platform+'|'+item.author)).size,proposals=ddCommunityProposals(f),proposal=proposals.find(p=>ddProposalCanDisplay(f,p)),key=f.key||f.symbol+'|'+f.currency;
 if(!items.length&&!proposal&&f.currency!=='CNY')return '';
 return `<div class="dd-community-strip"><div class="dd-community-strip-head"><strong>公共社区观点 <small>${items.length}条 · ${authors}位作者</small></strong><button type="button" class="dd-community-peek" data-dd-community="${esc(key)}">${items.length||proposal?'展开详细分析':'查看资料缺口'} ↗</button></div>${items.length?`<div class="dd-community-quote-grid">${ddCommunitySourceGroups(items).map(group=>ddCommunitySourceSummaryMarkup(group,f.currency)).join('')}</div>`:'<span class="dd-community-strip-empty">尚无可核对的原作者价位</span>'}</div>`;
}
function ddCommunityGapText(gap){
 const value=typeof gap==='string'?gap:gap?.user_message||gap?.message||gap?.summary||gap?.detail||'';
 return /cache miss|traceback|non-retryable|HTTP\s*\d|[45]\d\d\s+(?:error|forbidden)|robots|\bopen\(|fetch failed|not accessible|cannot be opened/i.test(value)?'公开原文尚未完成核验，暂不列入参考。':value;
}
function ddCommunityUpdateTime(value){
 if(!value)return '';
 try{const parts=new Intl.DateTimeFormat('en-CA',{timeZone:'Asia/Shanghai',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hourCycle:'h23'}).formatToParts(new Date(value)),part=key=>parts.find(p=>p.type===key)?.value||'';return part('month')+'-'+part('day')+' '+part('hour')+':'+part('minute');}catch{return '';}
}
function ddCommunityUpdateMarkup(data){
 const update=data?.community_update||ddList(data?.items).find(row=>row.community_reference?.update_status)?.community_reference?.update_status||{},success=update.last_success_at,review=success||update.initial_review_date,reviewDate=String(review||'').slice(0,10),next=ddCommunityUpdateTime(update.next_run_at),active=update.auto_enabled===true,status=update.status;
 let text=(reviewDate?'社区资料核验 '+reviewDate:'社区资料核验日期待取得')+' · ';
 if(!active)text+='尚未安排定时检索';
 else{const schedule=update.schedule_label||'每周六10:00';text+=schedule+(/复核/.test(schedule)?'':'复核')+(/北京时间/.test(schedule)?'':'（北京时间）');if(next)text+=' · '+(success?'下次 ':'首次定时检索 ')+next;}
 if(['failed','overdue'].includes(status))text+=' · '+(status==='failed'?'本次复核未完成':'复核已延后')+'，保留上次资料'+(success?'（上次成功 '+String(success).slice(0,10)+'）':'');
 const raw=String(update.last_error||''),error=raw&&/cache miss|traceback|HTTP|exception|runtimeerror|errno|stack|\/[U]sers\/|\/private\/|\/tmp\//i.test(raw)?'本次公开资料检索未完成，等待后续复核。':raw.slice(0,200);
 return `<div class="dd-community-update ${['failed','overdue'].includes(status)?'needs-review':''}" role="status"><span>${esc(text)}</span><small>${active?'维护电脑需在线并运行桌面应用；':''}行情刷新不触发社区检索。</small>${error&&['failed','overdue'].includes(status)?`<details><summary>查看复核说明</summary><p>${esc(error)}</p></details>`:''}</div>`;
}
function ddCommunityListMarkup(values,label){const list=ddList(values).map(ddText).filter(Boolean);return list.length?`<div class="dd-community-notes"><strong>${esc(label)}</strong><ul>${list.map(value=>`<li>${esc(value)}</li>`).join('')}</ul></div>`:'';}
function ddProposalSourcesMarkup(p){const sources=ddList(p.fundamental_sources).filter(source=>source?.url&&safeDiscoveryURL(source.url)!=='#');return sources.length?`<div class="dd-community-notes"><strong>基本面依据</strong>${sources.map(source=>`<p><a href="${esc(safeDiscoveryURL(source.url))}" target="_blank" rel="noopener noreferrer">${esc(source.title||'公开原始资料')} ↗</a>${source.date?' · '+esc(source.date):''}</p>`).join('')}</div>`:'';}
function ddCommunityMediaMarkup(item){
 const media=item.media_evidence;if(!media)return '';
 return `<details class="dd-community-media"><summary>图文依据 · ${media.analysis_method==='multimodal_direct'?'直接读图 · ':''}正文 + ${Number(media.image_count)||0}张配图 · ${item.evidence_origin==='image'?'本观点出自图'+Number(item.evidence_image_index):'本观点出自正文'}</summary><p>视觉复核 ${esc(media.reviewed_at||'')} · ${esc(media.reviewer||'')}。记录作者原意，未作为已核实的行情或收益。</p>${ddList(media.images).map(image=>`<div><strong>图${Number(image.index)}</strong><p>${esc(image.summary||'')}</p></div>`).join('')}<p>图片按原帖顺序；查看原文可核对原图。</p></details>`;
}
function ddCommunitySampleMarkup(f){const sample=f.community_reference?.buy_sample||{},count=Number.isInteger(sample.author_count)&&sample.author_count>=0?sample.author_count:0;return `<div class="dd-community-sample"><strong>近期合格愿买作者 ${count}位</strong><p>${ddNumber(sample.median)?'可比点价中位数 '+fmt(sample.median,2)+' '+esc(f.currency):'样本数量或价格口径不足，暂不计算中位数。'}</p><p>一作者多档只算一份，所见样本不代表市场共识。</p></div>`;}
function ddCommunityMarkup(f){
 const reference=f.community_reference||{},items=ddCommunityItems(f),proposals=ddCommunityProposals(f),gaps=[...new Set(ddList(reference.source_gaps).map(ddCommunityGapText).filter(Boolean))];
 if(!items.length&&!proposals.length&&f.currency!=='CNY')return '';
 return `<section class="dd-community" aria-label="社区心理价参考"><div class="dd-community-head"><h3>公共社区图文与价位参考</h3><span>与个人目标独立</span></div><p class="dd-community-help">记录作者当时的价格判断；愿买价、作者估值、止盈价分别展示。个人已确认目标与历史评分保持独立。</p>${ddCommunitySampleMarkup(f)}${items.map(item=>`<article class="dd-community-item"><div class="dd-community-item-head"><strong>${esc(item.author||'作者待核验')}</strong><span>${esc(item.platform||'公开平台')} · <time>${esc(String(item.published_at||'日期待核验').slice(0,10))}</time>${item.status==='historical'?' · 历史参考':item.status==='stale'?' · 较早观点':''}</span></div><div class="dd-community-value"><span>${esc(ddCommunityIntent(item))}</span><strong>${item.intent==='opinion'?'未给明确价格':ddCommunityPrice(item,f.currency)}</strong></div>${item.title?`<p class="dd-community-title">${esc(item.title)}</p>`:''}${item.reason?`<p>${esc(item.reason)}</p>`:''}${ddCommunityMediaMarkup(item)}${ddCommunityListMarkup(item.quality_notes,'核对提示')}${ddCommunityListMarkup(item.risks,'风险')}<a href="${esc(safeDiscoveryURL(item.source_url))}" target="_blank" rel="noopener noreferrer">查看作者原文 ↗</a></article>`).join('')||'<p class="dd-community-empty">暂未取得作者、日期与价格意图均可核对的公开观点。</p>'}${proposals.map(p=>`<article class="dd-community-proposal"><div class="dd-community-item-head"><strong>${esc(p.title||'待确认建议')} · ${esc(({expired:'已过期',blocked:'待补证据',invalid:'待核对',current:'未启用'})[p.status]||'待核对')}</strong><span>${p.reviewer?esc(p.reviewer)+' · ':''}复核 ${esc(p.reviewed_at||'待核对')} · 有效至 ${esc(p.valid_until||'待明确')}</span></div><div class="dd-proposal-levels">${ddProposalLevels(p).map(level=>`<div><strong>${fmt(level.price,2)} ${esc(f.currency)}</strong><span>${esc(level.label||'观察档位')}</span>${level.rationale?`<p>${esc(level.rationale)}</p>`:''}</div>`).join('')}</div><p class="dd-community-help">有效期为本次资料复核截止日，并非预计到价日。</p>${p.method?`<p><b>方法：</b>${esc(ddText(p.method))}</p>`:''}${ddCommunityListMarkup(p.assumptions,'计算假设')}${ddCommunityListMarkup(p.risks,'方案风险')}${ddCommunityListMarkup(p.notes,'采纳前核对')}${ddCommunityListMarkup(p.issues,'待核事项')}${ddProposalSourcesMarkup(p)}${ddProposalCanCopy(f,p)?`<button type="button" class="button" data-dd-community-draft="${esc(f.key||f.symbol+'|'+f.currency)}" data-dd-proposal="${esc(p.id||'')}">带入未启用草稿</button>`:`<p class="dd-community-help">${f.archived?'归档自选仅供查看。':'此方案暂不可带入草稿。'}</p>`}</article>`).join('')}${gaps.length?`<div class="dd-community-gaps"><strong>资料缺口</strong><ul>${gaps.map(gap=>`<li>${esc(gap)}</li>`).join('')}</ul></div>`:''}</section>`;
}
function ddOpenCommunityDraft(f,proposal){
 if(!ddProposalCanCopy(f,proposal))return toast('方案已过期或条件尚未核对，暂不可带入');
 const existing=(typeof watchItems!=='undefined'?watchItems:[]).find(w=>w.provider==='yahoo'&&w.currency===f.currency&&ddSymbol(w.symbol,w.currency)===f.symbol)||f.watch;
 if(ddArchived(existing))return toast('归档自选仅供查看');
 const levels=Array.isArray(existing?.target_prices)&&existing.target_prices.length?existing.target_prices.map(level=>({...level})):ddNumber(existing?.target_price)?[{price:existing.target_price,confirmed:true}]:[],seen=new Set(levels.filter(level=>ddNumber(level.price)).map(level=>Number(level.price).toPrecision(12)));
 let added=0,limited=false;
 for(const level of ddProposalLevels(proposal)){
  if(level.can_copy!==true||['blocked','invalid','expired'].includes(level.status))continue;
  const price=Number(level.price),key=price.toPrecision(12);if(seen.has(key))continue;
  if(levels.length>=12){limited=true;continue;}
  levels.push({price,confirmed:false});seen.add(key);added++;
 }
 openWatch({...existing,name:existing?.name||f.name,symbol:f.symbol,currency:f.currency,provider:'yahoo',asset_class:existing?.asset_class||'equity',strategy:existing?.strategy||'direct',investment_style:existing?.investment_style||'dividend',region:existing?.region||'CN',target_prices:levels});
 const sourceIds=new Set(ddCopyProposalLevels(proposal).flatMap(level=>ddList(level.source_ids))),sourceURLs=new Set(),sources=ddCommunityItems(f).filter(item=>{if(!sourceIds.has(item.id)||sourceURLs.has(item.source_url))return false;sourceURLs.add(item.source_url);return true;});
 const form=$('#watch-form'),notice=document.createElement('section');notice.id='watch-community-draft';notice.className='dd-draft-notice';notice.setAttribute('aria-label','社区草稿研究依据，只读');
 notice.innerHTML=`<strong>已带入 ${added} 档未启用草稿</strong><p>新增档位未启用提醒；已有档位及关注理由保留。关闭窗口不会保存。</p>${limited?'<p>已达到12档上限，其余建议未追加；已有档位未截断。</p>':''}<p>${esc(proposal.title||'社区观察价草案')} · 复核 ${esc(proposal.reviewed_at||'待核对')} · 有效至 ${esc(proposal.valid_until)}</p>${proposal.method?`<p>${esc(ddText(proposal.method))}</p>`:''}${ddCommunityListMarkup(proposal.notes,'采纳前核对')}${ddProposalSourcesMarkup(proposal)}${sources.map(item=>`<p>${esc(item.author)} · ${esc(String(item.published_at||'').slice(0,10))} · <a href="${esc(safeDiscoveryURL(item.source_url))}" target="_blank" rel="noopener noreferrer">原文 ↗</a></p>`).join('')}`;
 $('.form-grid',form).insertAdjacentElement('beforebegin',notice);
}
function ddConditionLabel(value){return {unset:'未设观察条件',unknown:'条件资料待核验',waiting:'继续观察',reached:'已达自设条件',archived:'已归档'}[value]||'条件资料待核验';}
function ddRowActions(f){const w=f.watch,archived=f.archived;return `<div class="dd-row-actions">${w||f.watch_id?`<button type="button" class="button" data-watch-edit="${esc(f.watch_id||w.id)}" ${archived?'disabled':''}>条件</button><button type="button" class="button" data-watch-detail="${esc(f.watch_id||w.id)}">档案</button>${archived?'':`<button type="button" class="text-button" data-watch-buy="${esc(f.watch_id||w.id)}">记录买入</button>`}`:f.security_type==='ETF'?`<button type="button" class="button" data-dd-follow="${esc(f.key)}">＋ 收藏</button>`:f.security_type==='EQUITY'||ddNumber(f.score)?`<button type="button" class="button" data-dd-watch="${esc(f.key)}">＋ 收藏</button>`:`<button type="button" class="button" data-dd-fetch="${esc(f.key)}">获取资料</button>`}${ddCanAnalyze(f)?`<button type="button" class="button dd-analysis-button" data-stock-analysis data-stock-symbol="${esc(f.symbol)}" data-stock-currency="${esc(f.currency)}" data-stock-name="${esc(f.name)}">个股分析</button>`:''}</div>`;}
function ddBandQuote(f){
 const t=f.target_status||{},price=Number(t.quote_price),date=t.quote_date,today=String(state?.as_of||dateToday()).slice(0,10);
 if(t.quote_available!==true||t.quote_currency!==f.currency||!ddNumber(t.quote_price)||price<=0||!t.quote_source||!/^\d{4}-\d{2}-\d{2}$/.test(date||''))return null;
 const stamp=Date.parse(date+'T00:00:00Z'),age=(Date.parse(today+'T00:00:00Z')-stamp)/86400000;
 if(!Number.isFinite(age)||new Date(stamp).toISOString().slice(0,10)!==date||age<0||age>4)return null;
 const candidates=[f.watch_profile,f.watch?.profile,f.quote].filter(Boolean),chosen=candidates.find(q=>Number(q.price)===price&&(q.quote_date||q.date)===date&&q.currency===f.currency&&(q.quote_source||q.source)===t.quote_source);
 const basis=String(chosen?.price_basis||'').toLowerCase(),adjusted=(basis.includes('adjusted')&&!basis.includes('unadjusted'))||/(?<!未)(?<!非)(?<!不)复权/.test(basis)||/(?<![a-z])(?:qfq|hfq)(?![a-z])/i.test(basis);
 const inferred=f.symbol.endsWith('.HK')?'HKD':/\.(SS|SZ)$/.test(f.symbol)?'CNY':'USD';
 return adjusted||inferred!==f.currency?null:price;
}
function ddPriceBandModel(f){
 const personal=new Map();
 for(const level of ddWatchLevels(f.watch||f)){const price=Number(level.price),old=personal.get(price);if(!old||level.confirmed===true)personal.set(price,{price,confirmed:level.confirmed===true});}
 const levels=[...personal.values()].sort((a,b)=>a.price-b.price),confirmed=levels.filter(l=>l.confirmed),proposal=ddCommunityProposals(f).find(p=>ddProposalCanDisplay(f,p)),reviewed=proposal?ddCopyProposalLevels(proposal).map(l=>({...l,price:Number(l.price),confirmed:false})).sort((a,b)=>a.price-b.price):[],current=ddBandQuote(f);
 const values=[...levels,...reviewed].map(l=>l.price);if(current!==null)values.push(current);
 const min=values.length?Math.min(...values):null,max=values.length?Math.max(...values):null,span=min===null?0:max-min;
 const position=price=>span>0?6+(price-min)/span*88:50;
 const highest=confirmed.length?confirmed.at(-1).price:null,priceReached=current!==null&&highest!==null&&current<=highest;
 const next=current===null||highest===null?null:priceReached?confirmed.filter(l=>l.price<current).at(-1)?.price??null:highest;
 const nearest=current===null||!reviewed.length?null:reviewed.reduce((best,l)=>Math.abs(l.price-current)<Math.abs(best.price-current)?l:best).price;
 return {levels,confirmed,proposal,reviewed,current,min,max,span,position,highest,priceReached,next,nearest};
}
function ddBandDistanceMarkup(current,price,label){
 if(current===null||price===null)return '';
 const distance=price/current-1,near=Math.abs(distance)<=.08+1e-12;
 return `<span class="dd-band-distance ${near?'dd-band-near':''}" data-band-distance="${esc(distance)}"><span>${esc(label)} ${fmt(price,2)}</span><b>${distance===0?'现价同档':(distance<0?'↓ ':'↑ ')+fmt(Math.abs(distance)*100,2)+'%'}</b></span>`;
}
function ddPriceBandsMarkup(f){
 const model=ddPriceBandModel(f),t=f.target_status||{},w=f.watch||f,hasYield=ddNumber(f.target_yield??w.target_yield),hasPoints=model.levels.length||model.reviewed.length;
 const track=(levels,type)=>levels.length?`<div class="dd-band-track" role="img" aria-label="${type==='personal'?'个人目标档':'审核收息观察档'}价格位置${model.current===null?'，暂无有效现价':'，现价 '+fmt(model.current,2)}">${type==='personal'&&model.confirmed.length>1?`<i class="dd-band-range" style="left:${model.position(model.confirmed[0].price)}%;width:${model.position(model.highest)-model.position(model.confirmed[0].price)}%" aria-hidden="true"></i>`:''}${levels.map(level=>`<i class="dd-band-point ${type==='reviewed'?'reviewed':level.confirmed?'confirmed':'draft'}" style="left:${model.position(level.price)}%" data-band-price="${esc(level.price)}" title="${esc((type==='reviewed'?'审核未启用':level.confirmed?'我的已确认':'我的未启用')+' '+fmt(level.price,2))}" aria-hidden="true"></i>`).join('')}${model.current===null?'':`<i class="dd-band-current" style="left:${model.position(model.current)}%" data-band-current="${esc(model.current)}" title="现价 ${fmt(model.current,2)}" aria-hidden="true"></i>`}</div>`:'';
 const personalState=model.highest===null?'尚无已确认档':model.priceReached?'价格已达最高确认档':model.current===null?'现价位置待核对':'尚未达最高确认档';
 const personal=model.levels.length||hasYield?`<div class="dd-price-lane personal"><div class="dd-band-lane-head"><strong>个人目标档</strong><span class="${model.priceReached?'price-reached':''}">${personalState}</span></div>${track(model.levels,'personal')}<div class="dd-targets"><div>${ddTargetsMarkup(f)}</div>${hasYield?`<small>最低股息率 ${fmt(f.target_yield??w.target_yield,2)}%</small>`:''}</div><div class="dd-target-distance"><small>与最高已确认目标价</small><strong>${ddNumber(t.price_distance)?Number(t.price_distance)===0?'等于目标':(Number(t.price_distance)>0?'高于 ':'低于 ')+fmt(Math.abs(Number(t.price_distance))*100,2)+'%':'—'}</strong><span class="dd-condition ${esc(t.condition||'unknown')}">${esc(ddConditionLabel(t.condition))}</span></div>${ddBandDistanceMarkup(model.current,model.next,model.priceReached?'到下一较低确认档':'到最高确认档')}</div>`:`<div class="dd-price-lane personal dd-lane-empty"><strong>个人目标档</strong><div class="dd-targets"><span class="dd-target-unset">${f.watched?'未设置':'收藏后设置'}</span></div></div>`;
 const reviewed=model.proposal?`<div class="dd-price-lane reviewed dd-community-reviewed"><div class="dd-band-lane-head"><strong>审核收息观察档</strong><span>待确认建议 · 未启用</span></div>${track(model.reviewed,'reviewed')}<div class="dd-reviewed-levels">${model.reviewed.map(level=>`<span><b>${fmt(level.price,2)}</b><small>${esc(level.label||'观察档')}</small></span>`).join('')}</div><div class="dd-reviewed-meta"><span>复核截止 ${esc(model.proposal.valid_until)}</span><span>未写入我的目标</span></div>${ddBandDistanceMarkup(model.current,model.nearest,'现价至最近审核档')}</div>`:'<div class="dd-price-lane reviewed dd-lane-empty"><strong>审核收息观察档</strong><span>资料待补</span></div>';
 return `<section class="dd-price-bands ${hasPoints?'':'dd-bands-empty'}" aria-label="分档价格位置">${hasPoints?`<div class="dd-band-legend"><span>分档位置 · ${esc(f.currency)}</span><small><i class="confirmed"></i>确认 <i class="draft"></i>未启用 <i class="current"></i>现价</small></div>`:''}${personal}${reviewed}${hasPoints?`<div class="dd-band-scale">${model.span===0?'单一价位 '+fmt(model.min,2):'共用刻度 '+fmt(model.min,2)+' ～ '+fmt(model.max,2)}<span>分档位置，不代表内在价值</span></div>`:''}${hasPoints&&model.current===null?'<p class="dd-band-quote-missing">缺有效报价，暂不标现价位置与距离。</p>':''}</section>`;
}
function ddRowMarkup(f){
 const m=f.metrics||{},q=f.quote||{},t=f.target_status||{},excluded=ddIsExcluded(f),exclusionIssues=ddList(f.eligibility?.issues||f.rank_issues||f.issues),scored=ddHasComparableScore(f),ranked=f.rankable!==false&&scored&&ddNumber(f.rank),risks=ddList(f.risks),gaps=ddList(f.gaps),held=f.held||f.position_ids?.length,watched=f.watched||f.watch_id,archived=f.archived,price=t.quote_currency===f.currency?t.quote_price:null,priceDate=t.quote_date||q.date,dist=t.price_distance,yieldValue=m.cash_yield_ttm??m.watch_cash_yield_ttm;
 return `<details class="dd-row ${watched?'dd-personal':''}" data-live-key="dd-${esc(f.key||f.symbol+'|'+f.currency)}" data-dd-key="${esc(f.key||f.symbol+'|'+f.currency)}" data-dd-score-status="${scored?'scored':excluded?'excluded':'pending'}" data-dd-rank="${ranked?esc(f.rank):''}"><summary class="dd-summary dd-card-summary"><div class="dd-card-head"><div class="dd-identity"><span class="dd-rank">${ranked?esc(f.rank):'—'}</span><div><strong>${esc(f.name||f.symbol)}</strong><span>${esc(f.symbol)} · ${esc(f.currency)} ${held?'<b>已持仓</b>':''}${archived?'<b>已归档</b>':watched?'<b>已收藏</b>':'<b>榜单候选</b>'}</span></div></div><div class="dd-score"><small>历史粗筛分 / 100</small><strong>${scored?fmt(f.score,1):excluded?'不评分':'—'}</strong><small>${ranked?'第 '+esc(f.rank)+' 名':scored?'同类样本不足，暂无名次':excluded?'规则不适用':'资料待核验'}</small></div><div class="dd-live-price dd-stat"><small>最近可得价格</small><strong>${ddNumber(price)?fmt(price,2):'—'}</strong><span>${esc(f.currency)} · ${esc(priceDate||'价格待取得')}${t.quote_available?'':' · 待核对'}</span></div></div><div class="dd-card-metrics"><div class="dd-yield dd-stat"><small>历史TTM现金股息率</small><strong>${ddPercent(yieldValue)}</strong><span>${ddNumber(m.cash_yield_ttm)?'基准 '+esc(m.as_of||'待取得'):ddNumber(m.watch_cash_yield_ttm)?'行情口径':'待核验'}</span></div><div class="dd-drawdown dd-stat"><small>3年最大回撤</small><strong>${ddDrawdown(m.max_drawdown_3y)}</strong></div></div>${ddPriceBandsMarkup(f)}<div class="dd-card-actions">${ddRowActions(f)}<span class="dd-card-note">${esc(f.note||ddText(ddList(f.reasons)[0])||ddText(exclusionIssues[0])||'展开查看研究依据')}</span></div>${ddCommunitySummaryMarkup(f)}</summary>`+`<div class="dd-detail">${excluded?`<p class="dd-rank-gap">不参与本版评分：${esc(exclusionIssues.map(ddText).join('；')||'需使用独立的研究口径')}</p>`:''}${!excluded&&!scored&&ddNumber(f.score)?'<p class="dd-rank-gap">这份分数的模型或市场口径与当前榜单不同，待按本版重新核算，不参与当前排行。</p>':''}${scored&&!ranked?'<p class="dd-rank-gap">已评分 · 同类样本不足，暂无名次。</p>':''}${ddCommunityMarkup(f)}<div class="dd-personal-basis"><strong>我的观察条件</strong><p>${esc(ddConditionLabel(t.condition))}${ddNumber(t.entry_price)?' · 综合条件价 '+fmt(t.entry_price,3)+' '+esc(f.currency):''}</p>${ddList(t.notes).map(note=>`<small>${esc(ddText(note))}</small>`).join('')}${ddList(t.quote_issues).map(note=>`<small>${esc(ddText(note))}</small>`).join('')}<small>与目标价按现价÷最高已确认目标价−1计算；未启用档不参与判断。股息条件与目标价同时满足才标记已达条件。</small></div><div class="dd-facts"><div><span>最近可得价格</span><strong>${ddNumber(q.price??m.price)?fmt(q.price??m.price,3):'—'} ${esc(f.currency)}</strong><small>${esc(q.date||m.as_of||'价格待取得')}</small></div><div><span>市盈率 TTM</span><strong>${ddNumber(q.pe_ttm)?fmt(q.pe_ttm,2):'—'}</strong></div><div><span>市净率</span><strong>${ddNumber(q.pb)?fmt(q.pb,2):'—'}</strong></div><div><span>TTM每股现金派息</span><strong>${ddNumber(m.ttm_cash_per_share)?fmt(m.ttm_cash_per_share,4):'—'} ${esc(f.currency)}</strong></div></div><p class="dd-valuation-note">估值日期 ${esc(q.valuation_as_of||'待核验')} · 估值来源 ${esc(q.valuation_source||'待核验')}</p>${excluded?'':ddComponentsMarkup(f)}<div class="dd-history-grid"><section><h3>5年现金派息记录</h3><p>按所取得的现金事件统计，金额为每股 ${esc(f.currency)}。</p><div class="table-wrap"><table><thead><tr><th>年度</th><th class="numeric">每股现金金额</th><th class="numeric">事件数</th></tr></thead><tbody>${ddList(m.dividend_years).slice(0,5).map(year=>`<tr><td>${esc(year.year)}</td><td class="numeric">${ddNumber(year.amount)?fmt(year.amount,4):'—'}</td><td class="numeric">${year.event_count!=null?esc(year.event_count):'—'}</td></tr>`).join('')||'<tr><td colspan="3">年度派息明细待取得</td></tr>'}</tbody></table></div></section><section><h3>已取得的年度利润</h3><p>按各报告期原始财报币种展示。</p><div class="table-wrap"><table><thead><tr><th>报告期 / 币种</th><th class="numeric">净利润（亿）</th></tr></thead><tbody>${ddList(m.profit_years).slice(0,3).map(report=>`<tr><td>${esc(report.period_end||'日期待核验')}<small>${esc(report.currency||'币种待核验')}</small></td><td class="numeric">${ddNumber(report.net_income)&&report.currency?fmt(report.net_income/1e8,2):'—'}</td></tr>`).join('')||'<tr><td colspan="2">利润资料待取得</td></tr>'}</tbody></table></div></section></div>${risks.length?`<div class="dd-risks"><strong>需要复核的风险</strong><ul>${risks.map(risk=>`<li>${esc(ddText(risk))}</li>`).join('')}</ul></div>`:''}${gaps.length?`<div class="dd-gaps"><strong>资料缺口</strong><ul>${gaps.map(gap=>`<li>${esc(ddText(gap))}</li>`).join('')}</ul></div>`:''}<details class="dd-boundaries"><summary>现金派息口径与使用范围</summary><p>金额按行情源所列现金事件统计，普通股息与特别股息尚未区分，完整覆盖率未核验；现金事件历史不能直接视为普通股息安全性或未来收益。个人税费、存托费与换汇另需核对。</p><p>5年有现金派息的年度数不是未来连续派息承诺。价格历史的复权与税费口径按数据来源核对。</p></details><div class="dd-detail-footer"><span>价格 ${esc(q.date||m.as_of||'待核验')} · 历史基准 ${esc(m.as_of||'待核验')}<small>${esc(q.source||'来源见档案')}${f.model_version?' · '+esc(f.model_version):''}</small>${f.source_url?`<a href="${esc(safeDiscoveryURL(f.source_url))}" target="_blank" rel="noopener noreferrer">来源 ↗</a>`:''}</span><div>${ddCanAnalyze(f)?`<button class="button" data-stock-analysis data-stock-symbol="${esc(f.symbol)}" data-stock-currency="${esc(f.currency)}" data-stock-name="${esc(f.name)}">个股分析</button>`:''}${f.watch_id?`<button class="button" data-watch-detail="${esc(f.watch_id)}">档案</button>`:held&&f.position_ids?.length?`<button class="button" data-position-detail="${esc(f.position_ids[0])}">档案</button>`:''}<button class="button ${watched||archived?'':'primary'}" data-dd-watch="${esc(f.key||f.symbol+'|'+f.currency)}" ${watched||archived?'disabled':''}>${archived?'已归档':watched?'已收藏':'＋ 收藏'}</button></div></div>${ddProvenanceMarkup(f)}</div></details>`;
}
function ddProvenanceMarkup(f){
 const rows=ddList(f.data_provenance);if(!rows.length)return '';
 return `<details class="dd-provenance"><summary>原始响应采集记录</summary><p>采集时间用于核对原始公开资料的读取时点；实际行情日仍见价格与历史基准。</p>${rows.map(row=>`<div><strong>${esc(row.module||'公开资料模块')}</strong><span>原始响应采集 <time>${esc(row.fetched_at||'时间待核验')}</time></span>${row.original_url?`<a href="${esc(safeDiscoveryURL(row.original_url))}" target="_blank" rel="noopener noreferrer">原始来源 ↗</a>`:''}</div>`).join('')}</details>`;
}

function ddComponentsMarkup(f){
 const rows=ddList(f.score_components);if(!rows.length)return '';
 return `<section class="dd-components"><h3>可解释因子 · 本地计算</h3>${rows.map(component=>`<div><span>${esc(component.name||component.key||'评分因子')} <small>权重 ${component.weight!=null?esc(component.weight)+'%':'待披露'}</small>${component.basis?`<em>${esc(typeof component.basis==='string'?component.basis:'见因子口径')}</em>`:''}</span><i><b style="width:${Math.max(0,Math.min(100,Number(component.score)||0))}%"></b></i><strong>${ddNumber(component.points)?fmt(component.points,1)+'分':'—'}</strong></div>`).join('')}</section>`;
}
function ddMethodMarkup(d){const m=d?.method;return `<details class="dd-method"><summary>评分依据与限制</summary><p>${esc(typeof m==='string'?m:m?.note||'以已取得的现金派息、利润及价格历史进行同市场粗筛，实际权重在各股票评分拆解中显示。')}</p>${ddList(m?.limitations).map(note=>`<p>${esc(ddText(note))}</p>`).join('')}${ddList(m?.exclusions).length?`<p>本版排除：${ddList(m.exclusions).map(note=>esc(ddText(note))).join('；')}</p>`:''}<p>分数用于缩小研究范围，未将未知资料视为安全，也未替你设置买入价格。</p></details>`;}
function renderDividendDiscovery(){if(currentPage==='products'&&$('#dividend-discovery-panel')){updateViewHTML('#dividend-discovery-panel',dividendDiscoveryMarkup());if(typeof warmStockResearchEntries==='function')warmStockResearchEntries();}}
async function loadDividendDiscovery(force=false){
 ddApplyPreference();const market=dividendDiscoveryMarket;if(dividendDiscoveryLoading===market)return;
 if(!force&&Date.now()-(dividendDiscoveryFetched[market]||0)<15000)return;
 const request=++dividendDiscoveryRequest;dividendDiscoveryLoading=market;
 try{const data=await api('/api/dividend-discovery?market='+encodeURIComponent(market));dividendDiscoveryCache[market]=data;dividendDiscoveryFetched[market]=Date.now();if(request!==dividendDiscoveryRequest||market!==dividendDiscoveryMarket)return;renderDividendDiscovery();if(data.running)scheduleDividendDiscoveryPoll();}
 catch(error){if(request===dividendDiscoveryRequest){dividendDiscoveryCache[market]={...(dividendDiscoveryCache[market]||{}),error:error.message};renderDividendDiscovery();}}
 finally{if(request===dividendDiscoveryRequest)dividendDiscoveryLoading=null;}
}
function scheduleDividendDiscoveryPoll(){clearTimeout(dividendDiscoveryTimer);dividendDiscoveryTimer=setTimeout(()=>{if(currentPage==='products'&&productsSection==='discovery'&&productDiscoveryKind==='dividend')loadDividendDiscovery(true);},2500);}
async function refreshDividendDiscovery(body={},quiet=false){
 const market=body.currency||body.market||dividendDiscoveryMarket;if(dividendDiscoveryPending.has(market)||dividendDiscoveryCache[market]?.running)return;dividendDiscoveryPending.add(market);renderDividendDiscovery();
 try{await api('/api/dividend-discovery/refresh',body);if(!quiet)toast(body.symbol?'正在核验股票现金派息资料':'正在更新红利股票候选');dividendDiscoveryFetched[market]=0;if(market===dividendDiscoveryMarket)await loadDividendDiscovery(true);scheduleDividendDiscoveryPoll();}
 catch(error){dividendDiscoveryCache[market]={...(dividendDiscoveryCache[market]||{}),error:error.message};toast(error.message);}
 finally{dividendDiscoveryPending.delete(market);renderDividendDiscovery();}
}
function openDividendDiscovery(){productDiscoveryKind='dividend';if(currentPage!=='products')changePage('products');setProductsSection('discovery');if(!$('#dividend-discovery-panel'))productsPage();}
function decorateDividendDiscoveryEntrypoints(){const host=$('#dividend-target-form')?.closest('.panel')||$('#page-allocation');if(host&&!$('[data-dividend-discover]',host))host.insertAdjacentHTML('beforeend','<p class="dd-strategy-link"><button class="text-button" data-dividend-discover>查看红利股票粗筛榜 →</button></p>');}
document.addEventListener('click',async event=>{
 const button=event.target.closest('button');if(!button)return;
 if(button.hasAttribute('data-dividend-discover'))return openDividendDiscovery();
 if(button.closest('.dd-summary'))event.preventDefault();
 if(button.dataset.ddCommunity){const row=button.closest('.dd-row');if(row){row.open=true;row.querySelector('.dd-community')?.scrollIntoView({block:'nearest'});}return;}
 if(button.dataset.ddCommunityDraft){const f=dividendDiscoveryItems().find(row=>row.key===button.dataset.ddCommunityDraft),proposal=f&&ddCommunityProposals(f).find(p=>String(p.id||'')===button.dataset.ddProposal);if(f&&proposal)ddOpenCommunityDraft(f,proposal);return;}
 if(button.dataset.ddMarket){dividendDiscoveryMarketChosen=true;dividendDiscoveryMarket=button.dataset.ddMarket;renderDividendDiscovery();loadDividendDiscovery();return;}
 if(button.hasAttribute('data-dd-prefer'))return withBusyButton(button,async()=>{const preference={CNY:'CN_A',HKD:'HK',USD:'US'}[dividendDiscoveryMarket];try{await api('/api/settings',{dividend_market_preference:preference});state.settings.dividend_market_preference=preference;renderDividendDiscovery();toast('已保存主要市场');}catch(error){toast(error.message,'error');}});
 if(button.dataset.ddFetch){const f=dividendDiscoveryItems().find(row=>row.key===button.dataset.ddFetch);if(f)return withBusyButton(button,()=>refreshDividendDiscovery({symbol:f.symbol,currency:f.currency}));return;}
 if(button.dataset.ddFollow){const f=dividendDiscoveryItems().find(row=>row.key===button.dataset.ddFollow);if(f)openWatch({name:f.name,symbol:f.symbol,currency:f.currency,provider:'yahoo',asset_class:'equity',strategy:'index',investment_style:'dividend'});return;}
 if(button.hasAttribute('data-dd-refresh'))return withBusyButton(button,()=>refreshDividendDiscovery({market:dividendDiscoveryMarket}));
 if(button.dataset.ddWatch){const f=dividendDiscoveryItems().find(item=>(item.key||item.symbol+'|'+item.currency)===button.dataset.ddWatch);if(!f)return;
  return withBusyButton(button,async()=>{const result=await api('/api/dividend-discovery/watch',{symbol:f.symbol,currency:f.currency});toast(result.archived?'该股票已归档':result.already_exists?'已收藏这只股票':'已收藏，评分与名次不因收藏改变');await productsPage();await loadDividendDiscovery(true);});}
});
document.addEventListener('input',event=>{if(event.target.id==='dd-search'){dividendDiscoverySearch=event.target.value;updateViewHTML('#dd-results',dividendDiscoveryResultsMarkup());}});
document.addEventListener('change',event=>{if(event.target.id==='dd-scope'){dividendDiscoveryScope=event.target.value;updateViewHTML('#dd-results',dividendDiscoveryResultsMarkup());}if(event.target.id==='dd-sort'){dividendDiscoverySort=event.target.value;updateViewHTML('#dd-results',dividendDiscoveryResultsMarkup());}});
document.addEventListener('submit',event=>{if(event.target.id!=='dd-add-form')return;event.preventDefault();const symbol=String(field(event.target,'symbol').value).trim();if(symbol)withBusyButton(event.submitter||$('button',event.target),()=>refreshDividendDiscovery({symbol,currency:dividendDiscoveryMarket}));});
