'use strict';
let allocationReturnDraft=null,allocationReturnMode='',allocationReturnOpen=false;
const allocationExampleRates={global_index:6,dividend:6,cash:1,bank_wealth:2,short_bond:2.5,long_bond:3,bond:3,sp500:6,nasdaq100:7,other_index:6,stocks:6,active_equity:6,multi_asset:4,gold:0,restricted:null,other:null};
function allocationReferenceExamples(){
 const rate=state?.allocation_views?.provident_interest?.scenario_reference_percent;
 return {...allocationExampleRates,restricted:typeof rate==='number'&&Number.isFinite(rate)?rate:null};
}
function providentHoldingRateMarkup(position){
 const info=state?.allocation_views?.provident_interest;
 if(!info?.positions?.some(item=>item.id===position.id)||typeof info.annual_rate_percent!=='number'||!Number.isFinite(info.annual_rate_percent))return '';
 return `<small class="asset-code provident-holding-rate">公积金参考年利率 ${fmt(info.annual_rate_percent,2)}%</small>`;
}
function providentInterestMarkup(){
 const info=state?.allocation_views?.provident_interest;if(!info?.available)return '';
 const source=info.source||{},hasNumber=value=>typeof value==='number'&&Number.isFinite(value);
 let sourceURL='';try{const candidate=new URL(source.url);if(candidate.protocol==='https:'&&!candidate.username&&!candidate.password)sourceURL=candidate.href;}catch{}
 return `<article class="panel provident-interest" data-live-key="provident-interest"><div class="panel-head"><div><h2>公积金利息</h2><p>账户余额持续计息，按结息明细核对实际收益</p></div><span class="pill">受限资产 · 有利息</span></div><div class="provident-interest-metrics"><div><span>已记录公积金余额</span><strong data-provident-balance>${hasNumber(info.balance_cny)?money(info.balance_cny):'待核对'}</strong><small>人民币 · 余额日期见明细</small></div><div><span>现行参考年利率</span><strong data-provident-rate>${hasNumber(info.annual_rate_percent)?fmt(info.annual_rate_percent,2)+'%':'待核验'}</strong><small>${source.policy_year?esc(source.policy_year)+'年度结息依据':'来源见下方'}</small></div><div><span>名义年化利息参考</span><strong data-provident-estimate>${hasNumber(info.annual_static_interest_cny)?money(info.annual_static_interest_cny):'待核算'}</strong><small>已记录余额 × 参考年利率</small></div><div><span>对配置年化贡献</span><strong data-provident-contribution>${hasNumber(info.contribution_pp)?(info.contribution_pp>=0?'+':'')+fmt(info.contribution_pp,3)+' 个百分点':'待核算'}</strong><small>含公积金的配置资产 · 静态参考</small></div></div><div class="provident-interest-status"><span>实际结息金额 <strong data-provident-actual>${hasNumber(info.actual_interest_cny)?money(info.actual_interest_cny):'待核对'}</strong></span><span>当前结息年度 ${esc(info.cycle_start||'待核对')} — ${esc(info.cycle_end||'待核对')}<small>结息日 ${esc(info.settlement_date||'每年6月30日')}</small></span></div><p class="help provident-interest-note">静态参考不等于已到账结息。实际按每日账户余额积数 × 适用年利率 ÷ 360 计息，缴存和提取会改变实际金额。利息结入公积金账户后继续受提取规则约束；已含在余额中的结息不重复增加。</p>${hasNumber(info.unmatched_restricted_cny)&&info.unmatched_restricted_cny>0?`<p class="help provident-interest-unmatched">另有 ${money(info.unmatched_restricted_cny)} 其他或未核实的受限资产，未套用公积金利率；收益情景中的受限大类留待自行确认。</p>`:''}<details class="provident-interest-details"><summary>余额明细与计息依据</summary>${(info.positions||[]).map(position=>`<div class="mini-row"><span>${esc(position.name)}<small class="asset-code">${esc(position.account)} · 余额日期 ${esc(position.balance_as_of||'待核对')}</small></span><strong>${hasNumber(position.balance_cny)?money(position.balance_cny):'待核对'}</strong></div>`).join('')}<p class="help">${sourceURL?`<a href="${esc(sourceURL)}" target="_blank" rel="noopener noreferrer">${esc(source.title||'官方计息说明')} ↗</a>`:esc(source.title||'官方计息说明待核验')} · 核验于 ${esc(source.reviewed_at||'日期待核对')}。参考利率可能随政策调整，不代表未来始终不变。</p>${info.note?`<p class="help">${esc(info.note)}</p>`:''}</details></article>`;
}
const allocationExpandedDetails=new Set();
const editableBondGroups=new Set(['short_bond','long_bond','bond']);
function allocationOpenAttribute(key){return allocationExpandedDetails.has(key)?'open':'';}
function allocationBroadView(){
 const hierarchy=state?.allocation_views?.hierarchy;
 return hierarchy&&Array.isArray(hierarchy.groups)?hierarchy:null;
}
function allocationAdjustmentMarkup(value,targetAmount){
 if(!Number.isFinite(value)||!Number.isFinite(targetAmount))return '';
 const difference=targetAmount-value;
 const amount=Math.abs(difference);
 if(amount<.005)return '<span class="allocation-adjustment">已达目标</span>';
 const direction=difference>0?'increase':'decrease';
 const label=difference>0?'增配':'减配';
 return `<span class="allocation-adjustment ${direction}"><span>${label}</span><strong>${money(amount)}</strong></span>`;
}
function allocationHierarchyMarkup(){
 const hierarchy=allocationBroadView();if(!hierarchy)return '<section class="panel allocation-hierarchy"><h2>资产大类</h2><p class="help">大类组成资料待取得。</p></section>';
 const number=value=>typeof value==='number'&&Number.isFinite(value)?value:0,share=value=>pct(number(value)),color=value=>/^#[0-9a-f]{6}$/i.test(value||'')?value:'#7b8ca3';
 const hasTotal=Number.isFinite(hierarchy.total)&&hierarchy.total>0;
 function targetInfo(node){
  const percent=node.target_percent;
  if(!hierarchy.targets_confirmed||!Number.isFinite(percent))return {target:'',adjustment:''};
  const amount=hasTotal?hierarchy.total*(percent/100):null;
  const target=`<small class="allocation-hierarchy-target">目标 ${fmt(percent,2)}%${amount===null?'':` · ${money(amount)}`}</small>`;
  return {target,adjustment:allocationAdjustmentMarkup(node.value,amount)};
 }
 const groups=hierarchy.groups.filter(group=>number(group.value)>0||number(group.target_percent)>0);
 const parents=groups.map(group=>{
  const parentKey='parent:'+group.key,children=(group.children||[]).filter(child=>number(child.value)>0||number(child.target_percent)>0),count=children.reduce((sum,child)=>sum+(child.holdings||[]).length,0);
  const groupTarget=targetInfo(group);
  return `<details class="allocation-parent" data-allocation-parent="${esc(group.key)}" data-allocation-hierarchy-key="${esc(parentKey)}" data-live-key="allocation-${esc(parentKey)}" style="--allocation-color:${color(hierarchy.colors?.[group.key])}" ${allocationOpenAttribute(parentKey)}><summary class="allocation-parent-summary ${groupTarget.adjustment?'has-adjustment':''}"><span class="allocation-node-name"><i class="allocation-node-chevron" aria-hidden="true"></i><i class="allocation-node-swatch" aria-hidden="true"></i><strong>${esc(group.label)}</strong><small>${children.length}细类 · ${count}项</small></span><span class="allocation-node-values"><strong>${money(number(group.value))}</strong><span>占配置 <b>${share(group.weight)}</b></span>${groupTarget.target}</span>${groupTarget.adjustment}</summary><div class="allocation-parent-content">${children.map((child,index)=>{
   const childKey=parentKey+'|child:'+child.key;
   const childTarget=targetInfo(child),editableBond=editableBondGroups.has(child.exposure_key);
   return `<details class="allocation-child" data-allocation-child="${esc(child.key)}" data-allocation-hierarchy-key="${esc(childKey)}" data-live-key="allocation-${esc(childKey)}" style="--allocation-child-shade:${.45+(index%4)*.15}" ${allocationOpenAttribute(childKey)}><summary class="allocation-child-summary ${childTarget.adjustment?'has-adjustment':''}"><span class="allocation-node-name"><i class="allocation-node-chevron" aria-hidden="true"></i><i class="allocation-child-dot" aria-hidden="true"></i><strong>${esc(child.label)}</strong><small>${(child.holdings||[]).length}项</small></span><span class="allocation-node-values"><strong>${money(number(child.value))}</strong><span>占配置 ${share(child.weight)} <em>占${esc(group.label)} ${share(child.within_parent_weight)}</em></span>${childTarget.target}</span>${childTarget.adjustment}</summary><div class="allocation-holdings">${(child.holdings||[]).map(holding=>`<article class="allocation-holding" data-allocation-position-id="${esc(holding.id)}" data-live-key="allocation-position-${esc(holding.id)}"><div><button type="button" class="text-button allocation-holding-name" data-edit="${esc(holding.id)}">${esc(holding.name||holding.symbol||'未命名资产')}</button><small>${esc([holding.account,holding.symbol,holding.currency].filter(Boolean).join(' · '))}</small>${holding.detail?`<small>${esc(holding.detail)}${holding.quote_date?' · 估值 '+esc(holding.quote_date):''}</small>`:''}${editableBond&&!holding.detail?.includes('组合穿透')?`<button type="button" class="allocation-bond-classify" data-bond-classification="${esc(holding.id)}">调整分类</button>`:''}</div><div class="allocation-holding-values"><strong>${money(number(holding.value))}</strong><span>占配置 ${share(holding.weight)}</span><small>占细类 ${share(holding.within_parent_weight)}</small></div></article>`).join('')||'<p class="help allocation-hierarchy-empty">尚无持仓；只保留既有目标方向。</p>'}</div></details>`;
  }).join('')}</div></details>`;
 }).join('');
 const adjustmentNote=!hierarchy.targets_confirmed?'保存并确认方向目标后，可查看每类资产的调配金额。'
  :!hasTotal?'有可配置资产后显示调配金额。'
  :'调配金额按当前可配置资产总额测算。目标金额＝可配置资产 × 已确认目标比例。';
 return `<section class="panel allocation-hierarchy" data-live-key="allocation-hierarchy"><div class="panel-head"><div><h2>先看资产大类</h2><p>大类 → 细分类 → 具体持仓</p></div><span class="allocation-hierarchy-total"><small>可配置资产 · 人民币</small><strong>${money(number(hierarchy.total))}</strong></span></div><div class="allocation-hierarchy-layout"><div class="allocation-hierarchy-chart">${donut(hierarchy.values,hierarchy.total,'可配置资产',hierarchy.labels,hierarchy.colors)}<p>公积金等受限资产 ${money(state.steward?.restricted||0)} 单独列示<br>配置比例不含受限资产、负债及手工排除项</p></div><div class="allocation-hierarchy-tree" aria-label="资产大类与逐层组成"><p class="allocation-adjustment-note">${adjustmentNote}</p>${parents||'<p class="help">暂无可配置资产。</p>'}</div></div><p class="help allocation-hierarchy-note">${esc(hierarchy.note||'大类、细类和持仓是同一批资产的逐层展开，金额不相加。')}</p></section>`;
}
document.addEventListener('click',event=>{
 const button=event.target.closest('button[data-bond-classification]');
 if(!button)return;
 const position=state.positions.find(p=>p.id===button.dataset.bondClassification);
 if(!position)return toast('持仓资料已变化，请刷新后重试');
 const form=$('#bond-classification-form');
 form.reset();
 form.dataset.positionId=position.id;
 $('.form-error',form).textContent='';
 const label=position.exposure_group==='bond'?'其他债券（久期未核）':position.exposure_label;
 $('#bond-classification-position').textContent=[productName(position),position.account,label&&'当前分类 '+label].filter(Boolean).join(' · ');
 field(form,'exposure_group').value=state.settings.exposure_overrides?.[position.id]||'';
 $('#bond-classification-dialog').showModal();
});
document.addEventListener('submit',event=>{
 const form=event.target;
 if(form.id!=='bond-classification-form')return;
 event.preventDefault();
 submit(form,async()=>{
  const result=await api('/api/positions/'+encodeURIComponent(form.dataset.positionId),{
   action:'classify_bond',exposure_group:field(form,'exposure_group').value
  });
  if(editableBondGroups.has(result.exposure_group)){
   allocationExpandedDetails.add('parent:bonds');
   allocationExpandedDetails.add('parent:bonds|child:'+result.exposure_group);
  }
  $('#bond-classification-dialog').close();
  await refresh();
  toast('债券分类已保存');
 });
});
function allocationLensesMarkup(){
 const views=state.allocation_views;if(!views)return '';
 const lenses=(views.lenses||[]).filter(lens=>['risk','liquidity','currency'].includes(lens.key));
 return `<details class="panel allocation-auxiliary" data-live-key="allocation-auxiliary" data-allocation-hierarchy-key="aux:lenses" ${allocationOpenAttribute('aux:lenses')}><summary><strong>辅助视角</strong><span>波动风险 · 资金可用方式 · 计价币种</span></summary><p class="help">${esc(views.method)}</p><div class="table-wrap"><table class="exposure-table"><thead><tr><th>视角</th><th>分类与持仓</th><th class="numeric">金额</th><th class="numeric">占比</th></tr></thead>${lenses.map(v=>`<tbody data-lens="${esc(v.key)}">${v.groups.filter(g=>g.value>0).map((g,i)=>`<tr><td>${i?'':esc(v.title)}</td><td><details><summary>${esc(g.label)}</summary><small>${esc(v.note)}</small>${g.positions.map(p=>`<div class="mini-row"><span>${esc(p.name)}<small class="asset-code">${esc(p.account)} · ${esc(p.reason)}</small></span><strong>${money(p.value)}</strong></div>`).join('')}</details></td><td class="numeric">${money(g.value)}</td><td class="numeric">${v.total?pct(g.value/v.total):'—'}</td></tr>`).join('')}</tbody>`).join('')}</table></div></details>${views.provident_interest?.available?`<details class="allocation-provident-support" data-live-key="allocation-provident-support" data-allocation-hierarchy-key="aux:provident" ${allocationOpenAttribute('aux:provident')}><summary>公积金利息与计息依据</summary>${providentInterestMarkup()}</details>`:''}${allocationReturnMarkup()}`;
}
document.addEventListener('toggle',event=>{const details=event.target;if(!details.matches?.('[data-allocation-hierarchy-key]')||!details.isConnected)return;const key=details.dataset.allocationHierarchyKey;if(details.open)allocationExpandedDetails.add(key);else allocationExpandedDetails.delete(key);},true);
// Native toggle is queued; retain a user's click even if a refresh renders immediately.
document.addEventListener('click',event=>{const summary=event.target.closest?.('summary'),details=summary?.parentElement;if(event.defaultPrevented||!details?.matches('[data-allocation-hierarchy-key]'))return;const key=details.dataset.allocationHierarchyKey;if(details.open)allocationExpandedDetails.delete(key);else allocationExpandedDetails.add(key);});
function allocationReturnMarkup(){
 const views=state.allocation_views;if(!views)return '';
 if(allocationReturnDraft===null){const saved=state.settings.allocation_return_assumptions;allocationReturnDraft={...(saved||{})};allocationReturnMode=saved?'saved':'draft';}
 delete allocationReturnDraft.restricted; // CPF is shown separately, outside this investment scenario.
 const year=state.advice?.year||{};
 return `<details class="panel section-space return-scenario" ${allocationReturnOpen?'open':''}><summary><strong>年化收益情景（可选）</strong></summary><div class="panel-head section-space"><div><h2>风险与年化收益情景</h2><p>先看每类资产的波动属性，再用年化假设测算配置结果。</p></div><span class="pill" id="return-scenario-mode">${allocationReturnMode==='saved'?'我的已保存假设':allocationReturnMode==='example'?'数学演示 · 尚未保存':'编辑中的假设'}</span></div><div class="return-summary"><div><span>组合年化假设</span><strong id="return-weighted">—</strong><small id="return-coverage"></small></div><div><span>我的年化目标</span><strong>${state.steward.policy.annual_return_goal_percent==null?'未设置':fmt(state.steward.policy.annual_return_goal_percent,1)+'%'}</strong><small id="return-goal-gap"></small></div><div><span>全资产实际年化</span><strong>${year.annualized_return==null?'待核算':pct(year.annualized_return)}</strong><small>需完整资金流及至少365天记录 · <button class="text-button" data-go="reviews">收益复盘</button></small></div></div><p class="help return-example-note">当前数值是${allocationReturnMode==='example'?'可编辑的数学演示，不是产品预期收益、历史收益或市场预测':'你保存或编辑的测算假设，不是产品收益承诺'}。假设一年内仓位与汇率不变、无新增资金；未扣税费和融资成本。空白项目不会按0%处理。</p><form id="allocation-return-form"><div class="table-wrap"><table class="return-table"><thead><tr><th>投资类别 / 占比</th><th>波动参考</th><th class="numeric">年化假设 %</th><th>图形与一年情景收益</th></tr></thead><tbody>${views.rows.map(r=>`<tr data-return-key="${r.key}"><td><strong>${esc(r.label)}</strong><small class="asset-code">${pct(r.weight)} · ${money(r.value)}</small></td><td>${esc(r.risk_label)}</td><td class="numeric"><input type="number" name="${r.key}" min="-100" max="100" step="any" value="${allocationReturnDraft[r.key]??''}" aria-label="${esc(r.label)}年化假设"></td><td class="return-plot-cell"><div data-return-plot="${r.key}"></div></td></tr>`).join('')}</tbody></table></div><div class="form-error" role="alert"></div><div class="scenario-actions"><button type="submit" class="button primary">保存我的假设</button><button type="button" class="button" data-return-example>载入数学演示</button><button type="button" class="text-button" data-return-clear>全部清空</button></div></form><details class="section-space"><summary>如何理解这些图和数字</summary><p class="help">波动分层只用于相对观察；同一类别的信用、集中度、杠杆和汇率风险可能不同。收益情景按可配置资产计算，不含公积金；实际收益复盘仍按全部资产。收益情景＝当前各类金额×对应年化假设，组合假设按配置资产权重加权，不把工资或股票归属计为投资收益。公积金参考利率仅用于已明确的人民币住房公积金；受限大类中混有其他资产时不自动填入。你保存的假设会保留，参考利率不代表未来始终不变。</p><p class="help">${views.sources.map(s=>`<a href="${esc(s.url)}" target="_blank" rel="noopener noreferrer">${esc(s.title)}</a>`).join(' · ')}</p></details></details>`;
}
function updateAllocationReturn(){
 const form=$('#allocation-return-form');if(!form)return;
 let covered=0,weighted=0;const rows=state.allocation_views.rows;
 const rates=rows.map(r=>{const input=field(form,r.key),raw=input?.value??'';return raw!==''&&Number.isFinite(Number(raw))&&Number(raw)>=-100&&Number(raw)<=100?Number(raw):null;});
 const scale=Math.max(10,...rates.filter(x=>x!==null).map(Math.abs));
 rows.forEach((r,i)=>{const rate=rates[i];allocationReturnDraft[r.key]=rate;if(rate!==null){covered+=r.weight;weighted+=r.weight*rate;}
  const profit=rate===null?null:r.value*rate/100,width=rate===null?0:Math.abs(rate)/scale*48,left=rate!==null&&rate<0?50-width:50;
  const slot=$(`[data-return-plot="${r.key}"]`);slot.innerHTML=`<button type="button" class="return-bar" aria-label="${esc(r.label)}：${rate===null?'未填写假设':fmt(rate,2)+'%，一年情景收益'+money(profit)}"><span class="return-axis"></span><span class="return-fill ${rate<0?'negative pnl-negative':'positive pnl-positive'}" style="left:${left}%;width:${width}%"></span><span class="return-rate">${rate===null?'未填写':fmt(rate,2)+'%'}</span><span class="return-hover">${esc(r.label)} · ${rate===null?'缺少假设':fmt(rate,2)+'%'}<br>一年情景收益 ${profit===null?'未知':money(profit)}</span></button><small class="asset-code">${profit===null?'收益未知':money(profit)}</small>`;
 });
 const complete=rows.length>0&&covered>=.999999;
 $('#return-weighted').textContent=complete?fmt(weighted,2)+'%':'假设未填全';
 $('#return-coverage').textContent='假设覆盖 '+pct(covered)+(complete?' · 一年情景收益 '+money(state.allocation_views.total*weighted/100):' · 不将缺失项目当0%');
 const goal=state.steward.policy.annual_return_goal_percent;$('#return-goal-gap').textContent=goal==null?'请先设置自己的投资目标':complete?'较目标 '+(weighted-goal>=0?'+':'')+fmt(weighted-goal,2)+' 个百分点':'填写全部类别后比较';
}
document.addEventListener('input',e=>{if(!e.target.closest('#allocation-return-form'))return;allocationReturnMode='draft';$('#return-scenario-mode').textContent='编辑中的假设';updateAllocationReturn();});
document.addEventListener('click',e=>{const b=e.target.closest('button');if(!b||(!b.hasAttribute('data-return-example')&&!b.hasAttribute('data-return-clear')))return;allocationReturnDraft=b.hasAttribute('data-return-example')?allocationReferenceExamples():{};allocationReturnMode=b.hasAttribute('data-return-example')?'example':'draft';const section=$('.return-scenario');allocationReturnOpen=section.open;section.outerHTML=allocationReturnMarkup();updateAllocationReturn();});
document.addEventListener('submit',e=>{const form=e.target;if(form.id!=='allocation-return-form')return;e.preventDefault();submit(form,async()=>{updateAllocationReturn();await api('/api/settings',{allocation_return_assumptions:allocationReturnDraft});allocationReturnMode='saved';await refresh();toast('已保存测算假设，持仓金额未改变');});});

document.addEventListener('toggle',e=>{if(e.target.matches?.('.return-scenario'))allocationReturnOpen=e.target.open;},true);
