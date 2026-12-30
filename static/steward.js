'use strict';
function allocationDisciplineMarkup(){
 const b=state.steward;if(!b)return '';const p=b.policy;
 const hasTargets=b.targets_confirmed&&state.exposure_allocation?.total>0&&typeof allocationAdjustmentMarkup==='function';
 const adjustment=row=>hasTargets&&row.key!=='restricted'
  ?allocationAdjustmentMarkup(row.value,row.target_amount)||'—'
  :'—';
 return `<article class="panel section-space"><div class="panel-head"><div><h2>现在与目标差多少？</h2><p>按当前可配置资产与已确认目标计算。</p></div><span class="pill">${b.targets_confirmed?'目标已确认':'目标尚未确认'}</span></div><div class="table-wrap"><table><thead><tr><th>投资方向</th><th class="numeric">当前占比</th><th class="numeric">目标占比</th><th class="numeric">偏离</th><th class="numeric">调配金额</th><th>观察</th></tr></thead><tbody>${b.drift.map(r=>`<tr><td>${esc(r.label)}</td><td class="numeric">${fmt(r.weight_percent,1)}%</td><td class="numeric">${r.target_percent==null?'未设置':fmt(r.target_percent,1)+'%'}</td><td class="numeric">${r.drift_pp==null?'—':(r.drift_pp>0?'+':'')+fmt(r.drift_pp,1)+'个百分点'}</td><td class="numeric">${adjustment(r)}</td><td>${r.review?'超过你的观察阈值':!p.confirmed?'尚未确认观察阈值':r.drift_pp==null?'先确认目标':'阈值内'}</td></tr>`).join('')}</tbody></table></div><details class="section-space"><summary>个股集中度 · 按同一发行人跨账户合并</summary>${b.issuers.slice(0,6).map(i=>`<div class="mini-row"><span>${esc(i.name)}${i.employer_grant?' · 含雇主激励':''}${i.over_limit?' · 超过你的上限':''}</span><strong>${fmt(i.weight*100,1)}% · ${money(i.value)}</strong></div>`).join('')}<p class="help">只对直接持有个股合并，不把基金管理公司当作底层发行人。指数之间仍可能重仓同一公司，未取得完整底层持仓前不伪造精确重叠率。</p></details><details class="section-space"><summary>我的配置纪律（可选，设置一次即可）</summary><form id="wealth-policy-form"><p class="help">这些是你自己设定的观察线，不会自动买卖。5个百分点只是可修改的观察起点；收益目标在上方设置，每人独立保存。</p><div class="form-grid"><label>现金存款最低预留（人民币）<input type="number" min="0" max="1000000000" step="0.01" name="cash_floor_cny" value="${p.cash_floor_cny??''}" placeholder="未设定"></label><label>配置偏离观察线（百分点）<input type="number" min="0" max="100" step="0.1" name="drift_band_pp" value="${p.drift_band_pp}" required></label></div><div class="checks"><label><input name="confirmed" type="checkbox" ${p.confirmed?'checked':''}>我确认以上预留和观察线符合我的安排</label></div><div class="form-error" role="alert"></div><button type="submit" class="button primary">保存配置纪律</button></form><p class="help">现金类在主图仍合并统计；模拟预留只把已登记的人民币现金存款当作可支付余额，不自动卖出货币基金、逆回购或银行理财。</p></details></article>`;
}
document.addEventListener('submit',e=>{if(e.target.id!=='wealth-policy-form')return;e.preventDefault();submit(e.target,async()=>{await api('/api/settings',{wealth_policy:formData(e.target)});lastExposurePlan=null;await refresh();toast('配置纪律已保存；持仓没有改变');});});

function riskMarkup(){
 const lines=state.steward?.red_lines||state.red_lines,counts=lines?.summary;
 if(!counts||valuationMissing()||state.valuation_partial)return '<span class="pill amber">风控红线 · 待补齐估值</span>';
 const status=counts.red?'red':counts.yellow?'yellow':'green';
 const words={green:'正常',yellow:'关注',red:'超限'};
 const rows=[...lines.rows].sort((a,b)=>['red','yellow','green'].indexOf(a.status)-['red','yellow','green'].indexOf(b.status));
 return `<details class="risk-lines" data-live-key="risk-lines"><summary><span class="risk-pill risk-${status}">风控红线 ${counts.green}/${counts.total} 绿</span> ${counts.red?`<b class="risk-red">${counts.red} 项超限</b>`:''}</summary>
 <p class="help">占可配置资产 ${money(lines.investable_total)}，不含公积金、负债和手动排除项。外汇按外币资产减外币负债，加人民币产品中已识别的美国权益估算，未计对冲。地区不明时仅列已识别金额。</p>
 <div class="table-wrap"><table><thead><tr><th>项目</th><th>当前</th><th>范围</th><th>操作</th></tr></thead><tbody>${rows.map(r=>`<tr><th scope="row"><span class="risk-${esc(r.status)}">${words[r.status]}</span> ${esc(r.label)}</th><td>${esc(r.current_display)}</td><td>${esc(r.threshold_display)}</td><td>${esc(r.action_hint)}</td></tr>`).join('')}</tbody></table></div>
 <button type="button" class="text-button" data-open-risk>修改风控设置 →</button></details>`;
}

const riskNames={debt_pct:'有息负债上限',leveraged_pct:'杠杆产品上限',employer_target_pct:'雇主股目标',employer_cap_pct:'雇主股上限',single_issuer_pct:'其他单一个股上限',direct_stocks_pct:'直持个股上限',china_pct:'中国相关权益上限',us_pct:'美国权益上限',cash_floor_pct:'境内活期及现金理财下限',fx_min_pct:'外汇下限',fx_max_pct:'外汇上限',equity_drift_pp:'权益偏离',bond_drift_pp:'固收偏离',gold_drift_pp:'黄金偏离'};
function vestingRow(e={},index=-1){
 return `<div class="vesting-row" data-index="${index}"><label>归属日<input type="date" required value="${esc(e.date||e.vest_date||e.vesting_date)}"></label><label>股票<input required maxlength="80" value="${esc(e.name||e.symbol)}"></label><label>预计可用人民币<input type="number" step="any" min="0" value="${esc(e.amount_cny??(!e.currency||e.currency==='CNY'?e.amount:''))}"></label><button class="text-button" type="button" data-remove-vesting>移除</button></div>`;
}
function riskSettingsMarkup(){
 const saved=state.steward?.red_lines?.policy||state.red_lines?.policy;
 if(!saved)return '';
 const accounts=state.settings.employer_grant_accounts||[];
 return `<details class="panel section-space" id="risk-settings"><summary>风控设置与股票归属计划</summary>
 <form id="risk-form"><h3>雇主股票激励账户</h3><p class="help">勾选账户内的直持个股会与其他账户的同一发行人合并。</p>
 <div class="checks">${state.accounts.map(a=>`<label><input type="checkbox" name="employer" value="${esc(a.id)}" ${accounts.includes(a.id)?'checked':''}>${esc(a.name)}</label>`).join('')}</div>
 <h3>仓位上限与偏离范围</h3><div class="form-grid">${Object.entries(riskNames).map(([k,name])=>`<label>${name}（${k.endsWith('_pp')?'± 百分点':'%'}）<input type="number" placeholder="未启用" min="0" max="100" step="any" name="${k}" value="${esc(saved[k]??'')}"></label>`).join('')}</div>
 <p class="help">境内活期及可随时赎回的人民币现金理财计入底线，实际支出仍限可用存款。现金底线取比例与应急月数 × 月支出中较高者。月支出与应急月数在「目标与建议」中调整。</p>
 <h3>股票归属计划</h3><div id="vesting-rows">${(state.settings.vesting_schedule||[]).map(vestingRow).join('')}</div><button type="button" class="text-button" data-add-vesting>＋ 添加归属日</button>
 <div class="form-error" role="alert"></div><button type="submit" class="button primary">保存风控设置</button></form></details>`;
}
document.addEventListener('submit',e=>{
 if(e.target.id!=='risk-form')return;
 const form=e.target;
 submit(form,async()=>{
  const raw=new FormData(form);
  const red_line_policy=Object.fromEntries(Object.keys(riskNames).filter(k=>raw.get(k)!=='').map(k=>[k,Number(raw.get(k))]));
  const vesting_schedule=$$('.vesting-row',form).map(row=>{
   const [day,name,amount]=$$('input',row);
   const event={...state.settings.vesting_schedule?.[row.dataset.index],date:day.value,name:name.value.trim()};
   if(amount.value===''){delete event.amount_cny;if(!event.currency||event.currency==='CNY')delete event.amount;}
   else event.amount_cny=Number(amount.value);
   return event;
  });
  if(red_line_policy.fx_min_pct>red_line_policy.fx_max_pct||red_line_policy.employer_target_pct>red_line_policy.employer_cap_pct)throw Error('目标或下限不能高于上限');
  await api('/api/settings',{employer_grant_accounts:raw.getAll('employer'),red_line_policy,vesting_schedule});
  await refresh();
  if(!state.settings.red_line_policy)throw Error('服务端尚未保存风控设置，请确认版本。');
  toast('风控设置已保存');
 });
});
function eventMarkup(expand=false){
 const events=state.steward?.upcoming_events||[];
 if(!events.length)return expand?'<p>暂无已登记的到期或归属安排</p>':'';
 const vest=events.filter(e=>e.kind==='vesting').length;
 const title=[events.length-vest?`${events.length-vest} 笔到期`:'',vest?`${vest} 次归属`:''].filter(Boolean).join('、');
 return `<details class="upcoming-events" ${expand?'open':''}><summary>${expand?'':'未来 30 天 · '}${title}</summary>${events.map((e,i)=>`<div class="mini-row"><span>${esc(e.date)} · ${esc(e.name)}${e.kind==='vesting'?'归属':'到期'}<small class="asset-code">${esc(e.redeem_window)} ${e.expected_yield!=null?'预期年化 '+fmt(e.expected_yield)+'%':''}</small></span>${e.amount>0?`<button type="button" class="text-button" data-event-plan="${i}">${money(e.amount)} 模拟 →</button>`:'金额待确认'}</div>`).join('')}</details>`;
}
document.addEventListener('click',async e=>{
 const b=e.target.closest('button');if(!b)return;
 if(b.hasAttribute('data-open-risk')){
  allocationView='structure';changePage('allocation');const settings=$('#risk-settings');
  if(settings){settings.open=true;revealCard(settings,$('summary',settings));}
 }
 if(b.hasAttribute('data-remove-vesting'))b.closest('.vesting-row').remove();
 if(b.hasAttribute('data-add-vesting')){$('#vesting-rows').insertAdjacentHTML('beforeend',vestingRow());$('#vesting-rows .vesting-row:last-child input').focus();}
 if(b.hasAttribute('data-event-plan')){
  const event=state.steward.upcoming_events[Number(b.dataset.eventPlan)];
  if(!event?.amount)return;
  invalidatePlan();planDraft={funding_mode:event.kind==='vesting'?'new':'maturing',budget:String(event.amount),maturing_holding_id:event.holding_id||''};
  allocationView='plan';changePage('allocation');revealCard($('#exposure-plan-form'),$('#exposure-plan-form [name=funding_mode]'));
  if(event.kind==='vesting')toast('仅模拟归属后可用现金，已入账的资产请勿重复计入');
 }
 if(b.dataset.retrySource&&!retryBlocked())return withBusyButton(b,async()=>{
  await api('/api/sync',{scope:[b.dataset.retrySource]});
  toast('已提交本项重试');
  await refresh();
 });
});

function positionMetadata(p){
 const lt=p.lookthrough||{};
 const fields={equity_pct:'权益',bond_pct:'债券',cash_pct:'现金',gold_pct:'黄金',cn:'权益中的中国',us:'权益中的美国',other:'权益中的其他地区'};
 $('#position-lookthrough .form-grid').innerHTML=Object.entries(fields).map(([k,label])=>`<label>${label} %<input type="number" min="0" max="100" step="any" data-weight="${k}" value="${esc(lt[k]??lt.regions?.[k])}"></label>`).join('')+
  `<label>比例日期<input type="date" data-weight="as_of" max="${dateToday()}" value="${esc(lt.as_of)}"></label>`;
 $('#position-lookthrough').open=!!p.lookthrough;
 $('#position-maturity').open=!!p.maturity_date;
}
function showMetadata(){
 const f=$('#position-form'),asset=field(f,'asset_class').value,key=field(f,'exposure_group').value;
 $('#position-lookthrough').hidden=key?key!=='multi_asset':asset!=='multi_asset';
 $('#position-maturity').hidden=(f.dataset.managed!=='1'&&field(f,'provider').value!=='manual')||!(key?['bank_wealth','short_bond','long_bond','bond'].includes(key):['wealth','bond','short_bond'].includes(asset));
 for(const box of [$('#position-lookthrough'),$('#position-maturity')])for(const el of $$('input',box))el.disabled=box.hidden;
}
document.addEventListener('change',e=>{if(e.target.closest('#position-form'))showMetadata();});
function readMetadata(form,data){
 const original=state.positions.find(p=>p.id===data.id);
 if(!$('#position-maturity').hidden){
  data.expected_yield=data.expected_yield===''?null:Number(data.expected_yield);
  if(!data.maturity_date&&data.expected_yield==null&&!data.redeem_window&&!original?.maturity_date&&!original?.redeem_window&&original?.expected_yield==null){
   delete data.maturity_date;delete data.expected_yield;delete data.redeem_window;
  }
 }
 if($('#position-lookthrough').hidden)return;
 const values=$$('[data-weight]',form);
 if(!values.some(el=>el.value!=='')){if(original?.lookthrough)data.lookthrough=null;return;}
 const {as_of,cn,us,other,...weights}=Object.fromEntries(values.map(el=>[el.dataset.weight,el.type==='date'?el.value:Number(el.value)]));
 if(!as_of||Math.abs(Object.values(weights).reduce((s,v)=>s+v,0)-100)>1e-6||(weights.equity_pct&&Math.abs(cn+us+other-100)>1e-6))throw Error('请填写比例日期，并检查资产与权益地区比例各合计 100%。');
 data.lookthrough={...weights,regions:{cn,us,other},as_of};
}
function fundingFields(){
 const mode=planDraft.funding_mode,id=planDraft.maturing_holding_id;
 const holdings=state.positions.filter(p=>p.include_allocation&&p.base_value>0&&['bank_wealth','short_bond','long_bond','bond'].includes(p.exposure_group));
 const amount=mode==='maturing'?holdings.find(p=>p.id===id)?.base_value??'':mode==='excess'?state.steward.excess_cash_cny:planDraft.budget;
 const options={new:'新工资或新资金',maturing:'到期理财或定期持仓',excess:'现金底线以上的结余',existing:'已入账现金 · 自定金额'};
 return `<label>资金来源<select name="funding_mode">${Object.entries(options).map(([k,label])=>`<option value="${k}" ${mode===k?'selected':''}>${label}</option>`).join('')}</select></label>
 <label ${mode==='maturing'?'':'hidden'}>到期持仓<select name="maturing_holding_id" ${mode==='maturing'?'required':'disabled'}><option value="">请选择持仓</option>${holdings.map(p=>`<option value="${esc(p.id)}" ${p.id===id?'selected':''}>${esc(p.name)} · ${esc(p.account)} · ${money(p.base_value)}</option>`).join('')}</select></label>
 <label>可配置金额<input name="budget" type="number" min="0" step="any" value="${esc(amount)}" placeholder="输入人民币金额" ${['excess','maturing'].includes(mode)?'readonly':''} required></label>`;
}

function simulationMarkup(){
 return `<details class="simulation" id="simulation">
  <summary>模拟调仓沙盒（What-If）与压力测试</summary>
  <p class="help">纯模拟测算，不修改真实账本。金额按人民币等值填写，不计税费和汇兑成本。按类别转出时按比例减持同币种整笔产品，不拆卖组合底层。</p>
  <div class="sim-actions"><button class="button small" type="button" data-preset="employer">减持雇主股转美股 / 固收</button>
  <button class="button small" type="button" data-preset="inflow">新增资金分配</button></div>
  <div id="simulation-legs" data-live-retain></div>
  <div class="sim-actions"><button class="button" type="button" data-add-leg>＋ 添加一笔</button>
  <button class="button primary" type="button" data-run-simulation data-busy-key="simulate">模拟测算</button></div>
  <div id="simulation-results" aria-live="polite" data-live-retain></div></details>`;
}

const simulationClasses={fixed_income:'固收',equity:'权益',gold:'黄金',cash:'现金',other:'其他 / 未穿透'};
function simulationLeg(from='new_cash',to='cash:CNY',amount=''){
 const buckets=Object.keys(simulationClasses).filter(k=>k!=='other').flatMap(key=>['CNY','USD','HKD'].map(currency=>{
  const title=key==='equity'?{CNY:'境内权益',USD:'美股标普',HKD:'港股恒生'}[currency]:simulationClasses[key];
  return [key+':'+currency,title+' · '+currency];
 }));
 const holdings=state.positions.filter(p=>p.include_allocation&&!['restricted','liability'].includes(p.asset_class)&&p.exposure_group!=='restricted')
  .map(p=>['holding:'+p.id,p.name+' · '+p.account+' · '+p.currency]);
 const options=selected=>[...buckets,...holdings].map(([value,label])=>
  `<option value="${esc(value)}" ${selected===value?'selected':''}>${esc(label)}</option>`).join('');
 return `<div class="sim-leg"><label>转出<select name="from"><option value="new_cash">新增资金</option>${options(from)}</select></label>
  <label>转入<select name="to">${options(to)}</select></label>
  <label>金额（人民币）<input type="number" inputmode="decimal" name="amount_cny" min="0.01" max="10000000000" step="0.01" required value="${esc(amount)}"></label>
  <button class="text-button" type="button" data-remove-leg>移除</button></div>`;
}

function simulationResults(data){
 const {before,after}=data;
 const percent=n=>Number.isFinite(n)?fmt(n,2)+'%':'—';
 const row=(name,read)=>`<tr><th scope="row">${esc(name)}</th><td>${read(before)}</td><td>${read(after)}</td></tr>`;
 const table=(title,rows)=>`<div class="table-wrap"><table><thead><tr><th>${title}</th><th>调仓前</th><th>调仓后</th></tr></thead><tbody>${rows}</tbody></table></div>`;
 const mix=Object.entries(simulationClasses).map(([key,name])=>row(name,s=>{
  const item=s.allocation[key];
  return percent(item.weight_pct)+'<small>'+(item.gap_pp==null?'目标未确认':'目标 '+percent(item.target_pct)+' · 差 '+fmt(item.gap_pp,2)+' 个百分点')+'</small>';
 })).join('');
 const exposures=Object.entries({CNY:'人民币',USD:'美元',HKD:'港币',onshore:'境内',offshore:'境外'})
  .map(([key,name])=>row(name,s=>money(s.currency_cny[key]??s.region_cny[key]))).join('');
 const colors={green:'正常',yellow:'关注',red:'超限'};
 const risks=before.red_lines.rows.map((item,i)=>row(item.label,s=>{
  const r=s.red_lines.rows[i];
  return `<span class="risk-${esc(r.status)}">${esc(colors[r.status])}</span> ${esc(r.current_display)}<small>${esc(r.threshold_display)}</small>`;
 })).join('');
 const scenarios={us_drop_cny_up:'美股跌 25% · 美元港币跌 5%',cnhk_drop:'中港权益跌 20%',employer_halve:'雇主股跌 50%'};
 const stress=Object.entries(scenarios).map(([key,name])=>row(name,s=>{
  const r=s.stress_tests[key];
  return `回撤 ${money(r.drawdown_cny)} · ${percent(r.drawdown_pct)}<small>剩余 ${money(r.post_shock_investable_cny)} · 现金可用 ${r.onshore_cash_months==null?'月数待补支出':fmt(r.onshore_cash_months,1)+' 个月'}</small>`;
 })).join('');
 return `<h3>可投资净资产与配置</h3>${table('资产 / 目标减当前',row('可投资净资产',s=>money(s.investable_net_worth_cny))+mix+exposures+row('年收入估算',s=>money(s.annual_income_cny)+'<small>未覆盖 '+money(s.income_uncovered_cny)+'</small>'))}
  <p class="help">预计年收入变化 ${signMoney(data.annual_income_delta_cny)}。优先采用已填预期年化，其次采用已核验的近 12 个月股息率或固收、现金参考收益。净额扣负债，配置按可配置资产计算。境内外按持仓地区及币种近似划分。</p>
  <h3>压力测试</h3><div class="sim-stress">${table('情景',stress)}</div>
  <p class="help">地区仅计已识别权益，外汇沿用风控敞口，股价和汇率依次冲击。境内流动现金月数按已填月支出估算。</p>
  <h3>风控红线 · ${before.red_lines.summary.red} → ${after.red_lines.summary.red} 项超限</h3>
  <div class="sim-risks">${table('项目',risks)}</div>
  <button type="button" class="button" data-copy-simulation>复制执行清单</button>`;
}

(()=>{
 let revision=0;
 function invalidate(){
  revision++;
  $('#simulation-results')?.replaceChildren();
 }
 window.addEventListener('workspace:records-changed',invalidate);
 window.addEventListener('workspace:simulation-invalid',()=>{
  invalidate();
  $('#simulation-legs')?.replaceChildren();
  if($('#simulation'))$('#simulation').open=false;
 });
 window.addEventListener('workspace:clear-private',invalidate);
 document.addEventListener('toggle',e=>{
  if(e.target.id==='simulation'&&e.target.open&&!$('#simulation-legs').children.length)
   $('#simulation-legs').innerHTML=simulationLeg();
 },true);
 document.addEventListener('input',e=>{if(e.target.closest('#simulation-legs'))invalidate();});
 document.addEventListener('click',e=>{
  const button=e.target.closest('#simulation button');
  if(!button)return;
  const list=$('#simulation-legs'),output=$('#simulation-results');
  const legs=()=>$$('.sim-leg',list).map(el=>({
   from:$('[name=from]',el).value,to:$('[name=to]',el).value,amount_cny:$('input',el).valueAsNumber
  }));
  if(button.hasAttribute('data-copy-simulation'))return withBusyButton(button,async()=>{
   if(privacy.mode!=='normal')return toast('请切回正常模式再复制含金额的清单');
   const lines=$$('.sim-leg',list).map((el,i)=>{
    const [from,to]=$$('select',el).map(select=>select.selectedOptions[0].text);
    return `${i+1}. ${from} → ${to} · ${money($('input',el).valueAsNumber)}`;
   });
   await navigator.clipboard.writeText(['模拟调仓执行清单 · 未执行，请核对税费与实际可用金额',...lines].join('\n'));
   toast('执行清单已复制');
  });
  invalidate();
  if(button.dataset.preset==='employer'){
   const ids=state.steward.issuers.filter(i=>i.employer_grant).flatMap(i=>i.positions);
   const p=state.positions.find(p=>ids.includes(p.id)&&p.base_value>=.1);
   if(!p)return toast('未找到已标记的雇主股，请先核对风控设置');
   const amount=Math.floor(p.base_value*10)/100;
   list.innerHTML=simulationLeg('holding:'+p.id,'equity:USD',amount)+simulationLeg('holding:'+p.id,'fixed_income:CNY',amount);
  }else if(button.dataset.preset==='inflow'){
   list.innerHTML=simulationLeg('new_cash','cash:CNY',5000)+simulationLeg('new_cash','fixed_income:CNY',5000);
  }else if(button.hasAttribute('data-add-leg')){
   if(list.children.length>=20)return toast('最多模拟 20 笔');
   list.insertAdjacentHTML('beforeend',simulationLeg());
  }else if(button.hasAttribute('data-remove-leg')){
   button.closest('.sim-leg').remove();
  }else if(button.hasAttribute('data-run-simulation')){
   if(!list.children.length)return toast('请先添加一笔调仓');
   if($$('input',list).some(input=>!input.reportValidity()))return;
   const request=revision;
   return withBusyButton(button,async()=>{
    const result=await api('/api/steward/simulate',{legs:legs()});
    if(request===revision&&output.isConnected)output.innerHTML=simulationResults(result);
   });
  }
 });
})();
