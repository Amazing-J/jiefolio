'use strict';
const researchFinite=value=>typeof value==='number'&&Number.isFinite(value);
const researchPct=value=>researchFinite(value)?fmt(value*100,1)+'%':'待核验';
const researchURL=value=>{try{const u=new URL(value);return u.protocol==='https:'&&!u.username&&!u.password?u.href:'';}catch{return '';}};
const researchLink=(url,label)=>{const safe=researchURL(url);return safe?`<a href="${esc(safe)}" target="_blank" rel="noopener noreferrer">${esc(label)} ↗</a>`:esc(label);};
let portfolioRiskPolling=null;

function overlapSummary(pairs,page=0){
 // A missing disclosure is never evidence of zero overlap.
 const available=[];
 for(const pair of pairs){
  const dates=Array.isArray(pair.dates)?pair.dates.filter(Boolean):[];
  const sameDay=dates.length===2?dates[0]===dates[1]:Boolean(pair.as_of);
  let label;
  if(pair.status==='different_dates'&&dates.length===2&&!sameDay){
   label=pair.shared_count>0?`${pair.shared_count} 个共同发行人 · 异日线索`:'异日快照，仅供核对';
  }else if(sameDay&&pair.status==='exact'&&researchFinite(pair.overlap))label=researchPct(pair.overlap);
  else if(sameDay&&pair.status==='lower_bound'&&researchFinite(pair.lower_bound))label=`≥ ${researchPct(pair.lower_bound)} · 披露下界`;
  if(label)available.push({pair,label,date:dates.join(' / ')||pair.as_of});
 }
 const gap=pairs.length-available.length;
 const size=10,start=page*size;
 const rows=available.slice(start,start+size).map(({pair,label,date})=>`<div class="risk-overlap-row"><div>
  <strong>${esc((pair.symbols||[]).join(' × '))}</strong><span>${esc(date)}</span></div>
  <strong>${esc(label)}</strong><p>${esc(pair.reason||'')}</p>
  ${pair.common_issuers?.length?`<small>共同持仓线索：${esc(pair.common_issuers.slice(0,8).map(x=>x.name||x.id).join('、'))}${pair.common_issuers.length>8?'等':''}</small>`:''}</div>`).join('');
 const controls=available.length>size?`<div class="segmented">
  <button type="button" class="button" data-overlap-page="${page-1}" ${page?'':'disabled'}>上一页</button>
  <span>${page+1} / ${Math.ceil(available.length/size)}</span>
  <button type="button" class="button" data-overlap-page="${page+1}" ${start+size<available.length?'':'disabled'}>下一页</button></div>`:'';
 return `${gap?`<p class="status-warning">${gap} 组缺少可比持仓，无法判定重叠。请查看来源日期与未覆盖范围。</p>`:''}${rows}${controls}`;
}
document.addEventListener('click',event=>{
 const button=event.target.closest('[data-overlap-page]');
 if(!button||button.disabled)return;
 const root=button.closest('[data-overlap-list]');
 root.innerHTML=overlapSummary(state.portfolio_risk.fund_overlap.pairs,Number(button.dataset.overlapPage));
 root.focus();
});
function portfolioRiskMarkup(){
 const risk=state.portfolio_risk;if(!risk)return '';
 const c=risk.concentration||{},sectors=risk.sectors||{},funds=risk.funds||[],pairs=risk.fund_overlap?.pairs||[],correlations=risk.correlations||{},status=state.fund_holdings_status||{};
 const count=researchFinite(c.effective_n)?fmt(c.effective_n,1):'待完整穿透';
 const known=researchFinite(c.covered_amount)?money(c.covered_amount):'待核验';
 const base=state.exposure_allocation?.total;
 const issuerRows=(c.issuers||[]).slice(0,15).map(row=>({...row,weight:base>0&&researchFinite(row.value)?row.value/base:null}));
 const industryRows=(sectors.items||[]).slice(0,12);
 const overlaps=overlapSummary(pairs);
 return `<article class="panel section-space portfolio-risk" id="portfolio-risk-panel" data-live-key="portfolio-risk"><div class="panel-head"><div><h2>组合风险穿透</h2><p>跨账户看实际发行人；基金按官方披露日期展开</p></div><button type="button" class="button" data-refresh-portfolio-risk ${status.running?'disabled':''}>${status.running?'正在更新成分…':'更新官方成分'}</button></div><div class="research-metrics"><div><span>本次权益分析范围</span><strong>${money(risk.equity_total||0)}</strong><small>${esc(c.denominator_label||'配置内正值权益资产')}</small></div><div><span>已识别正股票比例</span><strong>${researchPct(c.coverage)}</strong><small>${known} · 有舍入时为下界</small></div><div><span>有效发行人数</span><strong>${count}</strong><small>${researchFinite(c.hhi)?'1 ÷ HHI，按发行人合并':'资料不全或有衍生头寸时不强算'}</small></div></div><p class="help">${esc(c.net_exposure_supported===false?'以下保留已披露正股票贡献；现金、抵销及衍生头寸未完整解析，不将这些数值当作组合净敞口。':'基金未知部分保留在整体权益分母中，不用已知部分重算满额。')}</p><div class="research-two-columns"><section><h3>主要发行人</h3>${issuerRows.length?`<div class="risk-issuer-list">${issuerRows.map(row=>`<div><span>${esc(row.name||row.id)}<small>${esc((row.symbols||[]).join(' · '))}</small></span><div class="risk-bar" aria-hidden="true"><i style="width:${Math.min(100,Math.max(0,(row.weight||0)*100))}%"></i></div><strong>${researchFinite(c.hhi)?'':'≥ '}${researchPct(row.weight)}</strong></div>`).join('')}</div><p class="help">显示主要15个发行人；含基金已披露成分，占可配置资产比例。发行人关系未确认时不会仅凭名称合并。</p>`:'<p class="help">尚无可追溯到发行人的股票金额。账户数量和基金数量不能代替分散度。</p>'}</section><section><h3>行业覆盖</h3><p class="risk-sector-coverage">已取得带日期行业分类 ${researchPct(sectors.coverage)}</p>${industryRows.map(row=>`<div class="risk-sector-row"><span>${esc(row.label)}<small>${esc(row.scheme||'来源分类体系')}${row.sources?.length?' · '+row.sources.map(s=>esc(s.as_of||'日期待核验')).join('、'):''}</small></span><strong>${researchPct(row.weight)}</strong></div>`).join('')||'<p class="help">当前行业资料覆盖不足，未将未知行业视作零风险，也未按基金名称推断行业。</p>'}<p class="help">行业标签按各自来源与日期列示，不把不同分类体系混成同一口径。计价币种也不等于公司的经营币种。</p></section></div><details class="research-details" open><summary>基金重叠与同基准线索</summary><div data-overlap-list tabindex="-1">${overlaps||'<p class="help">需要至少两只基金的实际持仓才能核验重叠。</p>'}</div>${(risk.benchmark_groups||[]).map(row=>`<p class="help"><strong>${esc(row.label)}</strong>：${esc((row.symbols||[]).join('、'))}。${esc(row.reason)}</p>`).join('')}</details><details class="research-details"><summary>历史相关性 ${correlations.coverage?.calculated_pairs?'· '+correlations.coverage.calculated_pairs+' 组可比样本':''}</summary>${(correlations.pairs||[]).map(pair=>`<div class="risk-correlation"><strong>${esc((pair.symbols||[]).join(' × '))}</strong><span>${researchFinite(pair.value)?fmt(pair.value,3):'待核验'} · ${esc(pair.currency||'')} · ${pair.observations||0}个区间</span><small>${esc(pair.start||'')} — ${esc(pair.end||'')} · ${esc(pair.reason||'')}</small></div>`).join('')||'<p class="help">尚无满足同币种、同源现金与拆股调整及200个共同回报区间的样本。未使用未复权行情或假设相关系数。</p>'}${(correlations.excluded||[]).slice(0,10).map(x=>`<p class="help">${esc(x.symbol||'证券')}：${esc(x.reason||'资料待取得')}</p>`).join('')}<p class="help">这里只观察可比样本的历史关系，不据此生成最优配比或预测未来相关性。</p></details><details class="research-details"><summary>来源日期与未覆盖范围</summary>${funds.map(f=>`<div class="risk-source-row"><strong>${esc(f.symbol)}</strong><span>${esc(f.as_of||'持仓日待取得')} · 股票识别下界 ${researchPct(f.known_weight)}</span><small>${researchLink(f.source_url,f.source||'官方持仓待取得')} · ${esc(f.reason||'按实际来源校验')}</small></div>`).join('')}${(risk.gaps||[]).map(g=>`<p class="help">${esc(g)}</p>`).join('')}<p class="help">${esc(status.schedule||'每日后台检查，页面读取不额外取数。')}</p>${status.last_attempt_at?`<p class="help">最近尝试 ${esc(status.last_attempt_at.replace('T',' ').slice(0,19))} · ${esc(({success:'已取得',partial:'部分来源未取得',running:'处理中',failed:'失败'})[status.last_attempt_status]||'待核验')}</p>`:''}</details></article>`;
}

function earningsPeriodLabel(period){
 if(!period)return '期间待核验';
 const label=({annual:'年度',quarter:'季度',quarterly:'季度',half_year:'半年度',year_to_date:'年初至今累计'})[period.period_type]||'原报告期';
 return `${period.period_start||'起点待核验'} — ${period.period_end||'期末待核验'} · ${label}`;
}
function earningsComparisonTable(rows){
 if(!rows.length)return '<p class="help">尚无同期间、同来源及同币种的完整输入，未用相邻季或全年金额替代。</p>';
 const amount=(value,percent)=>researchFinite(value)?fmt(percent?value:value/1e8,2)+(percent?'%':' 亿'):'—';
 return `<div class="table-wrap"><table class="earnings-comparison-table"><thead><tr><th>指标／期间</th><th class="numeric">本期</th><th class="numeric">上年同期</th><th class="numeric">变化</th></tr></thead><tbody>${rows.map(row=>{const percent=row.metric==='net_margin',change=researchFinite(row.change_pp)?(row.change_pp>0?'+':'')+fmt(row.change_pp,2)+' 个百分点':researchFinite(row.growth_pct)?(row.growth_pct>0?'+':'')+fmt(row.growth_pct,1)+'%':researchFinite(row.difference)?(row.difference>0?'+':'')+fmt(row.difference/1e8,2)+' 亿':'待核验';return `<tr><td><strong>${esc(row.label)}</strong><small>${esc(earningsPeriodLabel(row.current))}</small></td><td class="numeric">${amount(row.current?.value,percent)}<small>${esc(percent?'':row.currency||'')}</small></td><td class="numeric">${amount(row.prior?.value,percent)}<small>${esc(row.prior?.period_end||'')}</small></td><td class="numeric">${change}<small>${esc(row.note||'')}</small></td></tr>`;}).join('')}</tbody></table></div>`;
}
function earningsChangesMarkup(item){
 const review=item.earnings_review;if(!review)return '';
 const latest=review.current_period,rows=review.comparisons||[],main=rows.filter(r=>r.current?.period_end===latest?.period_end),other=rows.filter(r=>r.current?.period_end!==latest?.period_end),thesis=review.thesis_review||{};
 const statuses={supported:'原理由仍有证据支持',needs_review:'需要重新复核',insufficient:'证据不足'};
 const options=item.review_evidence||[],manual=item.manual_reviews||[];
 return `<article class="stock-research-card earnings-changes"><div class="stock-card-head"><h3>财报变化与判断复盘</h3><span>${esc(latest?.published_at?'披露日 '+latest.published_at:'披露日期待核验')}</span></div><p class="help">${esc(earningsPeriodLabel(latest))}。金额按原财报币种比较；累计金额未拆成单季度。</p>${earningsComparisonTable(main)}${other.length?`<details class="research-details"><summary>其他可比报告期</summary>${earningsComparisonTable(other)}</details>`:''}${(review.snapshot_changes||[]).length?`<div class="earnings-snapshot-changes">${review.snapshot_changes.map(x=>`<p><strong>${esc(x.label)}</strong> ${esc(x.note||'请核对原报告与上次研究记录。')}</p>`).join('')}</div>`:''}<div class="earnings-drivers">${(review.drivers||[]).map(d=>`<div><strong>${esc(d.label||d.key)}</strong><span>${d.records?.length?'已取得 '+d.records.length+' 条带日期资料':'待补证据'}</span></div>`).join('')}</div><p class="help">缺少分部、管理层指引或公布前预期时，不自动解释增长原因，也不判断超预期。</p><div class="earnings-thesis"><span>我的原关注理由</span><p>${esc(thesis.reason||item.thesis?.text||'尚未填写。先记录为什么关注，再用新证据复核。')}</p>${(thesis.cues||[]).map(cue=>`<p class="help">${esc(cue)}</p>`).join('')}<button type="button" class="text-button" data-stock-tab="thesis">编辑关注理由 →</button></div><details class="research-details"><summary>记录本次复核判断</summary>${item.thesis?.text&&options.length?`<form id="earnings-review-form"><p class="help">结论由你确认；保存当时的理由和所选证据，不自动修改持仓或目标价。</p><label>我的判断<select name="status" required><option value="" disabled selected>请选择本次判断</option><option value="supported">原理由仍有证据支持</option><option value="needs_review">需要重新复核</option><option value="insufficient">证据不足</option></select></label><label>这次依据与变化<textarea name="note" rows="3" maxlength="2000" required placeholder="写下新证据如何影响原来的判断"></textarea></label><fieldset><legend>关联本次已取得的证据（至少1项）</legend>${options.slice(0,12).map(option=>`<label class="review-evidence-option"><input type="checkbox" name="evidence_id" value="${esc(option.id)}"><span>${esc(option.title||option.period_end||option.published_at||'来源资料')}<small>${esc(option.source||'')} · ${esc(option.published_at||'披露日未核验')}${option.original_verified===false?' · 原文内容待核验':''}</small></span></label>`).join('')}</fieldset><div class="form-error" role="alert"></div><button type="submit" class="button primary">保存本次复核</button></form>`:`<p class="help">${!item.thesis?.text?'先填写关注理由，即可关联证据保存复核判断。':'当前没有符合日期与来源要求的证据，待更新资料后记录。'}</p>`}</details>${manual.length?`<details class="research-details"><summary>已保存的人工复核 · ${manual.length} 条</summary>${manual.map(r=>`<div class="earnings-manual-review"><strong>${esc(statuses[r.status]||'已保存复核')}</strong><small>${esc((r.created_at||'').replace('T',' ').slice(0,19))}</small><p>${esc(r.note)}</p><small>当时理由：${esc(r.original_reason||'未填写')} · 关联 ${(r.evidence||[]).length} 项证据</small><details class="research-details"><summary>查看当时关联的证据</summary>${(r.evidence||[]).map(e=>`<p class="help">${researchLink(e.source_url,e.title||e.source||'来源资料')} · 报告期 ${esc(e.period_end||'未标明')} · 披露日 ${esc(e.published_at||'待核验')}${e.original_verified===false?' · 原文内容待核验':''}</p>`).join('')}${r.data_context?.report_dates?.length?`<p class="help">当时已取得报告期：${esc(r.data_context.report_dates.join('、'))}</p>`:''}</details></div>`).join('')}</details>`:''}<details class="research-details"><summary>计算依据与资料缺口</summary>${(review.gaps||[]).map(g=>`<p class="help">${esc(g)}</p>`).join('')}${(review.sources||[]).slice(0,16).map(s=>`<p class="help">${researchLink(s.source_url,s.source||'来源')} · 报告期 ${esc(s.period_end||'待核验')} · 披露日 ${esc(s.published_at||'待核验')}</p>`).join('')}</details></article>`;
}

document.addEventListener('click',async e=>{
 const button=e.target.closest('[data-refresh-portfolio-risk]');if(!button)return;
 button.disabled=true;button.setAttribute('aria-busy','true');
 try{
  const response=await api('/api/portfolio-risk/refresh',{});if(response.error)throw new Error(response.error);
  toast('正在更新官方基金持仓，已有资料仍可查看');
  const viewer=state.viewer_id;clearTimeout(portfolioRiskPolling);
  const poll=async remaining=>{
   if(state?.viewer_id!==viewer)return;
   const ok=await refresh();
   if(state?.viewer_id!==viewer)return;
   const running=state.fund_holdings_status?.running;
   if(running&&remaining>0&&ok!==false){
    portfolioRiskPolling=setTimeout(()=>poll(remaining-1),2000);return;
   }
   if(ok!==false)toast(running?'持仓更新仍在后台进行':'基金持仓检查已结束，请核对资料日期');
   button.removeAttribute('aria-busy');button.disabled=!!running;
  };
  portfolioRiskPolling=setTimeout(()=>poll(20),1000);
 }catch(error){toast(error.message,'error');button.removeAttribute('aria-busy');button.disabled=false;}
});
document.addEventListener('input',e=>{if(e.target.closest('#earnings-review-form')&&typeof stockResearch!=='undefined'&&stockResearch)stockResearchDirty=true;});
document.addEventListener('submit',e=>{
 if(e.target.id!=='earnings-review-form'||!stockResearch)return;e.preventDefault();
 const form=e.target,record=stockResearch;
 submit(form,async()=>{
  const evidence_ids=[...form.querySelectorAll('[name=evidence_id]:checked')].map(input=>input.value);
  const result=await api('/api/stock-analysis/review',{symbol:record.symbol,currency:record.currency,
   status:field(form,'status').value,note:field(form,'note').value,evidence_ids});
  if(stockResearch!==record)return;
  stockResearchDirty=false;if(result.item)stockResearch.item=result.item;
  stockRememberDetail(stockResearch.item);toast('已保存本次人工复核及证据');renderStockResearch();await loadStockAnalysis(true);
 });
});
