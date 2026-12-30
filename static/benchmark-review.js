'use strict';
let benchmarkReadTimer=null,benchmarkUpdateToken=0,benchmarkUpdatePending=false;
const benchmarkAmount=v=>typeof v==='number'&&Number.isFinite(v)?money(v):'—';
function benchmarkChart(items){
 const rows=(Array.isArray(items)?items:[]).filter(x=>/^\d{4}-\d{2}-\d{2}$/.test(x.date||''));
 const valid=v=>typeof v==='number'&&Number.isFinite(v),values=rows.flatMap(x=>[x.actual,x.benchmark]).filter(valid);if(!values.length)return '';
 const width=innerWidth<600?360:900,plotWidth=width-50;
 const lo=Math.min(...values),hi=Math.max(...values),range=Math.max(hi-lo,Math.abs(hi)*.02,1),times=rows.map(x=>Date.parse(x.date+'T00:00:00Z')),begin=Math.min(...times),span=Math.max(Math.max(...times)-begin,86400000);
 const coords=key=>rows.filter(x=>valid(x[key])).map(x=>`${25+(Date.parse(x.date+'T00:00:00Z')-begin)/span*plotWidth},${160-(x[key]-lo)/range*125}`).join(' ');
 return `<div class="benchmark-chart" role="img" aria-label="实际净资产与相同现金流基准情景金额轨迹"><svg viewBox="0 0 ${width} 190" aria-hidden="true"><path d="M25 160H${width-25}" stroke="#dce5f0"/><polyline points="${coords('benchmark')}" fill="none" stroke="#ba8b3d" stroke-width="2.5"/><polyline points="${coords('actual')}" fill="none" stroke="#315fc6" stroke-width="2.5"/><text x="25" y="185">${esc(rows[0].date)}</text><text x="${width-25}" y="185" text-anchor="end">${esc(rows.at(-1).date)}</text></svg><div><span class="benchmark-legend actual">实际净资产</span><span class="benchmark-legend proxy">基准情景</span></div></div>`;
}
function benchmarkPanelMarkup(data,params){
 const b=data.benchmark||{},frozen=!!reviewArchive,selected=frozen?(data.benchmark_id||b.benchmark_id||'none'):(params.benchmark||'none');
 const options=Array.isArray(data.benchmark_options)?data.benchmark_options:[],chosen=options.find(x=>x.id===selected),source=b.source||{},flows=b.flow_summary||{};
 const valid=v=>typeof v==='number'&&Number.isFinite(v),safeLink=url=>{try{const u=new URL(url);return u.protocol==='https:'&&!u.username&&!u.password?u.href:'#';}catch{return '#';}};
 const links=[['基准历史来源',source.source_url],['汇率来源',source.fx_source_url]].filter(([,url])=>safeLink(url)!=='#').map(([label,url])=>`<a href="${esc(safeLink(url))}" target="_blank" rel="noopener noreferrer">${label} ↗</a>`).join(' · ');
 const controls=`<div class="benchmark-controls"><label>对照基准<select id="review-benchmark" aria-label="对照基准" ${frozen?'disabled':''}><option value="none" ${selected==='none'?'selected':''}>选择匹配的代理基准</option>${options.map(x=>`<option value="${esc(x.id)}" ${x.id===selected?'selected':''}>${esc(x.name)}</option>`).join('')}</select></label><div><button type="button" class="button" data-benchmark-read>重新读取</button><button type="button" class="button" data-benchmark-refresh ${benchmarkUpdatePending?'aria-busy="true"':''} ${frozen||selected==='none'||benchmarkUpdatePending?'disabled':''}>${benchmarkUpdatePending?'资料更新中…':'更新基准资料'}</button></div></div>`;
 const header=`<div class="panel-head"><div><h2>同现金流基准对照</h2><p>同一期初本金、同一笔投入和取出，比较人民币期末金额。</p></div><span class="pill">${frozen?'冻结时的情景':'历史情景'}</span></div>${controls}`;
 if(selected==='none')return `<article class="panel section-space benchmark-panel">${header}<p class="help">${frozen?'此冻结版本未保存基准对照，保留原版本内容。':'选择与资产类型匹配的基准：股票和债券分别看；混合组合与单一指数的差异包含资产配置影响，不直接视作选股能力。'} 期初及期末剔除已标记的公积金等受限资产，资金流未核对时先显示缺口。</p></article>`;
 const provenance=`<div class="benchmark-provenance"><strong>${esc(source.name||chosen?.name||'代理基准')}</strong><span>原币 ${esc(source.native_currency||chosen?.currency||'待核')} → 比较币种 CNY</span><span>历史截至 ${esc(source.as_of||'待取得')} · 读取 ${esc(source.fetched_at?.replace('T',' ').slice(0,19)||'待取得')}</span>${source.start_close_date?`<span>真实基准收盘 ${esc(source.start_close_date)} → ${esc(source.end_close_date)}</span>`:''}<p>${esc(source.basis||'尚未取得含息历史及对应币种依据')}${links?' · '+links:''}</p></div>`;
 const errors=[...(Array.isArray(b.issues)?b.issues:[]),...(b.data_error?[`基准更新提示：${b.data_error}；已取得的旧资料保留实际日期。`]:[])];
 if(b.status!=='available')return `<article class="panel section-space benchmark-panel">${header}<div class="notice amber" data-benchmark-gap><strong>暂未形成可比结果</strong><p>${esc(b.reason||'当前复盘或基准资料尚不完整')}。未知结果保留为空，不显示为0或判定跑赢／跑输。</p></div>${provenance}${errors.length?`<ul class="benchmark-notes">${[...new Set(errors)].map(t=>`<li>${esc(t)}</li>`).join('')}</ul>`:''}</article>`;
 const rate=v=>valid(v)?pct(v):'—';
 return `<article class="panel section-space benchmark-panel" data-benchmark-ready>${header}<p class="help">实际范围：${esc(b.scope?.label||'剔除受限资产后的净资产')} · ${esc(b.start_date)} → ${esc(b.end_date)}。期初本金 ${benchmarkAmount(b.actual_start)}；剔除受限余额 ${benchmarkAmount(b.scope?.start_restricted)} → ${benchmarkAmount(b.scope?.end_restricted)}。</p><div class="benchmark-cards"><div><span>实际期末净资产</span><strong>${benchmarkAmount(b.actual_end)}</strong><small>同范围实际账本估值</small></div><div><span>基准情景期末</span><strong>${benchmarkAmount(b.benchmark_end)}</strong><small>同本金与资金流 · 人民币</small></div><div class="benchmark-difference"><span>实际 − 基准</span><strong class="${profitClass(b.difference)}">${valid(b.difference)?signMoney(b.difference):'—'}</strong><small>金额差包含配置、费用及估值时点影响</small></div></div>${benchmarkChart(b.series)}<p class="help">金额轨迹包含相同资金流；实账估值日之间连线辅助阅读，未补造每日资产值。</p><div class="table-wrap"><table><thead><tr><th>同口径指标</th><th class="numeric">实际</th><th class="numeric">基准情景</th></tr></thead><tbody><tr><td>区间回报 · Modified Dietz</td><td class="numeric">${rate(b.actual_return)}</td><td class="numeric">${rate(b.benchmark_return)}</td></tr><tr><td>资金加权年化 · XIRR</td><td class="numeric">${rate(b.actual_xirr)}</td><td class="numeric">${rate(b.benchmark_xirr)}</td></tr><tr><td>剔除资金流后的金额变化</td><td class="numeric">${benchmarkAmount(b.actual_gain)}</td><td class="numeric">${benchmarkAmount(b.benchmark_gain)}</td></tr></tbody></table></div><p class="help">外部投入 ${benchmarkAmount(flows.inflows)}，取出 ${benchmarkAmount(flows.outflows)}；${esc(flows.delayed_count??0)}笔顺延到真实交易日，${esc(flows.pending_count??0)}笔期末尚未执行。年化至少365天且现金流能确定唯一解才显示。</p>${provenance}<details class="benchmark-details"><summary>资金执行、范围与假设</summary><p>基准仅是假设替代持有，混合组合对单一指数的差异不能直接归因于投资能力。</p>${b.flows?.length?`<div class="table-wrap"><table><thead><tr><th>实际流水日</th><th class="numeric">人民币净流量</th><th>假设执行日</th></tr></thead><tbody>${b.flows.map(x=>`<tr><td>${esc(x.date)}</td><td class="numeric">${benchmarkAmount(x.amount_cny)}</td><td>${esc(x.execution_date||'期末待执行')}</td></tr>`).join('')}</tbody></table></div>`:'<p>期间没有需执行的外部资金流。</p>'}<ul class="benchmark-notes">${[...(b.assumptions||[]),...(b.xirr_reasons||[]).map(x=>x.reason),...errors].map(t=>`<li>${esc(t)}</li>`).join('')}</ul></details></article>`;
}
window.addEventListener('workspace:clear-private',()=>{benchmarkUpdateToken++;clearTimeout(benchmarkReadTimer);benchmarkUpdatePending=false;});
document.addEventListener('click',async e=>{
 const read=e.target.closest('[data-benchmark-read]');
 if(read)return withBusyButton(read,()=>reviewsPage(true));
 const button=e.target.closest('[data-benchmark-refresh]');if(!button||button.disabled)return;
 const key=reviewBenchmark,identity=workspaceIdentityEpoch,token=++benchmarkUpdateToken,previous=reviewData?.benchmark?.last_attempt_at;
 clearTimeout(benchmarkReadTimer);benchmarkUpdatePending=true;button.disabled=true;button.setAttribute('aria-busy','true');
 const current=()=>token===benchmarkUpdateToken&&identity===workspaceIdentityEpoch&&currentPage==='reviews'&&reviewBenchmark===key&&!reviewArchive;
 try{
  await api('/api/benchmarks/refresh',{benchmark:key});if(!current()){benchmarkUpdatePending=false;return;}
  toast('基准公开资料正在后台准备，当前结果和日期保留');
  const poll=async count=>{if(!current()){benchmarkUpdatePending=false;return;}try{await reviewsPage(true);}catch{}
   const b=reviewData?.benchmark,settled=b?.last_attempt_at&&b.last_attempt_at!==previous&&['ready','stale','unavailable'].includes(b.data_status)&&b.data_error!=='公开历史更新尚未完成';
   if(count>=8||settled){benchmarkUpdatePending=false;if(current()){toast(settled?'基准检查已结束，请核对资料日期':'资料仍在更新，稍后可重新读取');reviewsPage(true);}return;}
   benchmarkReadTimer=setTimeout(()=>poll(count+1),2500);
  };benchmarkReadTimer=setTimeout(()=>poll(1),1000);
 }catch(error){benchmarkUpdatePending=false;toast(error.message,'error');if(current())reviewsPage(true);}
});
