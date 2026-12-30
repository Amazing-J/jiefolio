'use strict';


const panoramaPage=(()=>{
 const root=()=>$('#page-reviews');
 const labels={equity:'股票 / 权益',bank_wealth:'银行理财',bond:'债券',cash:'现金',provident_fund:'公积金',other_restricted:'其他受限',other:'其他净额'};
 const yields={bank_wealth_yield_percent:'银行理财',bond_yield_percent:'债券',cash_yield_percent:'现金管理'};
 const colors={savings:'#4575ad',equity:'#197c82',fixed:'#bf904a',cash:'#94baca',provident_fund:'#8987b8',other_restricted:'#6c818b',other:'#aab5c2'};
 const initial=()=>({year:'',period:'year',start:'',end:'',pf:true,view:'trend',reverse:false,detail:''});
 let ui=initial(),data=null,request=0;
 const amount=n=>n==null?'—':money(n);
 const signed=n=>n==null?'—':signMoney(n);
 const rate=n=>n==null?'—':`${fmt(n*100,2)}%`;
 const short=n=>n==null?'—':Math.abs(n)>=10000?`${fmt(n/10000)} 万`:amount(n);
 const badge='<span class="ar-est">估</span>';
 const asset=r=>ui.pf?r?.total:r?.investable;
 const mark=k=>`<i class="ar-dot" style="background:${colors[k]}"></i>`;
 const btn=(key,value,label,active)=>`<button type="button" data-ar-${key}="${value}" aria-pressed="${active}">${label}</button>`;
 const month=(year,m)=>year+'-'+String(m).padStart(2,'0');
 function bounds(){
  const today=dateToday().slice(0,7),y=ui.year||today.slice(0,4);
  if(ui.period==='custom')return [ui.start,ui.end];
  if(ui.period==='last'){
   const d=new Date(today+'-01T00:00:00Z');
   d.setUTCMonth(d.getUTCMonth()-11);return [d.toISOString().slice(0,7),today];
  }
  if(ui.period==='year')return [y+'-01',y+'-12'];
  const q=Number(ui.period);
  return [month(y,q*3-2),month(y,q*3)];
 }

 function controls(){
  const today=dateToday(),year=Number(today.slice(0,4)),selected=Number(ui.year||year);
  const first=Math.min(year-1,Number(data?.earliest?.slice(0,4)||state.snapshots?.[0]?.date.slice(0,4)||year),selected);
  const years=Array.from({length:year-first+1},(_,i)=>year-i);
  return `<div class="ar-controls">
   <div class="ar-group">
    <select id="ar-year" aria-label="复盘年份">${years.map(y=>`<option value="${y}" ${y===selected?'selected':''}>${y} 年</option>`).join('')}</select>
    <div class="ar-switch">${[['year','全年'],['1','Q1'],['2','Q2'],['3','Q3'],['4','Q4'],['last','近 12 个月'],['custom','自定义区间']].map(([v,l])=>btn('period',v,l,ui.period===v)).join('')}</div>
   </div>
   <div class="ar-group">
    <label class="ar-pf"><input id="ar-pf" type="checkbox" ${ui.pf?'checked':''}> 含公积金</label>
    <button class="button small" type="button" data-ar-settings ${data?'':'disabled'}>估算年化设置</button>
   </div>
   ${ui.period==='custom'?`<form id="ar-custom"><input type="month" name="start" aria-label="起始月份" value="${esc(ui.start)}" required min="1900-01" max="${today.slice(0,7)}"> 至 <input type="month" name="end" aria-label="结束月份" value="${esc(ui.end)}" required min="1900-01" max="${today.slice(0,7)}"><button class="button small" type="submit">查看</button></form>`:''}
  </div>`;
 }

 function status(){
  const aligned=data.months.filter(r=>r.status==='aligned'),live=data.months.find(r=>r.status==='in_progress');
  const span=aligned.length?`对齐区间 ${aligned[0].month} 至 ${aligned.at(-1).month}（${aligned.length} 个可比月）`:'暂无相邻月末估值，已有记录可在下方查看';
  return `<p class="ar-status">${span}${live?`<span>${Number(live.month.slice(-2))} 月进行中 · 手工账户待月底更新</span>`:''}</p>`;
 }

 function strip(items){
  const sum=items.reduce((v,[,,n])=>v+Math.abs(n||0),0);
  return `<div class="ar-strip" aria-hidden="true">${items.map(([k,,n])=>`<i style="width:${sum?100*Math.abs(n||0)/sum:0}%;background:${colors[k]}"></i>`).join('')}</div>`;
 }
 function cards(){
  const s=data.summary,last=data.months.findLast(r=>asset(r)!=null),first=data.months.find(r=>r.status==='aligned');
  const change=s.months?s.investable_delta+(ui.pf?s.provident_fund_delta+s.other_restricted_delta:0):null;
  const opening=first?first.start_investable+(ui.pf?first.opening_groups.provident_fund+first.opening_groups.other_restricted:0):null;
  const parts=[['savings','净储蓄',s.net_savings],['equity','权益',s.equity_return],['fixed','固收与现金',s.fixed_cash_return]];
  if(ui.pf)parts.push(['provident_fund','公积金',s.provident_fund_delta]);
  if(ui.pf&&s.other_restricted_delta)parts.push(['other_restricted','其他受限',s.other_restricted_delta]);
  return `<div class="ar-cards">
   <article class="card hero"><div class="metric-label">${last?.source==='live'?'当前':'期末'}净资产 · ${ui.pf?'含':'不含'}公积金</div>
    <strong>${short(asset(last))}</strong><small>${last?.date||'暂无估值'}</small>
    <small>可比月净增 ${short(change)} <b>${opening>0?rate(change/opening):''}</b></small></article>
   <article class="card"><div class="metric-label">财富增长拆解 · 按绝对值</div>${strip(parts)}
    <div class="ar-parts">${parts.map(([k,l,n])=>`<small>${mark(k)}${l}<b title="${signed(n)}">${short(n)}</b></small>`).join('')}</div></article>
   <article class="card"><div class="metric-label">区间工资收入 · 税后实发</div>
    <strong data-mask>${short(s.salary_income)}</strong><small data-mask>${s.salary_months?`已录 ${s.salary_months} 个月 · 月均 ${short(s.salary_income/s.salary_months)}`:'未录工资'}</small>
    <small>公积金新增 ${short(s.provident_fund_delta)}</small></article>
   <article class="card"><div class="metric-label">投资收益 ${badge} · 不含公积金</div>
    <strong class="${profitClass(s.total_investment_return)}">${short(s.total_investment_return)}</strong>
    <small>时间加权 <b class="${profitClass(s.cumulative_return)}">${rate(s.cumulative_return)}</b> · ${s.rate_months} 个月</small>
    <small>平均资本回报率 ${rate(s.simple_return)}</small></article>
  </div>`;
 }

 function composition(r){
  const g=r.groups;
  if(!g)return [];
  return [['equity','权益',g.equity],['fixed','固收理财',g.bank_wealth+g.bond],['cash','现金',g.cash],
   ...(ui.pf?[['provident_fund','公积金',g.provident_fund]]:[]),...(ui.pf&&g.other_restricted?[['other_restricted','其他受限',g.other_restricted]]:[]),...(g.other?[['other','其他净额',g.other]]:[])];
 }
 function tooltip(r){
  const day=ui.view==='daily',label=day?r.date:r.month;
  if(ui.view==='mix')return [label,...composition(r).map(([,l,n])=>l+' '+amount(n))].join(' · ');
  return [label,'净资产 '+amount(asset(r)),...day?[]:['可投资 '+amount(r.investable),'投资收益 '+signed(r.total_investment_return),'收益率 '+rate(r.monthly_return)]].join(' · ');
 }
 function plot(){
  const day=ui.view==='daily',mix=ui.view==='mix',points=day?data.daily:data.months;
  const values=points.map(asset).filter(Number.isFinite);
  if(!values.length)return '<p class="empty">所选期间暂无可用估值</p>';
  const lo=Math.min(...values),hi=Math.max(...values),span=(hi-lo)||Math.abs(hi)*.05||1;
  const top=mix?Math.max(1,...points.map(r=>composition(r).reduce((s,[,,n])=>s+Math.max(n,0),0))):hi+span*.12;
  const bottom=mix?0:lo-span*.12;
  const y=r=>100*(top-asset(r))/(top-bottom);
  const x=i=>100*(i+.5)/points.length;
  const tick=n=>Math.abs(top)>=10000?fmt(n/10000,span<10000&&!mix?2:1)+'万':fmt(n,span<10?2:0);
  const grid=Array.from({length:5},(_,i)=>`<div class="ar-grid" style="top:${i*25}%"><span>${tick(top-i*(top-bottom)/4)}</span></div>`).join('');
  const lines=mix?'':`<svg width="100%" height="100%" aria-hidden="true">${points.map((r,i)=>{
   const prev=points[i-1];
   if(asset(r)==null||asset(prev)==null)return '';
   const dotted=r.status==='in_progress'||r.status==='incomplete'||prev.status==='incomplete';
   return `<line x1="${x(i-1)}%" y1="${y(prev)}%" x2="${x(i)}%" y2="${y(r)}%" ${dotted?'stroke-dasharray="5 5"':''}/>`;
  }).join('')}</svg>`;
  const nodes=points.map((r,i)=>{
   const label=day?(i%5===0||i===points.length-1?r.date.slice(5):''):(points.length>12?r.month.slice(2).replace('-','/'):Number(r.month.slice(5))+'月');
   const live=r.status==='in_progress';
   const item=mix?`<span class="ar-stack">${composition(r).map(([k,,n])=>`<i style="height:${100*Math.max(n,0)/top}%;background:${colors[k]}"></i>`).join('')}</span>`:
    `<i class="ar-node" style="top:${y(r)}%"></i>`;
   return `<button type="button" class="ar-point ${live?'live':''}" data-ar-point="${i}" style="left:${x(i)}%;width:${100/points.length}%" aria-label="${esc(tooltip(r))}" ${asset(r)==null?'disabled':''}>
    ${asset(r)!=null?item:''}<span class="ar-tick">${live&&r.source==='live'?'<b>本月实时</b>':label}</span></button>`;
  }).join('');
  const legend=mix?`<div class="ar-legend">${composition(points.find(r=>r.groups)).map(([k,l])=>mark(k)+l).join(' ')} · 按正余额展示</div>`:'';
  return `${legend}<div class="ar-scroll" data-preserve-scroll><div class="ar-plot ${day?'daily':''}" style="min-width:${Math.max(175,points.length*(day?19:points.length>12?48:17))}px">${grid}${lines}${nodes}</div></div>
   <div class="ar-tooltip" aria-live="polite">${esc(tooltip(points.findLast(r=>asset(r)!=null)))}</div>`;
 }
 function trajectory(){
  return `<article class="panel"><div class="ar-head"><h2>资产轨迹</h2>
   <div class="ar-switch">${[['trend','月度趋势'],['daily','近 30 天日波动'],['mix','大类资产构成']].map(([v,l])=>btn('view',v,l,ui.view===v)).join('')}</div>
  </div>${plot()}</article>`;
 }

 function details(r){
  const line=(l,n,d)=>`<div><span>${esc(l)}</span><b>${amount(n)}</b>${d===undefined?'':`<span class="${profitClass(d)}">${signed(d)}</span>`}</div>`;
  const fallback='<small>暂无明细</small>';
  const section=(title,html)=>`<section><h3>${title}</h3>${html||fallback}</section>`;
  const accounts=r.accounts?.map(a=>line(a.name,a.end,a.delta)).join('');
  const groups=Object.entries(r.groups||{}).map(([key,v])=>{
   const before=r.opening_groups?.[key];
   return before||v?line(labels[key],v,before==null||v==null?null:v-before):'';
  }).join('');
  const equity=r.contributions?.slice(0,6).map(c=>line(c.name+(c.estimated?'（估）':''),c.amount)).join('');
  const dividends=r.dividends?.map(d=>line(d.name+' · '+d.date,d.amount)).join('');
  return `<div class="ar-drill"><div class="ar-head"><h3>${r.month} · ${r.date||'无估值'} ${r.archive_id?'已归档':''}</h3>
   <button type="button" class="text-button" data-ar-archive="${r.month}">查看月度快照与归档 →</button></div>
   <div class="ar-detail-grid">${section('账户余额 / 变化',accounts)}${section('大类资产 / 变化',groups)}
   ${section('权益主要贡献 · 不含分红',equity)}${section('已到账权益分红',dividends)}</div>${r.status==='aligned'?returnAttributionMarkup(r.return_attribution,true):''}</div>`;
 }
 function table(){
  const s=data.summary,rows=ui.reverse?[...data.months].reverse():data.months;
  const tags={aligned:'已对齐',baseline:'缺期初',in_progress:'进行中',missing:'无估值',incomplete:'待补估值'};
  const cell=(v,estimate=false)=>`<td class="${profitClass(v)}">${signed(v)}${estimate&&v!=null?badge:''}</td>`;
  const cells=r=>`<td>${amount(r.investable)}</td>${cell(r.investable_delta)}<td data-mask>${amount(r.salary_income)}</td>
    ${cell(r.equity_return,r.estimated)}${cell(r.fixed_cash_return,true)}
    <td>${signed(r.net_savings)}${r.implied_expense==null?'':`<small>${r.implied_expense<0?'含其他入账':'隐含开支约 '+short(r.implied_expense)}</small>`}</td>
    ${cell(r.provident_fund_delta)}<td class="${profitClass(r.monthly_return)}">${rate(r.monthly_return)}</td>`;
  const body=rows.map(r=>{
   const expanded=ui.detail===r.month;
   return `<tr class="ar-row ${r.status!=='aligned'?'ar-muted':''}" data-ar-month="${r.month}" data-live-key="${r.month}">
    <th scope="row"><button type="button" aria-expanded="${expanded}">${expanded?'▾':'▸'} ${r.month}</button></th>
    ${cells(r)}<td><span>${tags[r.status]}</span>${r.salary_income==null?'<small>未录工资</small>':''}</td></tr>
    ${expanded?`<tr><td class="ar-expand" colspan="10">${details(r)}</td></tr>`:''}`;
  }).join('');
  const aligned=data.months.filter(r=>r.status==='aligned');
  function footer(avg){
   const values={...s,estimated:aligned.some(r=>r.estimated),monthly_return:s.cumulative_return,investable:aligned.at(-1)?.investable};
   if(avg){
    for(const k of ['investable_delta','salary_income','equity_return','fixed_cash_return','net_savings','provident_fund_delta'])
     if(values[k]!=null)values[k]/=k==='salary_income'?s.salary_months:s.months;
    values.investable=s.months?aligned.reduce((v,r)=>v+r.investable,0)/s.months:null;
    values.monthly_return=s.rate_months?aligned.reduce((v,r)=>v+(r.monthly_return||0),0)/s.rate_months:null;
   }
   return `<tr><th scope="row">${avg?'月均':ui.period==='year'?'全年合计':'区间合计'}</th>${cells(values)}<td>${avg?'按有效月':s.months+' 个可比月'}</td></tr>`;
  }
  return `<article class="panel ar-table"><div class="ar-head"><div><h2>月度资产与收入总览</h2><small>人民币元 · 点击月份查看明细，工资按已录月份汇总，其余按可比月计算</small></div>
   <button type="button" class="button small" data-ar-sort>月份 ${ui.reverse?'↓ 倒序':'↑ 正序'}</button></div>
   <div class="table-wrap"><table><thead><tr>${['月份','月末可投资资产','环比变动','税后工资','股票 / 权益','现金 / 固收','净储蓄 / 隐含开支','公积金新增','月收益率','状态'].map(l=>`<th scope="col">${l}</th>`).join('')}</tr></thead>
   <tbody>${body||'<tr><td colspan="10" class="empty">所选月份尚未开始</td></tr>'}</tbody><tfoot>${footer(false)}${footer(true)}</tfoot></table></div></article>`;
 }

 function analysis(){
  const s=data.summary,scale=Math.max(.0001,...data.months.map(r=>Math.abs(r.monthly_return||0)));
  const bars=data.months.map(r=>{
   const v=r.monthly_return,h=66*Math.abs(v||0)/scale;
   return `<div class="ar-bar" title="${r.month} · ${rate(v)}">
    <b style="${v<0?'top':'bottom'}:calc(50% + ${h+3}px)" class="${profitClass(v)}">${rate(v)}</b>
    <i style="height:${h}px;${v<0?'top:50%;background:var(--loss)':'bottom:50%;background:var(--profit)'}"></i>
    <span>${data.months.length>12?r.month.slice(2):Number(r.month.slice(5))+'月'}</span></div>`;
  }).join('');
  const parts=[['equity','权益',s.equity_return],['fixed','固收理财',s.months?s.bank_wealth_return+s.bond_return:null],['cash','现金',s.cash_return]];
  const total=parts.reduce((v,[,,n])=>v+Math.abs(n||0),0);
  return `<div class="ar-analysis"><article class="panel"><h2>月度投资收益率</h2>
    <div class="ar-scroll" data-preserve-scroll><div class="ar-bars">${bars}</div></div></article>
   <article class="panel"><h2>资产收益贡献 ${badge}</h2>${strip(parts)}
   ${parts.map(([k,l,n])=>`<div class="ar-share"><span>${mark(k)}${l}</span><b class="${profitClass(n)}">${signed(n)}</b><span>${total?pct(Math.abs(n)/total):'—'}</span></div>`).join('')}
   <small>按收益绝对值计算占比，方向见金额</small></article></div>`;
 }
 function audit(){
  return `<details class="panel ar-audit"><summary>口径说明与历史校正记录</summary>
   <p>优先使用已归档快照，其次使用当月最后一份完整估值。日期见单月明细。未归档的本月仅展示最新金额，缺月不跨月推算。可比月净增和收益合计不含进行中的月份。</p>
   <p>可投资净资产为总净资产扣除公积金及其他受限资产。上方开关只影响净资产、增长拆解及轨迹。工资以归档税后实发为准，缺失时汇总备注明确为工资或薪资的收入。</p>
   <p>权益收益按人民币市值变化扣除买入、加回卖出，并计入到账分红。缺交易时以新增成本和期末汇率估计，减仓缺成交价时仅计两端共同份额的涨跌。无明细的部分只计已知分红，可能低估收益。早期仅有汇总余额时，以配置余额近似可投资资产，差额列为其他受限，无法区分时保留空值。其他资产的未识别损益会落入净储蓄。</p>
   <p>银行理财、债券、现金以期初与期末平均余额 × 参考年化 ÷ 12 估算。有明确到账利息时替换该类估算。净储蓄 = 可投资净资产变动 − 投资收益。隐含开支 = 税后工资 − 净储蓄，可能受其他入账影响。</p>
   <p>月收益率 = 投资收益 ÷（期初可投资净资产 + 净储蓄 ÷ 2）。分母非正时不计算。区间收益率按有效月份连乘（近似时间加权），简单回报率按累计收益除以可比月平均资本计算。</p>
   <h3>持仓基准校正记录（共 ${data.audit_details.length} 条）</h3>
   ${data.audit_details.map(e=>`<div class="mini-row"><span>${esc(e.date)} · ${esc(e.note)}</span><button class="text-button" data-check-ledger="${esc(e.id)}">${signed(e.base_flow)} →</button></div>`).join('')}</details>
   <details class="panel" id="ar-benchmark"><summary>同现金流基准对照</summary><div id="benchmark-content" data-live-retain></div></details>`;
 }
 function dividends(){
  const rows=data.dividend_summary||[],native=n=>Number.isFinite(n)?fmt(n):'—';
  return `<section class="panel"><h2>年度分红与预扣税</h2><p class="help">所选区间内的分红及利息，按原币汇总。缺回单时只计净到账，税费仅合计已核对部分。</p>
   ${rows.length?`<div class="table-wrap"><table><thead><tr><th>年份</th><th>账户</th><th>币种</th><th>税前</th><th>预扣税</th><th>费用</th><th>净到账</th></tr></thead><tbody>${rows.map(r=>`<tr><td>${esc(r.year)}</td><td>${esc(r.account)}${r.missing?`<small class="asset-code">${r.missing} 笔缺回单</small>`:''}</td><td>${esc(r.currency)}</td>${[r.gross,r.tax,r.fees,r.net].map(n=>`<td class="numeric" data-mask>${native(n)}</td>`).join('')}</tr>`).join('')}</tbody></table></div>`:'<p class="help">本期暂无到账记录。</p>'}</section>`;
 }
 function loadComparison(){
  const [start,end]=bounds();
  const year=start.slice(0,4);
  const last=new Date(Date.UTC(Number(end.slice(0,4)),Number(end.slice(5)),0)).toISOString().slice(0,10);
  const mode=start===year+'-01'&&end===year+'-12'?'year':'custom';
  if(reviewMode!==mode||reviewYear!==year||reviewStart!==start+'-01'||reviewEnd!==last)reviewArchive='';
  reviewYear=year;reviewMode=mode;reviewStart=start+'-01';reviewEnd=last;
  reviewsPage();
 }
 function draw(){
  updateViewHTML(root(),`<div class="ar">${controls()}${valuationMissing()?missingValuationMarkup():''}${status()}${cards()}${returnAttributionMarkup(data.summary.return_attribution,true)}${trajectory()}${table()}${analysis()}${dividends()}${audit()}</div>`);
 }
 async function load(){
  const [start,end]=bounds(),generation=++request,epoch=workspaceIdentityEpoch,revision=recordRevision;
  const current=()=>currentPage==='reviews'&&generation===request&&epoch===workspaceIdentityEpoch&&revision===recordRevision;
  if(!data||start!==data.start||end!==data.end){
   data=null;
   updateViewHTML(root(),`<div class="ar">${controls()}<p role="status">正在汇总月末估值…</p></div>`);
  }
  try{
   const result=await api('/api/review/panorama?'+new URLSearchParams({start,end}));
   if(!current())return;
   if(result.start!==start||result.end!==end)throw Error('返回的复盘区间不一致');
   data=result;draw();
   if($('#ar-benchmark').open)loadComparison();
  }catch(error){
   if(current())updateViewHTML(root(),`<div class="ar">${controls()}<p role="status">${esc(error.message)} <button class="button small" data-ar-retry>重新读取</button></p></div>`);
  }
 }
 function settings(){
  const dialog=document.createElement('dialog');
  dialog.className='modal ar-settings';dialog.setAttribute('aria-label','估算年化设置');
  dialog.innerHTML=`<form><div class="modal-head"><h2>估算年化设置</h2><button type="button" class="icon-button close" aria-label="关闭">×</button></div>
   <p class="help">参考年化用于所有月份，修改后重新估算，原有余额和快照保持不变。</p>
   ${Object.entries(yields).map(([k,l])=>`<label>${l}（%）<input name="${k}" type="number" step="0.01" min="0" max="100" required value="${data.rates[k]}"></label>`).join('')}
   <div role="alert" class="form-error"></div><div class="modal-actions"><button type="button" class="button close">取消</button><button type="submit" class="button primary">保存并重算</button></div></form>`;
  dialog.addEventListener('close',()=>dialog.remove(),{once:true});
  dialog.querySelector('form').onsubmit=async e=>{
   e.preventDefault();
   const form=e.currentTarget,save=form.querySelector('[type=submit]');
   if(save.disabled)return;
   const release=busyControl(save);
   try{
    const rates=Object.fromEntries(new FormData(form));
    await api('/api/settings',rates);
    dialog.close();toast('估算年化设置已保存');
    if(currentPage==='reviews')await load();
   }catch(error){form.querySelector('.form-error').textContent=error.message;toast(error.message,'error');}
   finally{release();}
  };
  document.body.append(dialog);dialog.showModal();
 }
 document.addEventListener('toggle',event=>{
  if(event.target.id==='ar-benchmark'&&event.target.open)loadComparison();
 },true);
 document.addEventListener('change',e=>{
  if(e.target.id==='ar-year'){
   ui.year=e.target.value;
   if(['last','custom'].includes(ui.period))ui.period='year';
   ui.detail='';load();
  }
  if(e.target.id==='ar-pf'){ui.pf=e.target.checked;if(data)draw();}
 });
 document.addEventListener('submit',e=>{
  if(e.target.id!=='ar-custom')return;
  e.preventDefault();
  const {start,end}=Object.fromEntries(new FormData(e.target));
  if(end<start)return toast('结束月份应不早于起始月份');
  ui.start=start;ui.end=end;ui.detail='';withBusyButton(e.submitter||$('button',e.target),load);
 });
 function hover(e){
  const point=e.target.closest('[data-ar-point]');
  if(!point||!data)return;
  const row=(ui.view==='daily'?data.daily:data.months)[Number(point.dataset.arPoint)];
  $('.ar-tooltip',root()).textContent=tooltip(row);
 }
 for(const event of ['pointerover','focusin'])document.addEventListener(event,hover);
 document.addEventListener('click',e=>{
  if(currentPage!=='reviews')return;
  const b=e.target.closest('button'),d=b?.dataset||{};
  if(d.arRetry!=null)return withBusyButton(b,load);
  if(d.arPeriod){
   if(d.arPeriod==='custom'&&!ui.start){[ui.start,ui.end]=bounds();ui.end=[ui.end,dateToday().slice(0,7)].sort()[0];if(ui.start>ui.end)ui.start=ui.end;}
   ui.period=d.arPeriod;ui.detail='';return withBusyButton(b,load);
  }
  if(!data)return;
  if(d.arSettings!=null)return settings();
  if(d.arPoint!=null)return hover(e);
  if(d.arArchive){
   selectedMonth=d.arArchive;selectedArchive=data.months.find(r=>r.month===selectedMonth)?.archive_id||'';
   return changePage('monthly',{focus:true});
  }
  const row=e.target.closest('[data-ar-month]');
  if(row)ui.detail=ui.detail===row.dataset.arMonth?'':row.dataset.arMonth;
  else if(d.arSort!=null)ui.reverse=!ui.reverse;
  else if(d.arView)ui.view=d.arView;
  else return;
  draw();
  if(row&&ui.detail){
   const drill=$('.ar-drill',root()),wrap=drill.closest('.table-wrap');
   wrap.scrollTop+=drill.getBoundingClientRect().top-wrap.getBoundingClientRect().top-54;
   const top=drill.getBoundingClientRect().top;
   if(top<100||top>innerHeight*.55)window.scrollBy(0,top-150);
  }
 });
 window.addEventListener('workspace:clear-private',()=>{request++;data=null;ui=initial();});
 return load;
})();
