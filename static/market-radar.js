'use strict';
let marketRadarData=null,marketRadarFetching=false,marketRadarFetched=0,marketRadarMore=false;
function radarRow(x){
 const signed=n=>(n>0?'+':'')+fmt(n,2),position=n=>Math.max(0,Math.min(100,(n+40)/80*100));
 if(!x.available)return `<div class="radar-row"><div><strong>${esc(x.name)}</strong><small>${esc(x.symbol)} · ETF代理</small></div><div class="radar-unavailable">${x.error?'数据暂不可用，保留缺口':'正在准备历史数据…'}</div><span class="pill amber">暂无足够数据</span></div>`;
 const reference=x.next_reference!=null?`距 ${signed(x.next_reference)} 观察线 ${fmt(x.distance_pp,2)} 个百分点`:(x.lower.length||x.upper.length?'已越过相应观察线':'未设置观察线');
 const tip=`${x.name}（${x.symbol} ETF代理）\n已收盘日 ${x.quote_date}\n同口径收盘价 ${fmt(x.price,4)} ${x.currency}\nMA${x.window} ${fmt(x.ma,4)} ${x.currency}\n对数偏离 ${signed(x.deviation)}%\n普通价格偏离 ${signed(x.linear_deviation)}%\n样本：${x.sample_start} 至 ${x.quote_date}，${x.sample_count}个交易日\n${reference}\n${x.adjustment}；${x.source}`;
 return `<div class="radar-row"><div class="radar-name"><strong>${esc(x.name)}</strong><small>${esc(x.symbol)} · ETF代理${x.related_value?`<br>相关仓位 ${pct(x.related_weight)}（未穿透）`:''}</small></div><div class="radar-value"><strong>${signed(x.deviation)}%</strong><small>MA${x.window} · ${esc(x.quote_date)}</small></div><div class="radar-gauge" tabindex="0" role="img" aria-label="${esc(tip)}"><div class="radar-zero"></div>${[...x.lower,...x.upper].map(t=>`<i class="radar-reference ${t<0?'lower':'upper'}" style="left:${position(t)}%"></i>`).join('')}<i class="radar-point" style="left:${position(x.deviation)}%"></i><div class="radar-pop" role="tooltip"><strong>${esc(x.name)} · ${esc(x.quote_date)}</strong><span>代理收盘 ${fmt(x.price,4)} ${esc(x.currency)}</span><span>MA${x.window} ${fmt(x.ma,4)} ${esc(x.currency)}</span><span>对数偏离 ${signed(x.deviation)}% · 普通偏离 ${signed(x.linear_deviation)}%</span><span>${esc(reference)}</span><small>${x.sample_count}个交易日 · ${esc(x.adjustment)}<br>${esc(x.source)}</small></div></div><div class="radar-context"><span class="pill ${x.stale||x.error?'amber':''}">${esc(x.zone)}</span><small>${x.stale?'历史日期偏旧 · ':''}${x.error?'本次更新失败 · ':''}${esc(reference)}</small></div></div>`;
}
function marketRadarDetailMarkup(){
 const d=marketRadarData;
 return `<article class="panel market-radar" id="market-radar-detail"><div class="panel-head"><div><h2>市场温度 · 长期均线位置</h2><p>最近已收盘日线 · 结合自己的目标仓位 · ${d?d.items.filter(i=>i.available).length+'/10个宽基代理':'准备10个宽基代理'}</p></div><button class="button small" data-radar-refresh ${d?.running?'disabled':''}>${d?.running?'正在更新…':'↻ 更新市场'}</button></div><div class="radar-axis"><span>对数偏离（%）</span><div class="radar-scale"><span>−40</span><span>−20</span><span>0</span><span>+20</span><span>+40</span></div></div>${d?d.items.filter(i=>i.core).map(radarRow).join(''):'<p class="help">正在读取已收盘行情与200/250日均线…</p>'}${d?`<details id="radar-more" ${marketRadarMore?'open':''}><summary>展开中证500／1000／2000／创业板</summary>${d.items.filter(i=>!i.core).map(radarRow).join('')}</details>`:''}<details class="radar-method"><summary>计算口径与观察线</summary><p class="help">偏离度 = 100 × ln（同源复权日收盘价 ÷ 最近N个已收盘交易日的简单均线）。美股N=200，A股及港股代理N=250；按各市场收盘日显示，不混用盘中价格。使用ETF代理而非指数点位；ETF费率、分红、跟踪差异可能让结果与原图不同。</p><p class="help">细线是你提供截图里的观察档位，尚未作为自动买卖或邮件条件。港股没有截图档位，暂不补设。均线低位不等于估值便宜，高位也不直接等于应卖出；这里帮助观察位置，资金分配仍参考已确认的目标仓位。</p></details><div class="radar-footer"><span>蓝色：低于均线　灰色：接近均线　橙红色：高于均线</span><button class="text-button" data-go="allocation">结合仓位看配置 →</button></div></article>`;
}
function marketRadarMarkup(){
 const d=marketRadarData,items=d?.items.filter(x=>x.core)||[];
 const row=x=>{
  const label=x.name.replace('指数',''),signed=x.available?(x.deviation>0?'+':'')+fmt(x.deviation,1)+'%':'—';
  const tip=x.available?`${x.name} · ${x.quote_date}\n收盘 ${fmt(x.price,4)} ${x.currency} · MA${x.window} ${fmt(x.ma,4)}\n对数偏离 ${fmt(x.deviation,2)}%\n${x.source}`:`${x.name}：暂无足够数据`;
  return `<div class="radar-mini-row"><span>${esc(label)}</span><div class="radar-gauge ${x.available?'':'radar-mini-empty'}" tabindex="0" role="img" aria-label="${esc(tip)}">${x.available?`<i class="radar-zero"></i><i class="radar-point" style="left:${Math.max(0,Math.min(100,(x.deviation+40)/80*100))}%"></i><div class="radar-pop" role="tooltip"><strong>${esc(x.name)} · ${esc(x.quote_date)}</strong><span>收盘 ${fmt(x.price,4)} ${esc(x.currency)}</span><span>MA${x.window} ${fmt(x.ma,4)} ${esc(x.currency)}</span><span>对数偏离 ${fmt(x.deviation,2)}%</span><small>${esc(x.source)}</small></div>`:''}</div><strong class="${x.available?(x.deviation<0?'below-ma':'above-ma'):''}">${signed}${x.stale||x.error?'<small title="日期偏旧或更新失败"> *</small>':''}</strong></div>`;
 };
 return `<article class="panel market-radar market-radar-compact" id="market-radar"><div class="panel-head"><div><h2>市场温度</h2><p>长期均线偏离 · 已收盘</p></div><button class="button small" data-radar-refresh aria-label="更新市场温度" ${d?.running?'disabled':''}>↻</button></div><div class="radar-mini-list">${items.length?items.map(row).join(''):d?'<p class="help">暂无可用行情，可点击更新市场。</p>':'<p class="help">正在读取市场数据…</p>'}</div><div class="radar-mini-footer"><span>蓝低于均线 · 橙高于均线</span><button class="text-button" data-radar-open>查看全部 →</button></div></article>`;
}
function updateRadarDialog(){const dialog=$('#market-radar-dialog');if(dialog?.open)updateViewHTML('#radar-detail-content',marketRadarDetailMarkup());}
let radarTimer,radarPolls=0,radarEpoch=0;
function renderRadar(){
 if(currentPage==='products'&&$('#market-radar'))updateViewHTML($('#market-radar').parentElement,marketRadarMarkup());
 updateRadarDialog();
}
function scheduleRadar(){
 clearTimeout(radarTimer);
 if(!marketRadarData?.running){radarPolls=0;return;}
 if(currentPage!=='products'&&!$('#market-radar-dialog')?.open)return;
 if(radarPolls>=30){
  marketRadarData={...marketRadarData,running:false};radarPolls=0;marketRadarFetched=0;
  renderRadar();toast('市场更新用时较长，可稍后重试');return;
 }
 radarTimer=setTimeout(()=>loadMarketRadar(true),Math.min(5000,800*1.4**radarPolls++));
}
async function loadMarketRadar(force=false){
 if(marketRadarFetching)return marketRadarFetching;
 if(!force&&Date.now()-marketRadarFetched<15000){scheduleRadar();return;}
 const epoch=radarEpoch;
 marketRadarFetching=(async()=>{
  try{
   const data=await api('/api/market-radar');
   if(epoch!==radarEpoch)return;
   if(!Array.isArray(data?.items))throw Error('暂未取得市场数据，请稍后重试');
   marketRadarData=data;marketRadarFetched=Date.now();renderRadar();
  }catch(error){
   if(epoch===radarEpoch&&$('#market-radar'))$('#market-radar').insertAdjacentHTML('beforeend',`<p class="help">${esc(error.message)}。不会用图片数值补齐当前市场数据。</p>`);
  }finally{
   if(epoch===radarEpoch){marketRadarFetching=false;scheduleRadar();}
  }
 })();
 return marketRadarFetching;
}
window.addEventListener('workspace:clear-private',()=>{
 clearTimeout(radarTimer);radarEpoch++;radarPolls=marketRadarFetched=0;marketRadarData=null;marketRadarFetching=false;
});
document.addEventListener('toggle',e=>{if(e.target.id==='radar-more')marketRadarMore=e.target.open;},true);
document.addEventListener('click',e=>{
 const b=e.target.closest('[data-radar-refresh]');if(!b)return;
 return withBusyButton(b,async()=>{
 const epoch=radarEpoch;await api('/api/market-radar/refresh',{});
 if(marketRadarFetching)await marketRadarFetching;
 if(epoch!==radarEpoch)return;
 radarPolls=0;clearTimeout(radarTimer);
 marketRadarData={...marketRadarData,items:marketRadarData?.items||[],running:true};renderRadar();
 await loadMarketRadar(true);
 if(epoch===radarEpoch)toast(marketRadarData?.running?'市场日线正在后台更新，保留上次有效结果':'已提交市场更新，请核对行情日期');
 });
});

document.addEventListener('click',e=>{if(!e.target.closest('[data-radar-open]'))return;marketRadarMore=true;$('#radar-detail-content').innerHTML=marketRadarDetailMarkup();$('#market-radar-dialog').showModal();scheduleRadar();});
