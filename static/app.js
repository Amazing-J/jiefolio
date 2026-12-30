'use strict';
let state, currentPage = 'overview', lastFetch = 0, csvText = '', filters = {query:'',category:'',account:'',status:'',sort:'value'};
let recordRevision=0, navigationRevision=0;
let workspaceIdentityEpoch=0,workspaceViewerId=null,workspaceSuspended=false;
let workspaceDefaultEntry=!location.hash;
const $ = (s, root=document) => root.querySelector(s);
const $$ = (s, root=document) => [...root.querySelectorAll(s)];
const esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const fmt = (n, digits=2) => Number(n).toLocaleString('zh-CN',{minimumFractionDigits:digits,maximumFractionDigits:digits});
const money = (n, row) => {
  if(Number.isFinite(n))return `¥${fmt(n)}`;
  if(row?.missing_fx)return '待补汇率';
  return row?.missing_price?'待估值':'—';
};
const wan = n => !Number.isFinite(n)?'—':`<span data-cny="${n}">${fmt(n/10000)}<span class="unit">万元</span></span>`;
const pct = n => !Number.isFinite(n)?'—':`${fmt(n*100,1)}%`;
// A display-only projection. Keep source strings in weak references so
// live updates, tooltips and cached views can be restored without re-rendering
// forms, issuing requests or persisting any amount in localStorage.
const privacy=(()=>{
 const key='jiefolio_privacy_mode',modes=['normal','masked','unit100'],labels=['正常','隐私打码','100份归一化'];
 const button=$('#privacy-toggle'),sources=new WeakMap();
 let mode='normal';
 const skip='input,textarea,select,option,script,style,[contenteditable]:not([contenteditable="false"])';
 const mask='••••';
 const display=(amount,force=false)=>{
  const base=state?.exposure_allocation?.total-(state?.steward?.liabilities||0);
  return mode==='unit100'&&!force&&base>0&&state?.valuation_complete!==false&&Number.isFinite(amount)
   ?fmt(amount/base*100)+' 份':mask;
 };
 function project(text,el,attribute){
  if(mode==='normal'||!text)return text;
  const force=!!el.closest('[data-mask],.payroll-box,.holding-price,.stock-compact-price strong,.holding-original,.watch-target strong,#product-content .product-metrics>div:first-child,#product-content .table-wrap td.numeric:nth-child(n+3)');
  if(!attribute){
   if(el.hasAttribute('data-cny')&&/\d/.test(text))return display(Number(el.dataset.cny),force);
   if(el.parentElement?.hasAttribute('data-cny')&&/^(¥|万|万元)$/.test(text.trim()))return '';
   if(el.matches('.ar-grid span')&&/\d/.test(text))return display(parseFloat(text.replaceAll(',',''))*(text.includes('万')?10000:1));
   if(force&&/\d/.test(text)&&!text.includes('%')&&
       /^[+−—\-约\s\d.,/¥万]+(?:\s*(?:CNY|USD|HKD))?$/.test(text))return mask;
  }
  // Formatted currency also occurs in prose returned by the steward,
  // accessible chart labels and native SVG titles.
  return text.replace(/[+−-]?¥-?[\d,]+(?:\.\d+)?|[+−-]?[\d,]+(?:\.\d+)?\s*(?:万元?|元|USD\b|HKD\b|CNY\b)/g,token=>{
   if(/USD|HKD/.test(token)||(/CNY/.test(token)&&el.closest('#product-content')))return mask;
   const number=Number(token.replace(/[^\d.−-]/g,'').replace('−','-'));
   return display(number*(token.includes('万')?10000:1),force);
  });
 }
 function apply(node,attribute=''){
  const el=attribute?node:node.parentElement;
  if(!el||el.closest(skip)||el.isContentEditable)return;
  const current=attribute?el.getAttribute(attribute):node.nodeValue;
  if(current==null)return;
  const entries=sources.get(node),saved=entries?.get(attribute);
  const raw=saved?.shown===current?saved.raw:current;
  const shown=project(raw,el,attribute);
  if(shown===raw)entries?.delete(attribute);
  else{
   if(!entries)sources.set(node,new Map());
   sources.get(node).set(attribute,{raw,shown});
  }
  if(shown===current)return;
  if(attribute)el.setAttribute(attribute,shown);else node.nodeValue=shown;
 }
 function walk(root){
  if(!root.isConnected)return;
  const walker=document.createTreeWalker(root,NodeFilter.SHOW_ELEMENT|NodeFilter.SHOW_TEXT);
  do{
   const n=walker.currentNode;
   if(n.nodeType===Node.TEXT_NODE)apply(n);
   else for(const a of ['aria-label','title'])if(n.hasAttribute(a))apply(n,a);
  }while(walker.nextNode());
 }
 const observer=new MutationObserver(records=>{
  for(const r of records){
   if(r.type==='childList')r.addedNodes.forEach(walk);
   else if(r.type==='characterData')apply(r.target);
   else if(r.attributeName==='data-cny')walk(r.target);
   else apply(r.target,r.attributeName);
  }
 });
 function set(value){
  observer.disconnect();
  mode=modes.includes(value)?value:'normal';
  const i=modes.indexOf(mode);
  document.documentElement.dataset.privacy=mode;
  button.textContent=['正常','打码','100份'][i];
  button.title='隐私模式 · '+labels[i]+'，切换到'+labels[(i+1)%3]+' (Shift+P)';
  button.setAttribute('aria-label',button.title);
  walk(document.body);
  window.dispatchEvent(new Event('workspace:privacy-changed'));
  if(mode!=='normal')observer.observe(document.body,{subtree:true,childList:true,characterData:true,attributeFilter:['title','aria-label','data-cny']});
 }
 function cycle(){
  set('masked');
  document.body.hidden=true;
  location.replace('/privacy?mode=masked'+location.hash);
 }
 button.addEventListener('click',cycle);
 document.addEventListener('keydown',e=>{
  if(!e.shiftKey||e.key.toLowerCase()!=='p'||e.ctrlKey||e.altKey||e.metaKey||e.repeat||e.isComposing||
     e.target.closest?.(skip)||e.target.isContentEditable)return;
  e.preventDefault();cycle();
 });
 window.addEventListener('storage',e=>{if(e.key===key)set(e.newValue);});
 try{localStorage.removeItem(key);}catch{}
 set(mode);
 return {refresh(){if(mode==='unit100')walk(document.body);},get mode(){return mode;}};
})();
const cashflowMask=kind=>['income','expense'].includes(kind)?' data-mask':'';
const profitClass=v=>v==null||!Number.isFinite(Number(v))||Number(v)===0?'neutral':Number(v)>0?'positive pnl-positive':'negative pnl-negative';
function assetAvatar(p){const i=p.identity||{},src=i.logo||'/logos/generic-fund.svg';return `<span class="asset-avatar" title="${esc([i.brand_name,i.logo_role].filter(Boolean).join(' · '))}"><img src="${esc(src)}" width="34" height="34" alt="${esc(i.brand_name||'产品类型')}" loading="lazy" decoding="async" data-logo-fallback="${esc(i.fallback||'/logos/generic-fund.svg')}"></span>`;}
document.addEventListener('error',e=>{const i=e.target;if(i.matches?.('img[data-logo-fallback]')&&i.getAttribute('src')!==i.dataset.logoFallback)i.src=i.dataset.logoFallback;},true);
const signMoney = n => !Number.isFinite(n)?'—':`${n>0?'+':''}${money(n)}`;
const colors = {cash:'#9fb6a1',money_market:'#c5d0ad',short_bond:'#b89960',bond:'#ddc99d',equity:'#2a5a49',wealth:'#74918c',multi_asset:'#7f91b1',other:'#bbc2c4',restricted:'#98a0b1',liability:'#b8705b'};
const kindNames = {income:'收入 / 入金',expense:'支出 / 出金',transfer:'内部转账',buy:'买入',sell:'卖出',dividend:'现金分红 / 利息',fee:'投资费用',adjustment:'持仓基准校正'};
const pageTitles = {glance:'速览',overview:'总览',holdings:'持仓',products:'投资榜单',allocation:'配置与风控',ledger:'收支记录',monthly:'年度与月度复盘',reviews:'年度与月度复盘',collection:'月末',data:'数据状态',connections:'连接与数据状态'};
const dateToday = () => state?.as_of?.slice(0,10) || new Intl.DateTimeFormat('en-CA',{timeZone:'Asia/Shanghai'}).format(new Date());
const submittedBodies=new WeakMap();
function identifySubmission(form,data){
 const body=JSON.stringify(data);
 if(submittedBodies.has(form)&&submittedBodies.get(form)!==body)form.dataset.requestId=newRequestId();
 submittedBodies.set(form,body);
 return form.dataset.requestId;
}
function newRequestId(){
 return crypto.randomUUID?.()||Array.from(crypto.getRandomValues(new Uint8Array(16)),b=>b.toString(16).padStart(2,'0')).join('');
}
const field = (form,key) => form.elements.namedItem(key);

// The cookie can change in a different tab. Bind every read and write to
// the viewer whose ledger is being shown, including non-JSON responses.
const workspaceRequests=new AbortController();
let workspaceCheck=null;
const downloads=new Set();
function releaseDownload(url){
 if(downloads.delete(url))URL.revokeObjectURL(url);
}
function viewerChanged(){
 if(workspaceRequests.signal.aborted)return;
 clearWorkspacePrivateState();
 const box=$('#workspace-session-status');
 box.setAttribute('role','alert');
 box.textContent='登录身份已切换，已关闭原账本。正在重新加载，请核对身份和记录后再操作。';
 setTimeout(()=>location.reload(),1600);
}
function checkWorkspaceEpoch(epoch){
 if(epoch!==workspaceIdentityEpoch||workspaceRequests.signal.aborted)throw Error('登录状态已变化，请重新进入');
}
async function workspaceRequest(path,body,binary=false){
 const url=new URL(path,location.origin);
 if(url.origin!==location.origin||!url.pathname.startsWith('/api/'))throw Error('无效的账本请求');
 const epoch=workspaceIdentityEpoch;
 checkWorkspaceEpoch(epoch);
 const status=body===undefined&&url.pathname==='/api/auth/status';
 const bootstrap=body===undefined&&url.pathname==='/api/state'&&!state;
 if(!status&&!bootstrap&&(!state||workspaceSuspended))throw Error('正在确认登录状态，请稍后再操作');
 const headers={'Content-Type':'application/json','X-JieFolio-App':'1'};
 if(workspaceViewerId)headers['X-JieFolio-Viewer']=workspaceViewerId;
 let response,data;
 try{
  response=await fetch(url.href,{method:body===undefined?'GET':'POST',mode:'same-origin',redirect:'error',
   cache:'no-store',signal:workspaceRequests.signal,headers,...(body===undefined?{}:{body:JSON.stringify(body)})});
  checkWorkspaceEpoch(epoch);
  data=await (binary&&response.ok?response.blob():response.json());
 }catch{
  checkWorkspaceEpoch(epoch);
  if(!response)throw Error('暂时无法连接，请检查网络后重试');
  if(response.status!==401)throw Error(`服务暂时无法响应 (${response.status})，请稍后重试`);
 }
 checkWorkspaceEpoch(epoch);
 if(response.status===401&&(!data||data.login_required||!url.pathname.startsWith('/api/auth/'))){
  clearWorkspacePrivateState();location.replace('/login');throw Error('登录已过期，请重新登录');
 }
 if(!response.ok){
  if(response.status===409&&data?.code==='viewer_changed')viewerChanged();
  const message=data?.code==='request_conflict'?'此操作与上次提交不一致，请先核对已保存记录。':data?.error||`请求失败 (${response.status})`;
  throw Object.assign(Error(message),{code:data?.code,status:response.status});
 }
 if(!status&&workspaceCheck)await workspaceCheck;
 checkWorkspaceEpoch(epoch);
 return binary?{blob:data,headers:response.headers}:data;
}
async function api(path, body) {
  const epoch=workspaceIdentityEpoch;
  const data=await workspaceRequest(path,body);
  checkWorkspaceEpoch(epoch);
  if((path==='/api/connections/snaptrade/sync'&&data.committed)||(body!==undefined&&/^\/api\/(?:positions|accounts|ledger|settings|connections\/(?:apply|unlink|sources)|allocation\/recommendation\/apply|import\/commit|snapshot|watchlist|dividends?|collection|monthly|(?:fund|dividend)-discovery\/watch)(?:\/|$)/.test(path))){
    recordRevision++;
    window.dispatchEvent(new Event('workspace:records-changed'));
  }
  return data;
}
let workspaceEntered=false;
function toast(message,type='info'){
 if(!message||workspaceRequests.signal.aborted)return;
 // Native modal dialogs sit above every normal stacking context.
 const dialog=document.activeElement?.closest('dialog.modal[open]')||$$('dialog.modal[open]').at(-1);
 let stack=dialog?$('.dialog-toasts',dialog):$('#toast');
 if(!stack){
  stack=document.createElement('div');stack.className='dialog-toasts';
  stack.setAttribute('role','status');stack.setAttribute('aria-live','polite');
  dialog.append(stack);
 }
 const item=document.createElement('div');
 item.className='toast-item';item.dataset.type=type;item.textContent=message;
 if(stack.lastElementChild?.textContent===item.textContent)stack.lastElementChild.remove();
 stack.append(item);
 while(stack.childElementCount>3)stack.firstElementChild.remove();
 setTimeout(()=>item.remove(),4200);
}

// The mobile title may wrap on longer routes or with larger system fonts.
new ResizeObserver(([entry])=>{
 const height=entry.target.offsetHeight;
 document.documentElement.style.setProperty('--view-offset',height+10+'px');
}).observe($('.topbar'));
const motion=()=>matchMedia('(prefers-reduced-motion: reduce)').matches?'instant':'smooth';
function revealCard(card,focusTarget){
 if(!card)return;
 focusTarget?.focus({preventScroll:true});
 card.scrollIntoView({behavior:motion(),block:'start'});
 if(motion()==='smooth')card.animate([{boxShadow:'0 0 0 3px #427ac280'},{boxShadow:'0 0 0 3px transparent'}],{duration:1700});
}
const dirtyDialogs=new WeakSet();
for(const name of ['input','change'])document.addEventListener(name,e=>{
 const dialog=e.target.closest('dialog.modal[open]');
 if(dialog)dirtyDialogs.add(dialog);
});
document.addEventListener('close',e=>{
 if(!e.target.matches('dialog.modal'))return;
 dirtyDialogs.delete(e.target);$('.dialog-toasts',e.target)?.remove();
},true);
document.addEventListener('toggle',e=>{
 const d=e.target;
 if(!d.matches('dialog.modal[open]')||!d.contains(document.activeElement)||!document.activeElement.matches('.close'))return;
 const first=$$('input:not([type=hidden]),select,textarea',d).find(el=>!el.disabled&&el.getClientRects().length);
 const fallback=$$('summary,button:not(.close)',d).find(el=>!el.disabled&&el.getClientRects().length);
 (first||fallback)?.focus({preventScroll:true});
},true);
function outsideDialog(event){
 const d=event.target;
 if(!d.matches?.('dialog.modal[open]'))return;
 const r=d.getBoundingClientRect();
 if(event.clientX<r.left||event.clientX>r.right||event.clientY<r.top||event.clientY>r.bottom)return d;
}
let backdropStart;
document.addEventListener('pointerdown',e=>{backdropStart=outsideDialog(e);});
document.addEventListener('click',e=>{
 const d=outsideDialog(e);
 if(d&&d===backdropStart&&!dirtyDialogs.has(d)&&!$('[aria-busy=true],#admin-invite-result:not([hidden])',d))d.close();
 backdropStart=null;
});
// Start the read as soon as the core script runs, while the remaining views load.
// A handled result avoids an unhandled rejection if authentication navigates away.
$('#personal-account-button').disabled=true;
let firstStateRead=api('/api/state').then(value=>({value}),error=>({error}));
function readWorkspaceState(){
 if(!firstStateRead)return api('/api/state');
 const request=firstStateRead;firstStateRead=null;
 return request.then(result=>{if(result.error)throw result.error;return result.value;});
}
function clearWorkspacePrivateState(){
 stopWorkspaceTimer();
 workspaceRequests.abort();
 downloads.forEach(releaseDownload);
 positionResolveSequence++;positionSearchSequence++;positionResolution=positionCostIdentity=positionAmountHint=null;positionSearchItems=[];
 $('#asset-journey')?.replaceChildren();
 $$('input,textarea,select').forEach(el=>{el.value='';if(el.type==='checkbox'||el.type==='radio')el.checked=false;});
 $$('form').forEach(form=>submittedBodies.delete(form));
 $$('#personal-account-button,#add-button,#sync-button').forEach(button=>button.disabled=true);
 document.documentElement.classList.add('session-checking');
 recordRevision++;navigationRevision++;renderSequence++;refreshInFlight=null;firstStateRead=null;
 $('#fatal').replaceChildren();$('#toast').replaceChildren();$$('.dialog-toasts').forEach(el=>el.remove());
 workspaceIdentityEpoch++;workspaceViewerId=null;workspaceSuspended=true;workspaceWarmStarted=false;state=null;csvText='';
 window.dispatchEvent(new Event('workspace:clear-private'));
 $$('.page').forEach(page=>page.replaceChildren());
 $$('dialog').forEach(dialog=>{if(dialog.open)dialog.close();dialog.replaceChildren();});
}
function workspaceLoadingMarkup(page=currentPage,failed=false){
 return `<div class="workspace-loading${failed?' workspace-load-error':''}" role="${failed?'alert':'status'}" data-workspace-loading><div><span class="workspace-loading-kicker">${esc(pageTitles[page]||'账本')}</span><h2>${failed?'暂未读到账本':'正在读取已保存的账本'}</h2><p>${failed?'请检查连接后重试，尚未读取的数据不会显示为零。':'正在准备页面内容，已有记录和数据日期会按原值显示。'}</p>${failed?'<button type="button" class="button" data-workspace-retry>重新读取</button>':''}</div><div class="workspace-loading-cards" aria-hidden="true"><i></i><i></i><i></i></div><div class="workspace-loading-lines" aria-hidden="true"><i></i><i></i><i></i></div></div>`;
}
function showWorkspaceLoading(failed=false){
 const root=$('#page-'+currentPage);if(!root||state)return;
 root.setAttribute('aria-busy',failed?'false':'true');
 updateViewHTML(root,workspaceLoadingMarkup(currentPage,failed));
}
let workspaceWarmStarted=false;
function warmWorkspaceViews(){
 if(workspaceWarmStarted||!state)return;workspaceWarmStarted=true;
 const epoch=workspaceIdentityEpoch;
 const warm=()=>{if(epoch!==workspaceIdentityEpoch||!state||workspaceSuspended)return;
  const jobs=[()=>typeof prefetchProductWorkspace==='function'&&prefetchProductWorkspace(),()=>typeof prefetchMonthlyPage==='function'&&prefetchMonthlyPage()];
  jobs.forEach(job=>{try{Promise.resolve(job()).catch(()=>{});}catch{}});
 };
 if('requestIdleCallback' in window)requestIdleCallback(warm,{timeout:1200});else setTimeout(warm,0);
}
function prefetchWorkspacePage(page){
 if(!state||workspaceSuspended)return;
 const functions={products:'prefetchProductWorkspace',monthly:'prefetchMonthlyPage',collection:'prefetchCollectionPage',connections:'prefetchConnectionsPage'};
 const fn=window[functions[page]];if(typeof fn==='function')Promise.resolve(fn()).catch(()=>{});
}
for(const event of ['pointerover','focusin','pointerdown'])document.addEventListener(event,e=>{const link=e.target.closest?.('[data-page],[data-go]');if(link)prefetchWorkspacePage(link.dataset.page||link.dataset.go);},{passive:true});
let refreshInFlight=null,refreshRevision=-1;
let workspaceTimer=null,syncPollFailures=0;
const syncPollPaused=()=>syncPollFailures>=5;
function stopWorkspaceTimer(){
 clearInterval(workspaceTimer);workspaceTimer=null;
}
function showReadFailure(error,committed=false){
 const box=$('#fatal');box.hidden=false;box.setAttribute('role','alert');
 box.textContent=(committed?'已保存，列表未刷新。':'无法连接资产服务。')+error.message+' ';
 if(state)box.insertAdjacentHTML('beforeend','<button type="button" class="button" data-workspace-retry>重新读取</button>');
}
async function finishWrite(result,label){
 const identity=workspaceIdentityEpoch;
 const ok=await refresh({committed:true});
 if(identity!==workspaceIdentityEpoch)return;
 const pending=result?.snapshot_status==='pending';
 const warning=pending?(result?.warning||'快照待补。')+' 请勿重复提交。':result?.warning;
 toast([label,warning,ok===false?'列表尚未刷新，请重新读取。':''].filter(Boolean).join(' '));
 if(warning){
  const box=$('#fatal');box.hidden=false;box.setAttribute('role','status');
  if(ok!==false)box.replaceChildren();
  box.prepend(document.createTextNode(label+'。'+warning+' '));
 }
}
function refresh({background=false,committed=false,syncPoll=false}={}){
 // Merge only reads that started after the same set of committed writes.
 const revision=recordRevision,epoch=workspaceIdentityEpoch,page=currentPage;
 if(refreshInFlight&&revision===refreshRevision)return refreshInFlight;
 refreshRevision=revision;
 const current=()=>epoch===workspaceIdentityEpoch&&revision===recordRevision;
 const request=(async()=>{
  try{
   const next=await readWorkspaceState();
   if(!current())return;
   if(state&&(next.viewer_id??null)!==workspaceViewerId){viewerChanged();return;}
   if(typeof next.viewer_id==='string'&&next.viewer_id)workspaceViewerId=next.viewer_id;
   if(state&&(valuationMissing(next)||next.missing_fx?.length||planBasis(state)!==planBasis(next))){
    invalidatePlan();window.dispatchEvent(new Event('workspace:simulation-invalid'));
   }
   const wasRunning=state&&syncInProgress();
   const hadJob=state?.sync?.running||state?.asset_update_summary?.running;
   state=next;$('#demo-banner').hidden=!state.demo;document.documentElement.dataset.demo=state.demo?'true':'false';if(!pendingControls.has($('#personal-account-button')))$('#personal-account-button').disabled=false;lastFetch=Date.now();$('#fatal').hidden=true;$('#fatal').replaceChildren();
   syncPollFailures=0;
   workspaceTimer??=setInterval(pollWorkspace,3000);
   const settled=wasRunning&&!syncInProgress();
   if(settled){
    // A status-only change can downgrade a simulation to a draft. Its
    // basis was already compared above. Actual jobs still invalidate it.
    window.dispatchEvent(new CustomEvent('workspace:records-changed',{detail:{statusOnly:!hadJob}}));
    toast(homeUpdateStatus(state.asset_update_summary||{}).warning?'更新已结束，请核对各来源状态':'资产更新已完成');
   }
   renderSyncHeader();
   // Polls normally skip pages with editable drafts. A completed job also
   // changes the link outcome. The connection patch preserves dirty forms.
   if(syncPoll&&settled&&currentPage==='connections'&&!workspaceSuspended)void connectionsPage(true);
   if(syncPoll&&['allocation','monthly','reviews','collection','connections'].includes(currentPage))return true;
   // Background reads can skip the full render while a form is focused.
   updatePlanQuality();
   if(workspaceSuspended)return;
   if(!workspaceEntered){
    workspaceEntered=true;
    if(workspaceDefaultEntry&&['glance','overview'].includes(currentPage)&&state.collection_status?.onboarding&&!state.accounts.length&&!state.positions.length)changePage('collection',{initial:true});
   }
   // A request finishing while the user navigates or starts typing must not redraw their form.
   if(background&&(page!==currentPage||document.activeElement?.matches('input,select,textarea,[contenteditable=true]')||$$('dialog[open]').length))return;
   renderPage();privacy.refresh();if(currentPage!=='glance')warmWorkspaceViews();return true;
  }catch(error){
   if(!current())return;
   if(syncPoll){
    syncPollFailures++;
    if(syncPollPaused()){
     stopWorkspaceTimer();
     renderSyncHeader();
     error=new Error('自动检查已暂停。');
    }
   }
   showReadFailure(error,committed);showWorkspaceLoading(true);return false;
  }
 })().finally(()=>{if(refreshInFlight===request)refreshInFlight=null;});
 refreshInFlight=request;return request;
}

function changePage(page,{initial=false,focus=false}={}) {
  if(!initial)workspaceDefaultEntry=false;
  const previousPage=currentPage;
  const knownPage=Object.hasOwn(pageTitles,page);
  currentPage=knownPage?page:'overview';
  if(previousPage!==currentPage){
    navigationRevision++;
    window.dispatchEvent(new Event('workspace:navigate'));
  }
  const hash='#'+currentPage;
  if(location.hash!==hash){
    if(initial||!knownPage)history.replaceState(history.state,'',hash);
    else location.hash=hash;
  }
  const title=$('#page-title');
  title.textContent=pageTitles[currentPage];document.body.classList.toggle('home-mode',['overview','glance'].includes(currentPage));
  // Render synchronous views before revealing their previously empty container.
  if(state)renderPage();else showWorkspaceLoading();
  $$('.page').forEach(p=>p.hidden=p.id!==`page-${currentPage}`);
  $$('[data-page]').forEach(button=>{
    const active=button.dataset.page===({monthly:'reviews',glance:'overview',data:'connections'}[currentPage]||currentPage);
    button.classList.toggle('active',active);
    if(active)button.setAttribute('aria-current','page');
    else button.removeAttribute('aria-current');
  });
  $('#review-links').hidden=!['monthly','reviews'].includes(currentPage);
  for(const link of $$('#review-links button'))link.setAttribute('aria-current',link.dataset.go===currentPage?'page':'false');
  if(!initial&&previousPage!==currentPage){
    if(focus)title.focus({preventScroll:true});
    window.scrollTo({top:0,left:0,behavior:focus?motion():'instant'});
    for(const wrap of $$('#page-'+currentPage+' .table-wrap'))wrap.scrollTo({top:0,left:0,behavior:'instant'});
  }
}
function productName(p,full=false){
 const name=full?p.identity?.full_name:p.identity?.display_name;
 return name||String(p.name||'').replace(/（2款，按总金额统计）/g,'').replace(/底层待穿透|待穿透|待确认份额|份额待确认|在途(?:状态)?|待拆分/g,'').replace(/[（(【\[]\s*[）)】\]]/g,'').replace(/^[\s·—-]+|[\s·—-]+$/g,'');
}
function badge(p) {
  const types={unpriced:['待估值','amber'],amount:['按金额统计',''],pending:['待拆分','amber'],manual:['手工估值',''],broker:['账户自动同步',''],error:['更新失败','red'],stale:['数据较旧','amber'],ok:['已获取','']};
  const [text,cls]=types[p.missing_price?'unpriced':p.sync_error?'error':p.quote_status]||types.manual;
  return `<span class="pill ${cls} ${cls==='red'?'status-error':cls==='amber'?'status-warning':'status-ok'}" title="${esc(p.sync_error||p.quote_source)}">${text}</span>`;
}
function donut(categories,total,center='可配置资产',labels=state.classifications,palette=colors) {
  let offset=0;
  const items=Object.entries(categories).filter(([,v])=>v>0).sort((a,b)=>b[1]-a[1]);
  const shareText=v=>v/total>0&&v/total<.001?'<0.1%':pct(v/Math.max(total,1));
  const data=(key,value)=>`data-chart-key="${esc(key)}" data-chart-name="${esc(labels[key]||key)}" data-chart-value="${value}" data-chart-share="${esc(shareText(value))}"`;
  const circles=items.map(([key,value])=>{
    const share=total>0?value/total*100:0,label=`${labels[key]||key}，${money(value)}，占比${shareText(value)}`;
    const result=`<circle class="donut-segment" ${data(key,value)} tabindex="0" role="img" aria-label="${esc(label)}" cx="100" cy="100" r="76" fill="none" stroke="${palette[key]||'#526070'}" stroke-width="23" pathLength="100" stroke-dasharray="${share} ${100-share}" stroke-dashoffset="${-offset}"><title>${esc(label)}</title></circle>`;
    offset+=share;return result;
  }).join('');
  return `<div class="allocation-body interactive-allocation"><div class="donut"><svg viewBox="0 0 200 200" role="group" aria-label="资产配置占比，点按、悬停或键盘聚焦查看详情"><circle cx="100" cy="100" r="76" fill="none" stroke="#f0f3ec" stroke-width="23"/>${circles}</svg><div class="donut-center"><strong data-cny="${esc(total)}">${fmt(total/10000)}<small> 万</small></strong>${center}</div></div><div class="legend">${items.map(([k,v])=>`<div class="legend-row" ${data(k,v)} tabindex="0" aria-label="${esc(labels[k]||k)}，${esc(money(v))}，${esc(shareText(v))}"><span class="swatch" style="background:${palette[k]||'#526070'}"></span><span>${esc(labels[k]||k)}</span><strong>${esc(shareText(v))}</strong></div>`).join('')}</div><div class="chart-tooltip" role="tooltip" hidden></div></div>`;
}
function showAllocationDetail(target,event){
  const chart=target.closest('.interactive-allocation');if(!chart)return;
  const key=target.dataset.chartKey,tip=$('.chart-tooltip',chart);
  $$('[data-chart-key]',chart).forEach(el=>el.classList.toggle('chart-active',el.dataset.chartKey===key));
  chart.classList.add('chart-engaged');
  tip.innerHTML=`<strong>${esc(target.dataset.chartName)}</strong><span>金额（人民币） <b>${money(Number(target.dataset.chartValue))}</b></span><span>占总资产 <b>${esc(target.dataset.chartShare)}</b></span>`;tip.hidden=false;
  const r=target.getBoundingClientRect(),x=event?.clientX??r.left+r.width/2,y=event?.clientY??r.top;
  const width=tip.offsetWidth,height=tip.offsetHeight;
  tip.style.left=Math.max(8,Math.min(x+16,window.innerWidth-width-8))+'px';
  tip.style.top=Math.max(8,Math.min(y+16,window.innerHeight-height-8))+'px';
}
function hideAllocationDetail(chart){
 if(!chart)return;delete chart.dataset.touchPinned;chart.classList.remove('chart-engaged');$$('.chart-active',chart).forEach(el=>el.classList.remove('chart-active'));$('.chart-tooltip',chart).hidden=true;
}
document.addEventListener('pointerover',e=>{const t=e.target.closest?.('[data-chart-key]');if(t)showAllocationDetail(t,e);});
document.addEventListener('pointermove',e=>{const t=e.target.closest?.('[data-chart-key]');if(t)showAllocationDetail(t,e);});
document.addEventListener('pointerout',e=>{const t=e.target.closest?.('[data-chart-key]');if(e.pointerType!=='touch'&&t&&!t.contains(e.relatedTarget))hideAllocationDetail(t.closest('.interactive-allocation'));});
document.addEventListener('focusin',e=>{const t=e.target.closest?.('[data-chart-key]');if(t)showAllocationDetail(t);});
document.addEventListener('focusout',e=>{const t=e.target.closest?.('[data-chart-key]');if(t&&!t.closest('.interactive-allocation').dataset.touchPinned)hideAllocationDetail(t.closest('.interactive-allocation'));});
document.addEventListener('keydown',e=>{if(e.key==='Escape')$$('.interactive-allocation').forEach(hideAllocationDetail);});

function lineChart(items,label='净资产估值记录') {
  if(!items.length)return '<div class="empty">暂无真实估值记录。</div>';
  const values=items.map(x=>x.total),min=Math.min(...values),max=Math.max(...values),pad=Math.max((max-min)*.2,Math.abs(max)*.002,1),lo=min-pad,hi=max+pad;
  const stamp=d=>new Date(d+'T00:00:00Z').getTime(),start=stamp(items[0].date),end=stamp(items.at(-1).date);
  const coords=items.map(x=>[items.length===1?300:55+(stamp(x.date)-start)/Math.max(end-start,1)*450,160-(x.total-lo)/(hi-lo)*130]);
  return `<div class="interactive-line-chart"><svg class="trend" viewBox="0 0 550 205" role="group" aria-label="${esc(label)}，点按、悬停或使用左右方向键查看数值">${[30,95,160].map(y=>`<line x1="55" x2="505" y1="${y}" y2="${y}" stroke="#e5eaf0" stroke-dasharray="3 5"/>`).join('')}<text x="0" y="22">${fmt(hi/10000,1)}万</text><text x="0" y="165">${fmt(lo/10000,1)}万</text><polyline class="chart-line" fill="none" stroke="#2458a6" stroke-width="2.3" stroke-linejoin="round" points="${coords.map(p=>p.join(',')).join(' ')}"/>${coords.map((p,i)=>`<circle data-line-marker="${i}" cx="${p[0]}" cy="${p[1]}" r="3.5" fill="white" stroke="#2458a6" stroke-width="1.5"/>`).join('')}<line class="chart-crosshair" x1="0" x2="0" y1="25" y2="166" stroke="#596d87" stroke-dasharray="3 3" hidden/>${coords.map((p,i)=>{const left=i?(coords[i-1][0]+p[0])/2:50,right=i===coords.length-1?510:(p[0]+coords[i+1][0])/2;return `<rect class="line-hit" data-line-index="${i}" data-line-x="${p[0]}" data-line-date="${esc(items[i].date)}" data-line-value="${items[i].total}" data-line-change="${i?items[i].total-items[i-1].total:''}" x="${left}" y="20" width="${right-left}" height="150" fill="transparent" tabindex="${i===items.length-1?0:-1}" aria-label="${esc(items[i].date+' 净资产 '+money(items[i].total))}"/>`;}).join('')}<text x="55" y="195">${esc(items[0].date)}</text>${items.length>1?`<text x="505" y="195" text-anchor="end">${esc(items.at(-1).date)}</text>`:''}</svg><div class="chart-tooltip" role="tooltip" hidden></div><p class="chart-help">点按、悬停或使用左右方向键查看日期与金额 · 变化值包含资金流影响</p></div>`;
}
function fitTrendLabels(svg){
 const scale=svg.getScreenCTM()?.a;
 if(!scale||!svg.isConnected)return;
 for(const label of svg.querySelectorAll('text')){
  const x=label.getAttribute('x'),y=label.getAttribute('y');
  const factor=Math.max(1,12.1/(parseFloat(getComputedStyle(label).fontSize)*scale));
  label.setAttribute('transform',`translate(${x} ${y}) scale(${factor}) translate(-${x} -${y})`);
 }
}
const trendResize=new ResizeObserver(entries=>entries.forEach(entry=>fitTrendLabels(entry.target)));
function trend(){return lineChart(state.snapshots.slice(-90),'历史净资产估值记录');}
function showLineDetail(target,event){
 const chart=target.closest('.interactive-line-chart'),tip=$('.chart-tooltip',chart),hair=$('.chart-crosshair',chart);
 if(!target.isConnected)return;
 $$('.line-hit',chart).forEach(hit=>hit.setAttribute('tabindex',hit===target?'0':'-1'));
 $$('[data-line-marker]',chart).forEach(m=>{const active=m.dataset.lineMarker===target.dataset.lineIndex;m.setAttribute('r',active?6:3.5);m.classList.toggle('chart-active',active);});
 hair.setAttribute('x1',target.dataset.lineX);hair.setAttribute('x2',target.dataset.lineX);hair.removeAttribute('hidden');
 tip.innerHTML=`<strong>${esc(target.dataset.lineDate)}</strong><span>净资产 <b>${money(Number(target.dataset.lineValue))}</b></span>${target.dataset.lineChange!==''?`<span>较上一显示点 <b>${signMoney(Number(target.dataset.lineChange))}</b></span>`:''}<small>资产余额变化，包含收支及估值影响</small>`;tip.hidden=false;
 const r=target.getBoundingClientRect(),x=event?.clientX??r.left+r.width/2,y=event?.clientY??r.top;
 tip.style.left=Math.max(8,Math.min(x+16,window.innerWidth-tip.offsetWidth-8))+'px';tip.style.top=Math.max(8,Math.min(y+16,window.innerHeight-tip.offsetHeight-8))+'px';
}
function hideLineDetail(chart){if(!chart)return;delete chart.dataset.touchPinned;$('.chart-tooltip',chart).hidden=true;$('.chart-crosshair',chart).setAttribute('hidden','');$$('[data-line-marker]',chart).forEach(m=>{m.setAttribute('r',3.5);m.classList.remove('chart-active');});}
for(const name of ['pointerover','pointermove','pointerdown'])document.addEventListener(name,e=>{const t=e.target.closest?.('.line-hit');if(t)showLineDetail(t,e);});
document.addEventListener('pointerout',e=>{const t=e.target.closest?.('.line-hit');if(e.pointerType!=='touch'&&t&&!t.contains(e.relatedTarget))hideLineDetail(t.closest('.interactive-line-chart'));});
document.addEventListener('focusin',e=>{const t=e.target.closest?.('.line-hit');if(t)showLineDetail(t);});
document.addEventListener('focusout',e=>{const t=e.target.closest?.('.line-hit');if(t&&!t.closest('.interactive-line-chart').dataset.touchPinned)hideLineDetail(t.closest('.interactive-line-chart'));});
document.addEventListener('keydown',e=>{
 if(e.key==='Escape')return $$('.interactive-line-chart').forEach(hideLineDetail);
 const hit=e.target.closest?.('.line-hit');
 if(!hit||!['ArrowLeft','ArrowRight','Home','End'].includes(e.key))return;
 e.preventDefault();
 const hits=$$('.line-hit',hit.closest('svg')),index=hits.indexOf(hit);
 const next=e.key==='Home'?0:e.key==='End'?hits.length-1:index+(e.key==='ArrowLeft'?-1:1);
 (hits[next]||hit).focus({preventScroll:true});showLineDetail(hits[next]||hit);
});
document.addEventListener('pointermove',e=>{
 if(e.pointerType!=='touch')return;
 const hit=document.elementFromPoint(e.clientX,e.clientY)?.closest('.line-hit');
 if(hit?.closest('[data-touch-pinned]'))showLineDetail(hit,e);
},{passive:true});
document.addEventListener('pointercancel',e=>{
 const chart=e.target.closest?.('.interactive-line-chart');if(chart)hideLineDetail(chart);
});

function pendingAccountRead(){
 if(state.asset_update_summary?.desktop_pending)return true;
 const bridge=state.settings?.legacy_binding_tos,id=bridge?.request_id;
 return (state.sync?.results||[]).some(r=>{
  if(r.outcome!=='requested')return false;
  if(r.provider!=='tos'||typeof r.account_id!=='string'||!r.account_id.trim()||bridge?.enabled!==true||r.account_id!==bridge.account_id||
     (bridge.provider!==undefined&&bridge.provider!=='tos')||typeof id!=='string'||!id.trim()||
     (r.request_id!==undefined&&r.request_id!==id))return true;
  return id!==bridge.completed_request_id&&id!==bridge.failed_request_id;
 });
}
function syncInProgress(){
 const summary=state.asset_update_summary;
 return state.sync?.running||summary?.running||summary?.status==='running';
}
function syncLabel(sync,summary){
 const status=homeUpdateStatus(summary);
 const warning=status.warning?status.label+' · ':'';
 if(pendingAccountRead())return warning+'已发起账户读取 · 等待回报';
 const latest=(...values)=>values.filter(homeUpdateTime).sort((a,b)=>Date.parse(b)-Date.parse(a))[0];
 const stamped=(label,value)=>warning+label+' '+homeUpdateTime(value).slice(5);
 const end=latest(sync.finished_at,summary.last_sync_finished_at);
 const attempt=latest(sync.started_at,summary.last_sync_attempt_at);
 if(end&&(!attempt||Date.parse(end)>=Date.parse(attempt)))return stamped('最近同步结束',end);
 if(attempt)return stamped('最近同步尝试',attempt);
 // After a restart only per-source history may remain. It cannot prove a full sync.
 const sources=(summary.sources||[]).filter(s=>s.provider!=='richeasy');
 const tried=latest(...sources.map(s=>s.last_sync_attempt_at));
 const success=latest(summary.last_successful_sync_at,...sources.map(s=>s.last_successful_sync_at));
 if(tried&&(!success||Date.parse(tried)>Date.parse(success)))return stamped('来源最近尝试',tried);
 if(success)return stamped('来源最近成功',success);
 return warning+'同步时间未记录';
}
let syncSubmitting=false;
const retryBlocked=()=>syncSubmitting||syncPollPaused()||syncInProgress();
function renderSyncHeader() {
  const sync=$('#sync-button'),busy=syncSubmitting||!syncPollPaused()&&syncInProgress();
  // A poll can skip the page render, including while an input has focus.
  const blocked=retryBlocked();
  for(const button of $$('[data-retry-source]')){
    const pending=pendingControls.get(button);
    if(pending)pending.disabled=blocked;
    else button.disabled=blocked;
  }
  if(busy)sync.setAttribute('aria-busy','true');else sync.removeAttribute('aria-busy');
  if(syncSubmitting){sync.disabled=true;sync.textContent='正在提交…';return;}
  if(syncPollPaused()){
    $('#sync-button').disabled=false;$('#sync-button').textContent='↻ 重新读取';
    $('#sync-label').textContent='更新状态待核对';return;
  }
  const running=syncInProgress();
  $('#sync-button').disabled=running;$('#sync-button').textContent=running?'正在更新…':'↻ 更新资产';
  $('#sync-label').textContent=running?'正在获取最新数据':syncLabel(state.sync||{},state.asset_update_summary||{});
}
function render(){renderSyncHeader();renderPage();}
let renderSequence=0;
function renderPage() {
  const hasAccounts=state.accounts.length>0;
  const addButton=$('#add-button');
  addButton.disabled=false;
  addButton.hidden=!hasAccounts&&currentPage==='collection';
  addButton.textContent=hasAccounts?'＋ 添加持仓':'＋ 添加账户';
  $('#sync-button').hidden=!hasAccounts||!state?.adapters?.includes('market');
  const renderers={glance:()=>typeof glancePage==='function'?glancePage():changePage('overview',{initial:true}),overview:overview,holdings:holdings,products:productsPage,allocation:allocation,ledger:ledger,monthly:monthlyPage,reviews:panoramaPage,collection:collectionPage,data:dataPage,connections:connectionsPage};
  const root=$('#page-'+currentPage),view=++renderSequence;
  const pending=renderers[currentPage]();
  root.setAttribute('aria-busy',pending?.then?'true':'false');
  if(pending?.then)pending.catch(error=>{if(view===renderSequence)showReadFailure(error);})
   .finally(()=>{if(view===renderSequence)root.setAttribute('aria-busy','false');});
  decorateProductFeatures();
  if(typeof decorateStockAnalysis==='function')decorateStockAnalysis();
  const journey=$('#asset-journey');if(journey){const c=state.collection_status;journey.hidden=['glance','collection','overview','reviews','monthly'].includes(currentPage);updateViewHTML(journey,c?.saved?`<span>本月快照已保存</span><button class="text-button" data-go="monthly">查看快照 →</button>`:`<span>${c?.onboarding?'欢迎，先建立你的资产清单。':`${dateToday().slice(0,7)} · 本月待确认`}</span><button class="text-button" data-go="collection">${c?.onboarding?'开始建账':'去更新'} →</button>`);}

}
let homeRange='3m',homeAllocationExpanded=false;
function homeTrajectory(){
 const days=({'1m':31,'3m':93,'1y':366})[homeRange],start=new Date(dateToday()+'T00:00:00Z');
 if(days)start.setUTCDate(start.getUTCDate()-days);
 const cutoff=days?start.toISOString().slice(0,10):'',unique=new Map();
 for(const item of state.snapshots||[]){
  if(typeof item.date!=='string'||!/^\d{4}-\d{2}-\d{2}$/.test(item.date)||!Number.isFinite(item.total)||item.date<cutoff||item.date>dateToday())continue;
  const parsed=new Date(item.date+'T00:00:00Z');if(!Number.isFinite(parsed.getTime())||parsed.toISOString().slice(0,10)!==item.date)continue;
  unique.set(item.date,item);
 }
 const raw=[...unique.values()].sort((a,b)=>a.date.localeCompare(b.date));
 const months=new Set(raw.map(item=>item.date.slice(0,7))).size;
 const period=homeRange==='1m'?'day':homeRange==='3m'?'week':homeRange==='all'&&months>36?'quarter':'month';
 if(period==='day')return {points:raw,rawCount:raw.length,period,label:'按日显示'};
 const grouped=new Map();
 for(const item of raw){
  const d=new Date(item.date+'T00:00:00Z');
  if(period==='week')d.setUTCDate(d.getUTCDate()-(d.getUTCDay()+6)%7);
  const key=period==='week'?d.toISOString().slice(0,10):period==='quarter'?item.date.slice(0,4)+'-Q'+(Math.floor(d.getUTCMonth()/3)+1):item.date.slice(0,7);
  grouped.set(key,item); // Last actual observation, never an average or fabricated period-end date.
 }
 return {points:[...grouped.values()],rawCount:raw.length,period,label:({week:'按周显示',month:'按月显示',quarter:'按季显示'})[period]};
}
function homeSeries(){return homeTrajectory().points;}
function homeUpdateTime(value){
 if(typeof value!=='string'||!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}/.test(value)||!/(?:Z|[+-]\d{2}:\d{2})$/.test(value))return null;
 const date=new Date(value);if(!Number.isFinite(date.getTime()))return null;
 const parts=Object.fromEntries(new Intl.DateTimeFormat('zh-CN',{timeZone:'Asia/Shanghai',year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hourCycle:'h23'}).formatToParts(date).map(p=>[p.type,p.value]));
 return `${parts.year}-${parts.month}-${parts.day} ${parts.hour}:${parts.minute}`;
}
function homeValuationDate(value){
 if(typeof value!=='string'||!/^\d{4}-\d{2}-\d{2}$/.test(value))return null;
 const parsed=new Date(value+'T00:00:00Z');
 return Number.isFinite(parsed.getTime())&&parsed.toISOString().slice(0,10)===value?value:null;
}
function homeUpdateDateRange(min,max){
 const first=homeValuationDate(min),last=homeValuationDate(max);if(!first&&!last)return '待取得';if(!first||!last||first===last)return first||last;
 return `${first} ～ ${first.slice(0,4)===last.slice(0,4)?last.slice(5):last}`;
}
function valuationMissing(s=state){
 return s.valuation_partial===true||s.valuation_complete===false||s.total===null||s.allocation_total===null||s.positions.some(p=>p.base_value===null);
}
function missingValuationMarkup(s=state){
 const prices=s.positions.filter(p=>p.missing_price).map(p=>p.symbol);
 const currencies=new Set([...(s.missing_fx||[]),...s.positions.filter(p=>p.base_value===null&&!p.missing_price).map(p=>p.currency)]);
 const title=[prices.length&&'待估值 · 缺少报价 '+prices.join('、'),currencies.size&&'待补汇率 · '+[...currencies].join('、')].filter(Boolean).join('。');
 return `<article class="panel overview-attention status-warning" role="status"><h2>${esc(title||s.valuation_warning||'估值尚未完整')}</h2>
 <p>已估值小计 <strong class="amount">${Number.isFinite(s.known_total)?money(s.known_total):'待核对'}</strong>，未计入缺少报价或人民币折算的持仓。</p>
 <p>净资产、可配置金额与回报暂不计算。原币金额和此前有效估值仍可查看。</p>
 <button type="button" class="button" data-go="data" data-fx-gap>${currencies.size?'查看并补齐参考汇率':'查看行情更新状态'}</button>
 <button type="button" class="text-button" data-holdings-for="" data-position-ids="${esc(s.positions.filter(p=>p.base_value===null||s.estimated_position_ids?.includes(p.id)).map(p=>p.id).join(' '))}">核对原币持仓</button></article>`;
}
function syncOutcome(outcome,accountId){
 const labels={pending:'待估值 · 沿用旧值',missing:'账户未返回 · 沿用旧值',failed:'读取失败 · 沿用旧值',unverified:'未核验 · 沿用旧值',
  superseded:'已被新数据取代',requested:'已发起 · 等待回报',updated:'已更新',unchanged:'已核验 · 无变动'};
 if(!Object.hasOwn(labels,outcome))return null;
 const warning=['missing','failed','unverified','pending'].includes(outcome);
 const empty=warning&&accountId&&!state?.positions?.some(p=>p.account_id===accountId);
 return {label:empty?labels[outcome].replace('沿用旧值','余额待核对'):labels[outcome],warning};
}
function affectedSource(p){
 return state.asset_update_summary?.sources?.find(source=>source.account_id===p.account_id
  &&(source.affected_position_ids?.includes(p.id)||(!source.affected_position_ids&&p.account_sync_provider===source.provider&&syncOutcome(source.outcome)?.warning)));
}
function sourceAction(source){
 const {account_id:id,affected_position_ids:ids}=source;
 const rows=state.positions.filter(p=>id===p.account_id&&(Array.isArray(ids)?ids.includes(p.id):
  source.mode==='account_sync'?p.account_sync_provider===source.provider&&isPositionStaleOrError(p):isPositionStaleOrError(p)));
 if(rows.length)return `<button type="button" class="text-button" data-holdings-for="${esc(id)}" data-position-ids="${esc(rows.map(p=>p.id).join(' '))}">查看异常持仓</button>`;
 if(source.mode==='account_sync'&&id&&currentPage!=='connections')return `<button type="button" class="text-button" data-go="connections" data-link-account="${esc(id)}">核对关联账户</button>`;
 return '';
}
function homeUpdateStatus(summary,source=false){
 const outcome=source&&syncOutcome(summary.outcome,summary.mode==='account_sync'?summary.account_id:null);
 if(outcome&&!outcome.warning&&summary.stale)return {label:'份额已核验 · 行情沿用旧价',warning:true};
 if(outcome&&!outcome.warning&&summary.valuation_only)return {label:'份额和原币余额未变 · 已更新估值依据',warning:false};
 if(outcome&&!outcome.warning&&summary.no_new_upload)return {label:'已核验 · 手机账本未见新上传',warning:false};
 if(outcome)return outcome;
 if(summary.status==='running'||(!source&&syncInProgress()))return {label:'同步进行中',warning:false};
 if(summary.missing_price&&!summary.error&&!summary.source_errors)return {label:'证券报价待估 · 合计暂不完整',warning:true};
 if(!source&&summary.status==='partial'&&summary.quote_notice){
  const review=summary.coverage?.stale||summary.coverage?.pending?'另有记录待核对 · ':'';
  const pending=summary.quote_notice==='cached_profile_pending'?' · 产品资料待补':'';
  return {label:review+'部分行情来自公开缓存，可能延迟'+pending,warning:true};
 }
 if(summary.status==='partial'||(!source&&state.sync?.account_sync_status==='partial'))return {label:'部分沿用旧值 / 待核对',warning:true};
 if(!source&&(state.sync?.account_sync_status==='failed'||(!summary.profile_errors_superseded&&state.sync?.results?.some(r=>r.ok===false&&r.provider!=='richeasy'))))return {label:'更新异常 · 沿用旧值',warning:true};
 // An older response can count a retired bridge as its only source error.
 if(!source&&summary.status==='error'&&summary.source_errors>0&&summary.coverage?.errors===0&&summary.sync_result_counts?.failed===0){
  const retiredErrors=(summary.sources||[]).filter(s=>s.provider==='richeasy'&&s.error).length;
  if(retiredErrors===summary.source_errors){
   const c=summary.coverage;
   summary={...summary,status:c.total===0?'empty':c.stale||c.pending?'partial':'ready'};
  }
 }
 if(summary.status==='error'||summary.error||Number(summary.coverage?.errors)>0)return {label:'更新异常 · 沿用旧值',warning:true};
 if(summary.status==='stale'||Number(summary.coverage?.stale)>0)return {label:'含较旧记录',warning:true};
 if(!source&&summary.desktop_pending)return {label:'已发起账户读取 · 等待回报',warning:false};
 if(summary.pending||summary.status==='pending'||Number(summary.coverage?.pending)>0)return {label:'含待核对记录',warning:true};
 if(summary.status==='empty'||!summary.status)return {label:'更新时间待取得',warning:false};
 return {label:source?'按记录估值':'按各来源时间估值',warning:false};
}
const retryLabels={'account:futu':'富途账户','account:schwab':'嘉信账户','account:ths_ledger':'同花顺账本','account:tos':'嘉信只读同步','stock:CN':'A 股行情','stock:US':'美股行情','stock:HK':'港股行情',fx:'参考汇率',fund_nav:'基金净值',radar:'市场温度'};
function retrySourceButton(source){
 const scope=source.retry_scope;
 if(!state.source_health||!Object.hasOwn(retryLabels,scope)||source.retryable===false||source.mode==='manual')return '';
 return `<button type="button" class="text-button" data-retry-source="${esc(scope)}" data-busy-key="retry:${esc(scope)}" ${retryBlocked()?'disabled':''}>仅重试此项</button>`;
}
function updateSources(summary){
 const raw=state.source_health,labels=retryLabels;
 const health=Array.isArray(raw)?raw:Object.entries(raw||{}).map(([key,value])=>({key,...value}));
 const sources=[...(summary.sources||[])];
 for(const item of health){
  const key=item?.key||item?.source_key||item?.provider;
  if(!Object.hasOwn(labels,key)||item.active===false)continue;
  const provider=key.split(':').at(-1),account=key.startsWith('account:');
  const matches=account?sources.filter(s=>s.mode==='account_sync'&&
    (s.provider===provider||key==='account:tos'&&s.provider==='snaptrade')&&(!item.account_id||s.account_id===item.account_id)):[];
  if(account&&!matches.length&&!item.active)continue;
  const error=item.last_error||item.error,failed=error||item.fail_streak||item.ok===false;
  // Provider-wide observations cannot be attributed to the first account or currency.
  if(matches.length===1&&(item.account_id||!failed||matches[0].error||syncOutcome(matches[0].outcome)?.warning)){
   const original=matches[0];
   sources[sources.indexOf(original)]={...original,retry_scope:key,
    last_sync_attempt_at:original.last_sync_attempt_at||item.last_attempt_at,
    last_successful_sync_at:original.last_successful_sync_at||item.last_ok_at,
    last_observation_date:item.last_observation_date,error:original.error||error,
    status:failed?'error':original.status||'ready'};
  }else{
   sources.push({provider,retry_scope:key,label:labels[key]+' · 来源汇总',mode:'feed',
    last_sync_attempt_at:item.last_attempt_at,last_successful_sync_at:item.last_ok_at,
    last_observation_date:item.last_observation_date,error,status:failed?'error':'ready'});
  }
 }
 return sources;
}
function homeAssetUpdateMarkup(summary={}){
 const sources=updateSources(summary);
 const healthError=sources.some(s=>s.retry_scope&&s.status==='error');
 const status=homeUpdateStatus(healthError?{...summary,error:true,status:'error'}:summary),time=value=>homeUpdateTime(value)||'未记录';
 const item=(label,value,key)=>`<div class="home-update-item"${key?` data-update-field="${key}"`:''}><span>${esc(label)}</span><strong>${esc(value)}</strong></div>`;
 const sourceMarkup=(source,index)=>{
  const fx=source.mode==='reference_fx',s=homeUpdateStatus(source,true);
  const retryButton=s.warning||source.error?retrySourceButton(source):'';
  const fields=source.mode==='feed'?[]:fx?[['参考汇率日期',homeUpdateDateRange(source.fx_date_min,source.fx_date_max)]]:[['资产记录最近更新',time(source.last_record_update_at)]];
  if(source.last_observation_date)fields.push(['来源日期',source.last_observation_date]);
  if(!fx){
   if(source.mode==='manual')fields.push(['手动估值日期',homeUpdateDateRange(source.manual_date_min,source.manual_date_max)]);
   else if(source.mode==='account_sync'){
    if(source.provider!=='tos'||source.broker_snapshot_date_min)fields.push(['券商快照日期',homeUpdateDateRange(source.broker_snapshot_date_min,source.broker_snapshot_date_max)]);
    if(source.quote_date_min)fields.push(['行情/净值日期',homeUpdateDateRange(source.quote_date_min,source.quote_date_max)]);
   }
   else{
    if(source.mode!=='feed'&&(source.quote_date_min||!source.broker_snapshot_date_min))fields.push(['行情/净值日期',homeUpdateDateRange(source.quote_date_min,source.quote_date_max)]);
    if(source.broker_snapshot_date_min)fields.push(['券商快照日期',homeUpdateDateRange(source.broker_snapshot_date_min,source.broker_snapshot_date_max)]);
   }
   if(source.market_reference_date_min)fields.push(['市场参考日',homeUpdateDateRange(source.market_reference_date_min,source.market_reference_date_max)]);
   if(source.uploaded_at)fields.push(['手机账本上传',time(source.uploaded_at)]);
   if(source.last_observed_at)fields.push(['接管快照采集',time(source.last_observed_at)]);
   if(source.last_read_at&&source.provider!=='snaptrade')fields.push(['最近成功读取',time(source.last_read_at)]);
   if(source.market_checked_at)fields.push(['独立行情采集',time(source.market_checked_at)]);
   if(source.verified_at)fields.push(['最近账户核验',time(source.verified_at)]);
   if(source.applied_at)fields.push(['最近写入持仓',time(source.applied_at)]);
   if(source.provider==='snaptrade')fields.push(['持仓来源时间',time(source.positions_as_of)],['余额来源时间',time(source.balances_as_of)],['服务端读取',time(source.last_read_at)]);
   if(source.last_sync_attempt_at)fields.push(['最近同步尝试',time(source.last_sync_attempt_at)]);
   if(source.last_successful_sync_at)fields.push(['此来源最近同步成功',time(source.last_successful_sync_at)]);
  }
  const label=source.label||'',account=source.account||'';let heading=label&&account&&!label.includes(account)?`${account} · ${label}`:label||account||'资产来源';
  if(fx&&source.currency&&!heading.includes(source.currency))heading+=' · '+source.currency;
  return `<article class="home-update-source" data-live-key="home-update-source-${esc([source.account_id,source.provider,index].join('-'))}"><div class="home-update-source-head"><strong>${esc(heading)}</strong><span class="${s.warning?'home-update-warning':''}">${esc(s.label)}</span>${s.warning?sourceAction(source):''}${retryButton}</div>${source.error?`<p class="status-error">${esc(source.error)}</p>`:''}<dl>${fields.map(([label,value])=>`<div><dt>${esc(label)}</dt><dd>${esc(value)}</dd></div>`).join('')}</dl></article>`;
 };
 return `<section class="home-asset-update" aria-label="资产更新时间" data-live-key="home-asset-update"><div class="home-update-primary">${item('账本记录最近更新',time(summary.last_record_update_at),'record')}${item('行情/净值日期',homeUpdateDateRange(summary.quote_date_min,summary.quote_date_max),'quote')}<span class="home-update-state ${status.warning?'home-update-warning':''}" data-update-field="status">${esc(status.label)}</span>${Number.isFinite(state.valuation_coverage_pct)?`<small>估值覆盖 ${fmt(state.valuation_coverage_pct,1)}%</small>`:""}${currentPage==='data'?'':'<button type="button" class="text-button" data-go="data">数据状态 →</button>'}</div><details class="home-update-details" data-live-key="home-update-details"><summary>各来源更新时间${sources.some(x=>x.provider!=='richeasy'&&(x.error||x.status==='error'))?' · 有异常':''}</summary><div class="home-update-secondary"><span data-update-field="attempt">最近同步尝试 <b>${esc(time(summary.last_sync_attempt_at))}</b></span><span data-update-field="success">已记录来源最近成功 <b>${esc(time(summary.last_successful_sync_at))}</b></span></div><div class="home-update-global-dates">${item('券商快照日期',homeUpdateDateRange(summary.broker_snapshot_date_min,summary.broker_snapshot_date_max))}${item('手动估值日期',homeUpdateDateRange(summary.manual_date_min,summary.manual_date_max))}${item('参考汇率日期',homeUpdateDateRange(summary.fx_date_min,summary.fx_date_max))}</div><div class="home-update-source-list">${sources.filter(s=>s.provider!=='richeasy').map(sourceMarkup).join('')||'<p class="home-update-empty">暂无来源记录。更新资产后，可在这里查看各项进度。</p>'}</div><p class="home-update-note">时间均为北京时间。最近记录仅指某条资产的最近写入；来源同步成功不代表全部资产同时更新。行情、券商快照与手动估值日期分别列示。</p></details></section>`;
}
function homeNextSteps(s){
 const items=(s.steward?.priorities||[]).slice(0,3);
 return `<section class="home-next-steps overview-attention" aria-label="优先事项" data-live-key="home-next-steps">${items.map((step,i)=>`<div class="home-next-step" title="${esc(step.body)}" data-live-key="priority-${i}"><div><strong>${i+1}. ${esc(step.title)}</strong><span>${esc(step.body)}</span></div><button type="button" class="text-button" data-go="${esc(step.page)}" ${step.page==='allocation'&&step.title.endsWith('超出范围')?'data-risk-priority':''}>查看 →</button></div>`).join('')}</section>`;
}
const adjustmentReason=reason=>reason.startsWith('存在未归因的持仓校正');
function overviewChange(s,report){
 const advice=s.advice||{},day=dateToday();
 // Display a pair only when both amounts refer to this live valuation and period.
 const matches=report&&!report.version&&!report.archive_id&&report.snapshot_date===day&&report.month===day.slice(0,7)
  &&report.baseline_date&&report.baseline_date<day&&Number.isFinite(report.end_total)
  &&Math.abs(report.end_total-s.total)<.005&&Number.isFinite(report.delta);
 const baseline=matches?report.baseline_date:advice.month_baseline;
 const delta=matches?report.delta:advice.month_change;
 const flows=matches&&Number.isFinite(report.external_net)?report.external_net:null;
 const verified=flows!==null&&report.verified&&Number.isFinite(report.estimated_profit)&&!report.rate_reasons?.length;
 const calibration=flows!==null&&report.blocking_items?.length&&report.blocking_items.every(item=>item?.code==='adjustment')
  &&Number.isFinite(report.estimated_profit)&&report.rate_reasons?.every(reason=>adjustmentReason(reason)
    ||(reason==='资金流尚未完整核对'&&report.cashflows?.every(row=>row.kind==='adjustment')));
 return `<span>净资产变动 · ${baseline?esc(baseline)+' 至 '+esc(day):'尚无历史基准'}</span>
  <strong class="amount ${profitClass(delta)}">${Number.isFinite(delta)?signMoney(delta):'待核算'}</strong>
  <small>同期已记外部净流入 <b class="amount">${flows==null?'待核对':signMoney(flows)}</b></small>
  <small class="${verified||calibration?'':'status-warning'}">${verified?'扣除资金流和校正后差额 '+signMoney(report.estimated_profit):calibration?'含持仓校正，暂不展示收益率':'差额待归因 · 请核对估值和收支'}</small>`;
}
async function loadOverviewChange(s){
 if(!s.accounts.length||typeof readMonthlySnapshot!=='function')return;
 const revision=recordRevision;
 try{
  const snapshot=await readMonthlySnapshot(dateToday().slice(0,7),'');
  if(snapshot&&currentPage==='overview'&&state===s&&revision===recordRevision)
   updateViewHTML('.overview-change',overviewChange(s,snapshot.report));
 }catch{/* Keep the explicit pending state when this optional read fails. */}
}
function homeRestrictedMarkup(s){
 const total=s.steward.restricted,info=s.allocation_views?.provident_interest;
 const amount=value=>`<b class="amount">${money(value)}</b>`;
 const valid=value=>Number.isFinite(value)&&value>=0;
 const same=(a,b)=>valid(a)&&valid(b)&&Math.abs(a-b)<1e-6;
 const pending=`受限合计 ${valid(total)?amount(total):'待核实'} · 其中公积金待核实`;
 // steward counts the restricted asset class. Interest may also include
 // exposure overrides. Only split matching scopes from this valuation.
 const rows=s.positions.filter(p=>p.asset_class==='restricted');
 const sum=items=>items.reduce((n,p)=>n+p.base_value,0);
 if(!valid(total)||rows.some(p=>!valid(p.base_value))||!same(sum(rows),total)||
    s.positions.some(p=>p.exposure_group==='restricted'&&p.asset_class!=='restricted'))return pending;
 const cpf=info?.balance_cny,other=info?.unmatched_restricted_cny;
 if(total===0)return !info||(cpf===0&&other===0)?'无受限资产':pending;
 if(!valid(cpf)||!valid(other)||cpf>total||!same(cpf+other,total)||
    !Array.isArray(info.positions)||info.available!==(cpf>0))return pending;
 const remaining=new Map(rows.map(p=>[p.id,p]));
 const asOf=homeValuationDate(typeof s.as_of==='string'?s.as_of.slice(0,10):null);
 if(!asOf||remaining.size!==rows.length)return pending;
 let identified=0;
 for(const item of info.positions){
  if(item?.id==null)return pending;
  const p=remaining.get(item.id);
  if(!p||p.currency!=='CNY'||!same(item.balance_cny,p.base_value)||
     !homeValuationDate(item.balance_as_of)||item.balance_as_of!==p.quote_date||p.quote_date>asOf)return pending;
  identified+=item.balance_cny;
  remaining.delete(p.id);
 }
 if(!same(identified,cpf)||!same(sum([...remaining.values()]),other))return pending;
 return [cpf>0?`公积金 ${amount(cpf)}`:'',other>0?`其他受限资产 ${amount(other)}`:''].filter(Boolean).join(' · ');
}
function overview(){
 if(valuationMissing()){
  const trajectory=homeTrajectory();
  updateViewHTML('#page-overview',`${missingValuationMarkup()}${homeAssetUpdateMarkup(state.asset_update_summary)}
  <article class="panel overview-trend"><h2>历史已记录净资产</h2><p>本次估值不完整，未补入新点。</p>${lineChart(trajectory.points)}</article>`);
  return;
 }
 const s=state,a=s.advice||{},y=a.year||{},b=s.steward,x=s.allocation_views?.hierarchy||s.exposure_allocation,trajectory=homeTrajectory(),series=trajectory.points;
 const goal=a.goal_percent??b.policy.annual_return_goal_percent,groups=x.groups.filter(g=>g.value>0).length;
 const restricted=homeRestrictedMarkup(s);
 updateViewHTML('#page-overview',`<div class="home-metrics" aria-label="核心资产指标">
  <article class="home-metric home-net hero"><span>净资产 · 人民币</span><strong class="metric amount" data-cny="${esc(s.total)}"><em>¥</em>${fmt(s.total)}</strong><small>可配置 <b class="amount">${money(x.total)}</b> · ${restricted}</small><small>${b.restricted>0?'含受限资产 · ':''}已扣融资负债</small></article>
  <article class="home-metric overview-change">${overviewChange(s)}</article>
  <article class="home-metric home-goal"><span>我的年化投资目标</span><strong>${goal==null?'未设置':fmt(goal,1)+'<em>%</em>'}</strong><small>目标，不代表每年保证实现</small></article>
  <article class="home-metric"><span>${y.incomplete_start?'本年已记录区间回报':'本年投资回报'}</span><strong class="${profitClass(y.period_return)}">${y.period_return==null?'待核算':pct(y.period_return)}</strong><small>${y.period_return==null?esc(y.rate_reasons?.[0]||y.reason||'待补充估值和资金流'):esc(y.start_date)+' → '+esc(y.end_date)} <button class="text-button" data-go="reviews">复盘 →</button></small></article>
 </div>
 <div class="overview-risk">${riskMarkup()}${eventMarkup()}<button type="button" class="text-button" data-go="glance">速览 →</button></div>
 ${homeAssetUpdateMarkup(s.asset_update_summary||{})}
 ${homeNextSteps(s,y)}
 <div class="overview-main home-visuals">
  <article class="panel overview-allocation ${homeAllocationExpanded?'allocation-expanded':''}" data-live-key="home-allocation"><div class="panel-head"><div><h2>资产配置</h2><p>可配置资产占比 · 受限资产单独列示</p></div><button class="text-button" data-go="allocation">查看配置 →</button></div>${donut(x.values,x.total,'可配置资产',x.labels,x.colors)}<div class="home-allocation-footer"><span>${restricted} · 负债 ${money(b.liabilities)}</span>${groups>4?`<button class="text-button home-expand" data-home-expand>${homeAllocationExpanded?'收起分类':'全部 '+groups+' 类 ↓'}</button>`:''}</div></article>
  <article class="panel overview-trend" data-live-key="home-trend"><div class="panel-head"><div><h2>资产变化轨迹</h2><p>${esc(trajectory.label)} · 包含资金流</p></div><div class="home-ranges" aria-label="资产轨迹期间">${[['1m','1月'],['3m','3月'],['1y','1年'],['all','全部']].map(([k,v])=>`<button class="text-button ${homeRange===k?'active':''}" data-home-range="${k}" aria-pressed="${homeRange===k}">${v}</button>`).join('')}</div></div>${lineChart(series,'净资产变化轨迹')}<div class="home-trend-footer"><span>${series.length?esc(series[0].date)+' → '+esc(series.at(-1).date):'此期间暂无记录'} · ${series.length}个显示点 / ${trajectory.rawCount}个估值日</span><button class="text-button" data-go="reviews">月度／年度对比 →</button></div><p class="home-chart-note">${trajectory.period==='day'?'':'按各期最后一次实际估值连线，不代表期间内全部波动；缺失期间不补值。'}资产增加含工资、现金激励与归属，不直接等于投资盈利。</p></article>
 </div>
 <div class="section-space"><section id="steward" class="panel home-advice" aria-label="财富管家配置分析"><div class="panel-head"><div><h2>配置分析</h2><p>${goal==null?'先设置个人目标':fmt(goal,1)+'% 年化目标'} · 持仓分析</p></div><button class="text-button" data-go="allocation" data-allocation-view="plan">新资金怎么分 →</button></div>${homeAdviceMarkup(a)}${simulationMarkup()}</section></div>
 <section id="home-stock-attention" data-live-retain></section>
 `);
 loadOverviewChange(s);
}
function homeAdviceMarkup(a){

 return `<div class="home-advice-summary">${state.allocation_recommendation?.provisional||!state.settings.exposure_targets_confirmed?'<span class="draft-badge status-warning">配置草案 · 待确认</span>':''}<span>金额型产品沿用最近录入值；建议不自动改仓。</span><button class="text-button" data-go="collection">${state.collection_status?.saved?'本月节点已保存':'月末记账 →'}</button></div><div class="home-advice-cards">${(a.cards||[]).map(c=>`<article data-live-key="advice-${esc(c.key)}"><h3>${esc(c.title)}</h3><strong>${esc(c.fact)}</strong><p>${esc(c.interpretation)}</p><div class="home-advice-action">${esc(c.action)} <button class="text-button" data-go="${esc(c.page)}">去查看 →</button></div></article>`).join('')}</div><details class="home-advice-method" data-live-key="advice-method"><summary>分析依据与数据时间</summary><p>${esc(a.method||'基于持仓、目标与有效行情分析。')}<br>分析时间 ${esc(a.as_of||state.as_of)}。</p>${(a.sources||[]).map(s=>`<a href="${esc(s.url)}" target="_blank" rel="noopener noreferrer">${esc(s.title)} ↗</a>`).join(' · ')}</details>`;
}
document.addEventListener('click',e=>{const b=e.target.closest('button');if(!b)return;if(b.dataset.homeRange){homeRange=b.dataset.homeRange;overview();}if(b.hasAttribute('data-home-expand')){homeAllocationExpanded=!homeAllocationExpanded;overview();}});

function isZeroPlaceholderCash(p){
 return p.asset_class==='cash'&&Number.isFinite(p.base_value)&&Math.abs(p.base_value)<0.005&&!isPositionStaleOrError(p);
}
function isPositionStaleOrError(p){
 if(p.base_value===null||affectedSource(p)||p.sync_error||state.fx[p.currency]?.error||['error','stale','pending'].includes(p.quote_status))return true;
 return Boolean(state?.steward?.attention?.some(a=>a.id===p.id));
}
function holdingRows(){
 const query=filters.query.trim().toLowerCase();
 const base=state.positions.filter(p=>(!query||[p.name,p.identity?.display_name,p.symbol,p.account,p.issuer,p.identity?.brand_name,p.exposure_label,state.exposure_allocation.labels[p.exposure_group]].some(x=>String(x||'').toLowerCase().includes(query)))&&(!filters.category||p.exposure_group===filters.category)&&(!filters.account||p.account_id===filters.account));
 const rows=base.filter(p=>{
  if(filters.positionIds&&!filters.positionIds.includes(String(p.id)))return false;
  if(filters.status==='attention')return isPositionStaleOrError(p);
  if(filters.status==='auto')return Boolean(p.account_sync_provider)||p.provider!=='manual';
  if(filters.status==='manual')return !p.account_sync_provider&&p.provider==='manual';
  if(filters.status==='all'||query)return true;
  return !isZeroPlaceholderCash(p);
 });
 const pnl=p=>p.cost_profit==null||p.base_value===null?null:p.currency==='CNY'?p.cost_profit:state.fx[p.currency]?.rate?p.cost_profit*state.fx[p.currency].rate:null;
 if(filters.sort==='loss')rows.sort((a,b)=>pnl(a)==null?(pnl(b)==null?0:1):pnl(b)==null?-1:pnl(a)-pnl(b));
 else if(filters.sort==='return')rows.sort((a,b)=>{const rate=p=>p.cost_profit!=null&&p.cost_basis>0?p.cost_profit/p.cost_basis:null;return rate(a)==null?(rate(b)==null?0:1):rate(b)==null?-1:rate(b)-rate(a);});
 else rows.sort((a,b)=>b.base_value-a.base_value);
 return rows;
}
let holdingsMobileDetail=false;
let holdingGroupMode='account';
const holdingCollapsed=new Set();
let savedHoldingFilters=null;
function showAffectedHoldings(account='',ids=''){
 savedHoldingFilters??={filters:{...filters},collapsed:[...holdingCollapsed]};
 holdingCollapsed.clear();
 filters={query:'',category:'',account,status:'attention',sort:'value',positionIds:ids?ids.split(' '):null};
 changePage('holdings',{focus:true});
 const first=$('#holding-body .holding-leaf .asset-name');
 revealCard(first?.closest('tr')||$('.holdings-panel'),first||$('#holding-search'));
}
function holdingMeta(p){
 const date=p.quote_date||'日期待取得';
 const status=syncOutcome(affectedSource(p)?.outcome);
 const problem=p.base_value===null||p.sync_error||p.quote_status==='error'||status?.warning,stale=isPositionStaleOrError(p);
 const label=p.missing_price?'待估值':p.base_value===null?'待补汇率':status?.warning?status.label:problem?'更新失败':stale?'待核对':'估值';
 return `<span class="holding-meta"><span class="holding-status ${problem?'status-error':stale?'status-warning':'status-muted'}">${label} · ${esc(date)}</span>
 <button type="button" class="text-button holding-edit" data-edit="${esc(p.id)}">${p.is_snapshot&&!p.amount_only?'拆分':p.amount_only?'更新':'编辑'}</button></span>`;
}
function holdingFacts(p){
 const fx=state.fx[p.currency];
 return `<section class="holding-facts"><strong>${esc(p.account)} · ${money(p.base_value,p)}</strong>
 ${holdingNativeSubtext(p)}
 <p>${esc(p.quote_source||'来源待核对')} · 估值日 ${esc(p.quote_date||'待取得')} ${badge(p)}</p>
 ${p.currency==='CNY'?'':`<p>参考汇率 ${esc(p.currency)} / CNY · ${esc(fx?.rate??'待取得')} · ${esc(fx?.as_of||'日期待取得')} ${esc(fx?.source||'')}</p>`}
 ${p.missing_price?'<p>实有数量已记录，报价待估。</p>':p.sync_error||fx?.error?`<p class="status-error">更新异常，沿用已保存值。${esc(p.sync_error||fx.error)}</p>`:''}</section>`;
}
function holdings(){
 if(filters.account&&!state.accounts.some(a=>a.id===filters.account)){
  filters.account='';delete filters.positionIds;toast('原账户已不可用，已切换为全部账户');
 }
 updateViewHTML('#page-holdings',`${valuationMissing()?missingValuationMarkup():''}<div class="toolbar holding-toolbar"><div class="filters"><input id="holding-search" placeholder="产品、代码、账户或类别" aria-label="搜索持仓" value="${esc(filters.query)}"><button type="button" id="holding-clear" class="text-button" ${filters.query.trim()||filters.category||filters.account||filters.status||filters.positionIds?'':'hidden'}>清除筛选</button><select id="holding-category" aria-label="按投资方向筛选"><option value="">全部类别</option>${Object.entries(state.exposure_allocation.labels).map(([k,v])=>`<option value="${k}" ${filters.category===k?'selected':''}>${esc(v)}</option>`).join('')}</select><select id="holding-account" aria-label="按账户筛选"><option value="">全部账户</option>${state.accounts.map(a=>`<option value="${a.id}" ${filters.account===a.id?'selected':''}>${esc(a.name)}</option>`).join('')}</select><select id="holding-status" aria-label="按更新状态筛选">${[['','默认（隐藏0元空现金）'],['attention','待更新或异常'],['auto','自动同步 / 行情'],['manual','手动金额记录'],['all','显示全部（含0元现金）']].map(([k,v])=>`<option value="${k}" ${filters.status===k?'selected':''}>${v}</option>`).join('')}</select><select id="holding-sort" aria-label="持仓排序">${[['value','市值从高到低'],['loss','亏损最多优先'],['return','收益率从高到低']].map(([k,v])=>`<option value="${k}" ${filters.sort===k?'selected':''}>${v}</option>`).join('')}</select></div><div class="segmented"><button class="button" data-action="account">添加账户</button><button class="button" data-action="import">导入</button></div></div><div id="holding-summary" class="holding-summary" data-live-retain></div><article class="panel holdings-panel ${holdingsMobileDetail?'holding-mobile-detail':''}"><div class="panel-head"><h2>全部持仓 <span class="muted small" id="holding-count" aria-live="polite"></span></h2><div class="holding-group-controls"><select id="holding-group" aria-label="持仓分组方式"><option value="account" ${holdingGroupMode==='account'?'selected':''}>按账户分组</option><option value="category" ${holdingGroupMode==='category'?'selected':''}>按资产类别分组</option></select><button class="text-button" data-holding-expand>全部展开</button><button class="text-button" data-holding-collapse>全部收起</button></div><span class="holding-color-key"><i class="positive pnl-positive">红盈</i><i class="negative pnl-negative">绿亏</i><button class="text-button holding-detail-toggle" data-holding-detail>${holdingsMobileDetail?'简洁列表':'表格明细'}</button></span></div><div class="table-wrap holdings-table-wrap"><table class="holdings-table"><thead><tr><th>产品 / 账户</th><th>类别</th><th class="numeric">数量</th><th class="numeric">现价 / 成本</th><th class="numeric">人民币市值</th><th class="numeric">浮动盈亏</th><th>估值日期</th><th>操作</th></tr></thead><tbody id="holding-body" data-live-retain></tbody></table></div></article><details class="holding-notes"><summary>估值与成本口径</summary><p>股票和ETF按股数估值，成本为每股成本；基金、理财按各自记录方式统计。外币资产与外币融资下方同时展示原币金额以便券商对账。现仓浮动盈亏不等于区间投资收益，分红及历史汇兑损益另计。公司激励不以零成本计算收益率。</p></details><section id="holding-stock-analysis" data-live-retain></section>`);
 updateHoldingBody();
}

function holdingPrice(p) {
  if(p.amount_only||p.asset_class==='cash'||p.provider==='manual'&&p.quantity===1&&['wealth','restricted','liability'].includes(p.asset_class))return '—';
  if(p.asset_class==='equity'&&!p.is_snapshot){
    const price=p.price==null?'待估':fmt(p.price,p.price>0&&p.price<0.01?6:3);
    const cost=p.unit_cost==null?'—':`${p.cost_basis_is_estimate?'约 ':''}${fmt(p.unit_cost,p.unit_cost>0&&p.unit_cost<0.01?6:3)}`;
    return `${price} / ${cost}`;
  }
  return fmt(p.price,p.price<10?4:2);
}

function holdingNativeSubtext(p){
 if(p.currency&&p.currency!=='CNY'&&p.native_value!=null&&Number.isFinite(Number(p.native_value))){
  const signed=p.asset_class==='liability'?-Math.abs(p.native_value):p.native_value;
  return ` <span class="holding-original amount">${signed<0?'−':''}${fmt(Math.abs(signed))} ${esc(p.currency)}</span>`;
 }
 return p.amount_only?'<span class="asset-code">按持有金额统计</span>':'';
}

function filterHoldings(){
 holdingCollapsed.clear();
 updateHoldingBody();
 resetHoldingScroll();
}
function resetHoldingScroll(){
 $('.holdings-table-wrap').scrollTo({top:0,left:0,behavior:'instant'});
}
function updateHoldingBody(){
 const rows=holdingRows(),incomplete=valuationMissing();
 const known=incomplete?[]:rows.filter(p=>p.cost_profit!=null),valued=rows.filter(p=>Number.isFinite(p.base_value));
 const total=valued.reduce((v,p)=>v+p.base_value,0);
 const rates=known.map(p=>p.currency==='CNY'?1:state.fx[p.currency]?.rate);
 const pnl=rates.every(rate=>Number.isFinite(rate)&&rate>0)?known.reduce((v,p,i)=>v+p.cost_profit*rates[i],0):null;
 const debt=valued.filter(p=>p.asset_class==='liability').reduce((v,p)=>v+Math.abs(p.base_value),0);
 const foldedZeroCash=(!filters.status&&!filters.query.trim())?state.positions.filter(p=>(!filters.category||p.exposure_group===filters.category)&&(!filters.account||p.account_id===filters.account)&&isZeroPlaceholderCash(p)).length:0;
 const narrowed=!!(filters.query.trim()||filters.category||filters.account||filters.status&&filters.status!=='all');
 $('#holding-clear').hidden=!(narrowed||filters.status||filters.positionIds);
 $('#holding-count').parentNode.firstChild.textContent=narrowed?'筛选结果 ':'全部持仓 ';
 $('#holding-count').textContent=`${rows.length}项${foldedZeroCash?`（已隐藏${foldedZeroCash}项0元空现金）`:''}`;
 updateViewHTML('#holding-summary',`<div><span>${incomplete?'已估值小计':narrowed?'筛选结果净额':'合计净资产'}</span><strong class="amount" data-cny="${total}">${incomplete&&!valued.length?money(null):fmt(total/10000)+'<small> 万元</small>'}</strong></div><div><span>现仓浮动盈亏</span><strong class="${profitClass(known.length?pnl:null)}">${pnl==null?'汇率待核对':known.length?signMoney(pnl):'—'}</strong></div>${debt>0?`<div><span>其中融资 / 负债</span><strong class="amount">−${money(debt)}</strong></div>`:''}<div class="holding-summary-note"><span>${new Set(rows.map(p=>p.account_id)).size}个账户 · ${known.length}项有成本记录</span><small>分组占比按全部资产（扣负债前）计算</small>${savedHoldingFilters?'<button type="button" class="text-button" data-restore-filters>恢复原筛选</button>':''}</div>`);
 const groups=new Map();
 for(const p of rows){
  const id=holdingGroupMode==='account'?p.account_id:(p.exposure_group||'unclassified');
  const key=holdingGroupMode+':'+id;
  if(!groups.has(key))groups.set(key,{key,label:holdingGroupMode==='account'?p.account:(state.exposure_allocation.labels[id]||p.exposure_label||'待分类'),rows:[],value:0});
  const group=groups.get(key);group.rows.push(p);if(Number.isFinite(p.base_value))group.value+=p.base_value;else group.missing=true;
 }
 const assetTotal=incomplete?0:state.positions.reduce((sum,p)=>sum+Math.max(0,p.base_value),0);
 updateViewHTML('#holding-body',[...groups.values()].map(group=>{
  const collapsed=holdingCollapsed.has(group.key);
  const weight=assetTotal>0?pct(group.value/assetTotal):'—';
  return `<tr class="holding-group-row" data-live-key="group:${esc(group.key)}"><td colspan="8"><button class="holding-group-button" data-holding-group="${esc(group.key)}" aria-expanded="${!collapsed}"><span class="holding-group-title"><span class="holding-chevron" aria-hidden="true">${collapsed?'▸':'▾'}</span><strong>${esc(group.label)}</strong><small>${group.rows.length}项</small></span><span class="holding-group-total"><strong>${group.missing?(group.rows.some(p=>p.missing_price)?'待估值':'待补汇率'):money(group.value)}</strong><small>占总资产 ${weight}</small></span></button></td></tr>`+group.rows.map(p=>{
  const rate=p.cost_profit!=null&&p.cost_basis>0?p.cost_profit/p.cost_basis:null,i=p.identity||{},label=p.amount_only?'金额记录':p.symbol||'—';
  const profit=p.missing_price?'<span class="status-muted">待估值</span>':p.missing_fx?'<span class="status-muted">待补汇率</span>':incomplete?'<span class="status-muted">待核对</span>':p.employer_grant?'<span class="muted">公司激励</span><small class="asset-code">无个人买入成本</small>':p.cost_profit==null?'<span class="muted">—</span>':`<strong class="${profitClass(p.cost_profit)}" data-cny="${p.cost_profit*(state.fx[p.currency]?.rate??NaN)}">${p.cost_profit>0?'+':''}${fmt(p.cost_profit)}</strong><small class="asset-code ${profitClass(rate)}">${rate==null?'':`${rate>0?'+':''}${pct(rate)}`} · ${esc(p.currency)}</small>`;
  return `<tr data-live-key="${p.id}" class="holding-leaf" ${collapsed?'hidden':''}><td><div class="asset-cell">${assetAvatar(p)}<div><button class="asset-name asset-open" data-holding-open="${esc(p.id)}" aria-haspopup="dialog" title="${esc(i.full_name||p.name)}">${esc(i.display_name||p.name)}</button><span class="asset-code"><b>${esc(label)}</b> · ${esc(p.account)}</span>${holdingMeta(p)}${typeof providentHoldingRateMarkup==='function'?providentHoldingRateMarkup(p):''}</div></div></td><td><span class="holding-category">${esc(p.exposure_label)}</span>${p.exposure_detail==='杠杆／反向产品'?'<small class="holding-risk">杠杆产品</small>':''}${p.classification_note?`<span class="asset-code">${esc(p.classification_note)}</span>`:''}</td><td class="numeric">${p.amount_only||['cash','wealth','restricted','liability'].includes(p.asset_class)?'—':fmt(p.quantity,p.quantity%1?4:0)}</td><td class="numeric holding-price">${esc(holdingPrice(p))}<span class="asset-code">${esc(p.currency)}</span></td><td class="numeric"><strong class="amount">${money(p.base_value,p)}</strong>${holdingNativeSubtext(p)}</td><td class="numeric holding-profit">${profit}</td><td><span class="holding-date">${esc(p.quote_date||"待取得")}</span><span class="asset-code">${badge(p)}</span></td><td><div class="row-actions"><button class="text-button" data-edit="${p.id}">${p.account_sync_provider?'编辑备注':p.amount_only?'更新':'编辑'}</button>${p.account_sync_provider?'':`<button class="text-button remove action-danger" data-remove="${esc(p.id)}" data-busy-key="remove:${esc(p.id)}" aria-label="移除${esc(productName(p))}">移除</button>`}${!p.account_sync_provider&&p.is_snapshot&&!p.amount_only?`<button class="text-button" data-edit-baseline="${p.id}">校正</button>`:''}</div></td></tr>`;
 }).join('');
 }).join('')||`<tr><td colspan="8" class="empty">${narrowed?'没有匹配的持仓 <button class="text-button" data-clear-filters>清除筛选</button>':foldedZeroCash?'已隐藏零余额现金，可选择显示全部。':'暂无持仓，请先添加账户或持仓。'}</td></tr>`);
 decorateHoldingProducts();
}

let lastExposurePlan=null,exposureTargetsOpen=false,exposureTargetConfirmedDraft=null,exposureTargetDraftSource=null;
function exposureTargetFieldsMarkup(x,targets){
 const used=new Set(),row=key=>`<label class="target-row"><span>${esc(x.labels[key])}<small class="asset-code">当前 ${pct((x.values[key]||0)/Math.max(x.total,1))}</small></span><input type="number" name="${esc(key)}" min="0" max="100" step="0.01" value="${targets[key]||0}" required><span>%</span></label>`;
 const groups=(state.allocation_views?.hierarchy?.groups||[]).map(group=>{const keys=[...new Set(group.target_keys||[])].filter(key=>key!=='restricted'&&Object.hasOwn(x.labels,key)&&!used.has(key));keys.forEach(key=>used.add(key));return {...group,target_keys:keys};}).filter(group=>group.target_keys.length);
 const remaining=Object.keys(x.labels).filter(key=>key!=='restricted'&&!used.has(key));
 if(remaining.length)groups.push({key:'remaining',label:groups.length?'其他投资方向':'投资方向',target_keys:remaining});
 return groups.map(group=>`<fieldset class="allocation-target-group" data-target-group="${esc(group.key)}" data-target-keys="${esc(group.target_keys.join(','))}"><legend>${esc(group.label)} <span data-target-group-total>${fmt(group.target_keys.reduce((sum,key)=>sum+Number(targets[key]||0),0),2)}%</span></legend><div class="targets">${group.target_keys.map(row).join('')}</div></fieldset>`).join('');
}
const allocationViews={structure:'结构与风险',targets:'目标与建议',plan:'资金分配模拟'};
let allocationView='structure',planRequest=0,planDraft={budget:'',funding_mode:'new'};
function selectAllocationView(view,focus=false){
 if(!Object.hasOwn(allocationViews,view))return;
 allocationView=view;
 for(const tab of $$('.allocation-tabs [role=tab]')){
  const active=tab.dataset.allocationTab===view;
  tab.setAttribute('aria-selected',String(active));tab.tabIndex=active?0:-1;
  $('#'+tab.getAttribute('aria-controls')).hidden=!active;
  if(focus&&active)tab.focus();
 }
}
document.addEventListener('click',e=>{
 const tab=e.target.closest('[data-allocation-tab]');if(tab)selectAllocationView(tab.dataset.allocationTab,true);
});
document.addEventListener('keydown',e=>{
 const tab=e.target.closest('.allocation-tabs [role=tab]');if(!tab)return;
 const keys=Object.keys(allocationViews),i=keys.indexOf(tab.dataset.allocationTab);
 const n={ArrowRight:i+1,ArrowLeft:i-1,Home:0,End:keys.length-1}[e.key];
 if(Number.isInteger(n)){e.preventDefault();selectAllocationView(keys[(n+keys.length)%keys.length],true);}
});
function planBasis(model){
 return JSON.stringify([model.total,model.allocation_total,model.available_cash_cny,model.steward?.available_cny_cash,
  model.exposure_allocation?.values,model.settings?.exposure_targets,model.settings?.exposure_targets_confirmed,model.steward?.policy,model.steward?.red_lines,model.steward?.excess_cash_cny,model.positions.map(p=>[p.id,p.base_value,p.exposure_group,p.name])]);
}
// Store.plan adds these data-quality conditions to the confirmed exposure plan.
// Incomplete or in-progress reads cannot clear an existing draft.
function planDataQuality(model){
 const status=model.asset_update_summary?.status,pending=model.health?.pending,attention=model.steward?.attention;
 if(status==='partial'||status==='error'||pending>0||attention?.length)return 'draft';
 if(status==='ready'&&pending===0&&model.health.errors===0&&Array.isArray(attention)&&
    !model.asset_update_summary.running&&!model.sync?.running&&
    model.settings?.exposure_targets_confirmed===true&&Object.keys(model.settings.exposure_targets||{}).length)return 'ready';
 return 'unknown';
}
let planDraftRequired=false;
function updatePlanQuality(result,submittedQuality){
 if(result){
  // Never release an unconfirmed target or an unexplained server draft.
  planDraftRequired=result.confirmed!==true||result.allocation_basis!=='exposure'||
   !(result.provisional===false||(result.provisional===true&&submittedQuality==='draft'));
  lastExposurePlan=result;
 }
 if(!lastExposurePlan)return;
 const provisional=planDraftRequired||planDataQuality(state)!=='ready';
 if(!result&&lastExposurePlan.provisional===provisional)return;
 lastExposurePlan={...lastExposurePlan,provisional};
 updateViewHTML('#exposure-plan-output',planMarkup(lastExposurePlan));
}
function invalidatePlan(){
 planRequest++;lastExposurePlan=null;planDraftRequired=false;
 const output=$('#exposure-plan-output');
 if(output)output.textContent='请按当前金额和资金来源重新模拟。';
}
window.addEventListener('workspace:records-changed',e=>{if(!e.detail?.statusOnly)invalidatePlan();});
window.addEventListener('workspace:clear-private',()=>{
 invalidatePlan();allocationView='structure';planDraft={budget:'',funding_mode:'new'};
 allocationTargetDraft=null;allocationReturnDraft=null;allocationExpandedDetails.clear();
 exposureTargetsOpen=false;exposureTargetConfirmedDraft=null;exposureTargetDraftSource=null;
 savedHoldingFilters=null;holdingCollapsed.clear();filters={query:'',category:'',account:'',status:'',sort:'value'};
});
function availableCashCNY(){
 const value=state.available_cash_cny??state.steward?.available_cny_cash;
 if(Number.isFinite(value))return Math.max(0,value);
 return state.positions.filter(p=>p.currency==='CNY'&&p.asset_class==='cash'&&p.active!==false&&p.active!==0&&p.include_allocation&&p.exposure_group==='cash'&&!p.is_snapshot&&!p.account_sync_provider&&p.provider==='manual')
  .reduce((sum,p)=>sum+Math.max(0,p.native_value||0),0);
}
function exposurePageMarkup(){
  const x=state.exposure_allocation,saved=state.settings.exposure_targets||{},targets=allocationTargetDraft||(Object.keys(saved).length?saved:(state.allocation_recommendation?.available?state.allocation_recommendation.targets:{}));
  if(allocationTargetDraft!==exposureTargetDraftSource){exposureTargetConfirmedDraft=null;exposureTargetDraftSource=allocationTargetDraft;}
  const confirmed=exposureTargetConfirmedDraft??state.settings.exposure_targets_confirmed;
  const tabs=Object.entries(allocationViews).map(([key,label])=>`<button type="button" class="button" id="allocation-tab-${key}" role="tab" aria-controls="allocation-${key}" aria-selected="${allocationView===key}" data-allocation-tab="${key}">${label}</button>`);
  const panel=key=>`<section role="tabpanel" id="allocation-${key}" aria-labelledby="allocation-tab-${key}" ${key===allocationView?'':'hidden'}>`;
  return `<div class="allocation-tabs" role="tablist" aria-label="配置视图">${tabs.join('')}</div>
  ${panel('structure')}<div class="overview-risk">${riskMarkup()}${state.steward?.red_lines?.policy||state.red_lines?.policy?'<button type="button" data-open-risk class="text-button">风控设置 →</button>':''}</div>${riskSettingsMarkup()}${allocationHierarchyMarkup()}${portfolioRiskMarkup()}${allocationLensesMarkup()}</section>
  ${panel('targets')}${allocationRecommendationMarkup()}
  <details class="panel" id="editable-exposure-targets" ${exposureTargetsOpen?'open':''}><summary><strong>调整建议比例（可选）</strong></summary><p class="help">系统建议已自动填入；按可配置资产计算，公积金不占目标比例。修改后合计100%。${esc(state.settings.allocation_basis_note||'')}</p><form id="exposure-targets-form">${exposureTargetFieldsMarkup(x,targets)}<div class="target-total">目标合计 <strong id="exposure-target-total">${fmt(Object.values(targets).reduce((a,b)=>a+Number(b),0))}%</strong></div><div class="checks"><label><input name="confirmed" type="checkbox" required ${confirmed?'checked':''}>确认这组方向目标符合我的资金用途与风险承受能力</label></div><div class="form-error" role="alert"></div><button type="submit" class="button primary">保存方向目标</button></form></details>${allocationDisciplineMarkup()}</section>
  ${panel('plan')}<article class="panel"><h2>这笔钱怎么分</h2><p class="help">按已保存目标模拟，同一指数跨账户合并。公积金不参与分配。</p><p>可支用人民币现金 <strong class="amount">${money(availableCashCNY())}</strong> · 不含托管、外币及待拆余额，仅限制已入账预算。</p><form id="exposure-plan-form">${fundingFields()}<div class="form-error" role="alert"></div><button type="submit" class="button primary">模拟方向分配</button></form><div id="exposure-plan-output">${lastExposurePlan?planMarkup(lastExposurePlan):'<p class="help">还没有方向分配方案。不自动交易，也不将工资重复计入资产。</p>'}</div></article></section>`;
}
function capturePlanDraft(e){
 const form=e.target.closest('#exposure-plan-form');if(!form)return;
 const {funding_mode,budget,maturing_holding_id=''}=formData(form);
 if(funding_mode!==planDraft.funding_mode||maturing_holding_id!==(planDraft.maturing_holding_id||'')){
  const id=funding_mode==='maturing'?maturing_holding_id:'';
  const value=id?state.positions.find(p=>p.id===id)?.base_value:funding_mode==='excess'?state.steward.excess_cash_cny:['excess','maturing'].includes(planDraft.funding_mode)?'':budget;
  planDraft={funding_mode,budget:String(value??''),maturing_holding_id:id};
  invalidatePlan();allocation();$('#exposure-plan-form [name='+e.target.name+']')?.focus();
 }else if(budget!==planDraft.budget){planDraft.budget=budget;invalidatePlan();}
}
document.addEventListener('input',capturePlanDraft);
document.addEventListener('change',capturePlanDraft);
document.addEventListener('input',e=>{
 const form=e.target.closest('#exposure-targets-form');if(!form)return;
 allocationTargetDraft=Object.fromEntries([...form.querySelectorAll('input[type=number]')].map(input=>[input.name,Number(input.value||0)]));
 exposureTargetDraftSource=allocationTargetDraft;exposureTargetConfirmedDraft=field(form,'confirmed').checked;
 $('#exposure-target-total').textContent=fmt(Object.values(allocationTargetDraft).reduce((sum,value)=>sum+value,0))+'%';
 for(const group of form.querySelectorAll('[data-target-keys]'))group.querySelector('[data-target-group-total]').textContent=fmt(group.dataset.targetKeys.split(',').reduce((sum,key)=>sum+(allocationTargetDraft[key]||0),0),2)+'%';
});
document.addEventListener('toggle',e=>{if(e.target.id==='editable-exposure-targets'&&e.target.isConnected)exposureTargetsOpen=e.target.open;},true);
document.addEventListener('submit',e=>{
 const f=e.target;
 if(f.id==='exposure-targets-form')submit(f,async()=>{const values=formData(f),targets={};for(const key of Object.keys(state.exposure_allocation.labels))if(key!=='restricted')targets[key]=Number(values[key]||0);await api('/api/settings',{exposure_targets:targets,exposure_targets_confirmed:values.confirmed});allocationTargetDraft=null;lastExposurePlan=null;await refresh();toast('已保存你调整后的目标；持仓未改变');});
 if(f.id==='exposure-plan-form')submit(f,async()=>{
  const request=++planRequest,route=navigationRevision,quality=planDataQuality(state);
  const data=formData(f);
  if(valuationMissing())throw Error('请先补齐估值汇率。');
  if(data.funding_mode==='existing'&&Number(data.budget)>availableCashCNY())throw Error('超过可支用人民币现金，请核对账户或资金来源。');
  const result=await api('/api/plan',{...data,allocation_basis:'exposure'});
  if(request!==planRequest||route!==navigationRevision)return;
  updatePlanQuality(result,quality);toast('模拟分配已完成，持仓未改变');
 });
});

function allocation() {
  if(valuationMissing()){invalidatePlan();return updateViewHTML('#page-allocation',missingValuationMarkup());}
  updateViewHTML('#page-allocation',exposurePageMarkup());
  selectAllocationView(allocationView);
  updateAllocationReturn();
}

function planMarkup(plan) {
  return `${plan.provisional?'<div class="notice amber draft-badge">草案 · 仅作配置模拟。请先核对估值数据、待拆分余额和配置目标，请勿直接据此购买。</div>':''}<p class="help">${plan.funding_mode==='maturing'?'模拟原持仓按账面金额赎回，不重复增加资产。':plan.funding_mode!=='new'?'预算已包含在账户现金内，不再次增加总资产。':'预算视为尚未入账的新资金；如果工资已经登记，请切换「已入账的账户现金」。'}</p>${plan.reserve_amount!==undefined?`<p class="help">本次保留现金 ${money(plan.reserve_amount)}；其余可配置 ${money(plan.available_for_allocation)}。${plan.policy_applied?'已应用你的配置纪律。':'尚未确认现金预留线。'}</p>`:''}${plan.rows.filter(r=>r.amount>0||r.limited).map(r=>`<div class="plan-row"><div><span>${esc(r.label||state.classifications[r.category])}</span>${r.amount>0?`<strong>${money(r.amount)}</strong>`:`<span class="status-warning">${money(r.amount)}</span>`}</div><small>${r.products?.length?r.products.map(p=>esc([p.source==='watch'?'自选':'持有',p.name,p.symbol,p.account].filter(Boolean).join(' · '))).join('、'):r.category==='cash'?'留作人民币活期':'待选择具体产品'}${r.limited?' · '+esc(r.limit_reason||'风险上限')+(r.amount?'，已缩减':'，暂停增配'):''}</small><small>目标金额 ${money(r.target_value)}；用于分配的类别余额 ${money(r.actual)}</small></div>`).join('')||(plan.budget>0?(plan.confirmed?'<div class="empty">暂无可增配的方向。</div>':''):'<div class="empty">请输入大于0的可投资金额。</div>')}<div class="callout">${esc(plan.explanation)} 实际购买还需检查产品风险、费用、申购限制、最小交易单位及账户可用现金。</div>`+(plan.rows.some(r=>r.after_value!==undefined)?`<details class="section-space"><summary>查看模拟后的配置与偏离</summary><div class="table-wrap"><table><thead><tr><th>大类</th><th class="numeric">本次金额</th><th class="numeric">模拟后占比</th><th class="numeric">目标</th><th class="numeric">仍偏离</th></tr></thead><tbody>${plan.rows.filter(r=>r.after_value||r.target_percent).map(r=>`<tr><td>${esc(r.label)}</td><td class="numeric">${money(r.amount)}</td><td class="numeric">${fmt(r.after_percent,1)}%</td><td class="numeric">${fmt(r.target_percent,1)}%</td><td class="numeric">${r.after_drift_pp>0?'+':''}${fmt(r.after_drift_pp,1)}个百分点</td></tr>`).join('')}</tbody></table></div></details>`:'')+marketContextMarkup(plan.market_context);
}
function adjustmentRows(rows,removed){
  const labels={'':'未分类',baseline:'基准录入',sync:'同步差额',transfer:'内部划转',corporate:'公司行为',other:'其他'};
  return `<div class="table-wrap"><table><thead><tr><th>日期</th><th>分类</th><th class="numeric">校正金额 / CNY</th><th>备注</th><th>操作</th></tr></thead><tbody>${rows.map(row=>{
    const category=state.settings.adjustment_display?.[row.id]?.category||'';
    const options=Object.entries(labels).map(([key,label])=>`<option value="${key}" ${category===key?'selected':''}>${label}</option>`).join('');
    return `<tr data-live-key="adjustment-${esc(row.id)}" data-ledger-id="${esc(row.id)}" tabindex="-1"><td>${esc(row.date)}</td>
      <td>${removed?esc(labels[category]):`<select data-adjustment-category aria-label="校正分类">${options}</select>`}</td>
      <td class="numeric">${signMoney(row.base_flow)}</td><td style="white-space:normal;max-width:300px">${esc(row.note||'—')}</td>
      <td><button class="text-button" type="button" data-adjustment-remove="${!removed}">${removed?'恢复':'从列表删除'}</button></td></tr>`;
  }).join('')}</tbody></table></div>`;
}
async function changeAdjustment(control){
  const row=control.closest('[data-ledger-id]'),id=row.dataset.ledgerId;
  const category=state.settings.adjustment_display?.[id]?.category||'';
  const change={id,category:control.matches('select')?control.value:category,removed:control.dataset.adjustmentRemove==='true'};
  if(control.disabled)return;
  const releases=[...row.querySelectorAll('button,select')].map(busyControl);
  try{
    await api('/api/settings',{adjustment_display:change});
    await finishWrite(null,change.removed?'已从列表删除，可在下方恢复':'校正记录显示已更新');
  }catch(error){
    if(control.matches('select'))control.value=category;
    toast(error.message);
  }finally{releases.forEach(release=>release());}
}
function ledger() {
  const p=state.performance,entries=[],adjustments=[],removed=[];
  for(const row of state.ledger){
    if(row.kind!=='adjustment')entries.push(row);
    else if(state.settings.adjustment_display?.[row.id]?.removed)removed.push(row);
    else adjustments.push(row);
  }
  const reasons=(p.rate_reasons||[]).filter(reason=>!adjustmentReason(reason));
  updateViewHTML('#page-ledger',`<div class="toolbar"><div><h2>把资金流，与投资表现分开</h2><p class="help">基准日 ${esc(p.start_date||'—')}。工资和现金激励是投入，不是投资收益；内部转账不增加资产。</p></div><button class="button primary" data-action="transaction">＋ 记录收支 / 交易</button></div><div class="cards"><article class="card"><div class="metric-label">已记录外部收入</div><div class="metric" data-mask>${wan(p.income)}</div><div class="metric-note">仅指启用日后登记的收入</div></article><article class="card"><div class="metric-label">已记录外部支出</div><div class="metric" data-mask>${wan(p.expense)}</div><div class="metric-note">不包含内部买卖和转账</div></article><article class="card"><div class="metric-label">${p.verified?'账面损益':'估算差额'} · 按已录资金流</div><div class="metric">${p.estimated_profit===null?'—':wan(p.estimated_profit)}</div><div class="metric-note">当前净资产 − 起始净资产 − 已录净流入 − 校正<br>金额随流水与估值完整度变化</div></article><article class="card"><div class="metric-label">区间收益率 · 不年化</div><div class="metric">${p.period_return===null?'—':pct(p.period_return)}</div><div class="metric-note">日期加权近似（Modified Dietz）<br>不是精确TWR或XIRR</div></article></div>
    <div class="notice"><label><input id="verify-flows" type="checkbox" ${state.settings.cashflows_verified?'checked':''}> 我已核对基准日起的外部收支、分红、费用及持仓调整</label>
      ${reasons.length?`<p>收益计算说明 · ${esc(reasons.join('；'))}</p>`:''}</div>
    ${reviewBlockers(p)}
    <article class="panel"><div class="panel-head"><h2>流水记录</h2><span class="muted small">${entries.length} 条</span></div>
      <div class="table-wrap"><table><thead><tr><th>日期</th><th>类型</th><th>账户</th><th class="numeric">原币金额</th><th class="numeric">外部资金流 / CNY</th><th>备注</th></tr></thead><tbody>${entries.map(l=>`<tr data-ledger-id="${esc(l.id)}" tabindex="-1"><td>${esc(l.date)}</td><td>${esc(kindNames[l.kind]||l.kind)}</td><td>${esc(l.account||'—')}</td><td class="numeric"${cashflowMask(l.kind)}>${fmt(l.amount)} ${esc(l.currency)}</td><td class="numeric"${cashflowMask(l.kind)}>${l.base_flow?signMoney(l.base_flow):'—'}</td><td style="white-space:normal;max-width:300px">${esc(l.note||'—')}</td></tr>`).join('')||'<tr><td colspan="6" class="empty">暂无收支或交易记录。已经计入起始余额的历史收支无需重复登记。</td></tr>'}</tbody></table></div></article>
    ${adjustments.length||removed.length?`<details class="panel section-space" id="ledger-adjustments"><summary>系统基准校正与同步差额（${adjustments.length} 条）</summary>
      <p class="help">基准日后校正净额 ${money(p.adjustments)}。校正不计入收支，计算损益时单独扣除。分类和删除仅改变列表显示，不影响净资产与复盘。</p>
      ${adjustments.length?adjustmentRows(adjustments,false):''}
      ${removed.length?`<details id="ledger-removed"><summary>已从列表删除（${removed.length} 条）</summary>${adjustmentRows(removed,true)}</details>`:''}
    </details>`:''}
    <p class="section-note">真实交易有误时，请添加纠正记录并重新核对。历史交易不支持直接编辑或删除。</p>`);
}
async function downloadLedger(button){
 if(button.disabled)return;
 const release=busyControl(button);
 const epoch=workspaceIdentityEpoch;
 try{
  const {blob,headers}=await workspaceRequest('/api/export',undefined,true);
  checkWorkspaceEpoch(epoch);
  if(workspaceSuspended)throw Error('请在确认登录状态后重新导出');
  if(!/^application\/json\b/i.test(blob.type))throw Error('导出内容无效，请重新读取账本');
  const disposition=headers.get('Content-Disposition')||'';
  const filename=disposition.match(/filename="?([^";]+)"?/i)?.[1];
  const anchor=document.createElement('a');
  anchor.download=filename?.replace(/[\\/]/g,'_')||'jiefolio-assets-export.json';
  const url=URL.createObjectURL(blob);
  downloads.add(url);anchor.href=url;
  try{anchor.click();toast('账本文件已准备好');}finally{anchor.removeAttribute('href');setTimeout(()=>releaseDownload(url),1000);}
 }catch(error){if(epoch===workspaceIdentityEpoch)toast(error.message);}
 finally{release();}
}
function dataPage() {
  updateViewHTML('#page-data',`${homeAssetUpdateMarkup(state.asset_update_summary||{})}<div class="health-grid"><div class="health-item"><strong>${state.health.automatic}</strong><span>已设置自动更新的标的</span></div><div class="health-item"><strong>${state.health.pending}</strong><span>仍待补具体份额的账户快照</span></div><div class="health-item"><strong>${state.health.errors}</strong><span>行情异常，保留上次有效值</span></div></div><div class="grid equal"><article class="panel"><div class="panel-head"><div><h2>更新与保存</h2><p>行情失败时不清零，不用旧值伪装成实时值</p></div></div><div class="settings-row"><div><strong>自动更新数据与汇率</strong><p>已开启自动同步的账户、股票行情与参考汇率每日北京时间 09:05 和 16:30 尝试更新。基金净值在 08:30 和 22:30 核查，按实际公布日期计。</p></div><input id="auto-sync" class="switch" type="checkbox" ${state.settings.auto_sync?'checked':''} aria-label="自动更新数据"></div><div class="settings-row"><div><strong>每日估值快照</strong><p>每日保留最后一次估值，历史报价日期一起保存</p></div><button class="button small" data-action="snapshot">保存今天</button></div><div class="settings-row"><div><strong>持仓导入</strong><p>先预览校验，再确认入账；同文件重复导入会拒绝</p></div><button class="button small" data-action="import">CSV 导入</button></div><div class="settings-row"><div><strong>账本与研究记录导出</strong><p>JSON含持仓、流水、历史估值和设置，仅下载到本机</p></div><button class="button small" type="button" data-export-ledger>导出 JSON</button></div><div class="callout">数据保存在当前账号的独立账本中。请在「账户连接」确认接管并开启自动同步。手动记录保留最近录入的金额及日期。</div></article><article class="panel" id="fx-panel" tabindex="-1"><div class="panel-head"><div><h2>参考汇率</h2><p>1单位外币折合人民币 · 非银行真实成交汇率</p></div></div>${valuationMissing()?`<p class="status-warning">${esc(state.missing_fx?.join('、'))} 待补汇率。请使用“更新数据”取得有效参考汇率，再核对实际日期。</p>`:''}${Object.values(state.fx).map(f=>`<div class="mini-row"><div><strong>${esc(f.currency)} / CNY</strong><span class="asset-code">${esc(f.source)} · ${esc(f.as_of)}</span>${f.error?`<span class="asset-code status-error">更新失败，沿用上次值</span>`:''}</div><strong>${Number.isFinite(f.rate)&&f.rate>0?fmt(f.rate,6):'待补汇率'}</strong></div>`).join('')}<div class="callout">使用已公布单位净值计算基金市值，不使用累计净值乘份额。QDII净值可能延后披露。货币基金的收益与份额变化需从账单/流水补充，不能拿七日年化直接推算真实到账收益。</div></article></div><article class="panel"><div class="panel-head"><div><h2>逐项数据状态</h2><p>估值日期与抓取时间分别保留；非官方公开接口可能限流或改版</p></div><span class="pill">${syncInProgress()?'正在更新':'已保存的数据'}</span></div><div class="table-wrap"><table><thead><tr><th>资产</th><th>价格来源 / 状态</th><th>估值日期</th><th>持仓更新于</th><th>错误信息</th></tr></thead><tbody>${state.positions.map(p=>`<tr class="source-state"><td>${esc(productName(p))}</td><td>${badge(p)}<span class="asset-code">${esc(p.quote_source)}</span></td><td>${esc(p.quote_date)}</td><td>${esc(p.updated_at.slice(0,16).replace('T',' '))}</td><td class="error-text">${esc(p.sync_error||'—')}</td></tr>`).join('')}</tbody></table></div></article><div class="callout">国泰海通通过「同花顺投资账本」官方只读同步人民币可用现金、A 股、场内 ETF 和港股通持仓。港股通按股数、HKD 原币价格和可核验的原币成本记账。交易或银证转账后请先在手机同花顺刷新账本。富途和嘉信可分别接管账户，其他股票及基金按所选行情源更新。未接通的账户请手动核对补录。<br><button class="button small" data-go="connections">配置账户与数据源 →</button></div><article class="panel section-space" id="email-status-panel" data-live-retain></article>`);
  if(!$('#email-status-panel'))$('#page-data').insertAdjacentHTML('beforeend','<article class="panel section-space" id="email-status-panel"><h2>邮件提醒</h2><p class="help">正在读取提醒状态…</p></article>');
  api('/api/notifications').then(n=>{
   const root=$('#email-status-panel');if(!root)return;const c=n.config;
   const labels={red_line_breach:'风控红线',stock:'股票条件',monthly:'月末补录',test:'连接验证'},status={queued:'待发送',sending:'正在发送',sent:'已发送',uncertain:'发送结果待核对',cancelled:'条件变化，已取消'};
   updateViewHTML(root,`<h2>邮件提醒 · ${c.enabled?'已启用':'未启用'}</h2><p>收件邮箱：<strong>${esc(c.recipient||'尚未配置')}</strong></p><p class="help">${esc(c.stock_schedule||'股票提醒未配置')}；${esc(c.monthly_schedule||'月度提醒未配置')}。${esc(c.delivery_note||'')}<br>只检查已核对并启用的目标价及最低股息率，未启用的价位不会触发。每档目标价分别检查；${c.near_target_percent?'高于目标价且差距不超过'+esc(c.near_target_percent)+'%时提前提醒；':''}达到目标价另行提醒。持续满足只提醒一次，离开相应区间2%后重新进入才再次提醒。</p><div class="table-wrap"><table><thead><tr><th>提醒</th><th>状态</th><th>发送时间</th><th>说明</th></tr></thead><tbody>${n.events.map(e=>`<tr><td>${esc(labels[e.kind]||e.kind)}</td><td>${esc(status[e.status]||e.status)}</td><td>${esc(e.sent_at||'—')}</td><td>${esc(e.error||'')}</td></tr>`).join('')||'<tr><td colspan="4" class="muted">暂无发送记录；未满足条件时不会发送邮件。</td></tr>'}</tbody></table></div>`);
  }).catch(e=>{const root=$('#email-status-panel');if(root)updateViewHTML(root,`<h2>邮件提醒</h2><p class="help">${esc(e.message)}</p>`);});

}

function fillAccountSelect(select,selected) {
  select.innerHTML=state.accounts.map(a=>`<option value="${a.id}">${esc(a.name)} (${a.currency})</option>`).join('');
  if(selected) select.value=selected;
}
function providerHelp() {
  const form=$('#position-form'),p=field(form,'provider').value;
  $('#position-provider-note').textContent=p==='fund_nav'?'按持有份额 × 最新正式单位净值估值；QDII净值可能延后。定投、赎回及红利再投改变份额后，仍需同步或补录份额。':p==='yahoo'?'按股数 × 自动行情估值，使用「账户连接」中选定的来源；不会执行买卖。':$('#position-entry-kind').value==='amount'?'按当前持有金额统计，之后更新金额即可。':'使用你填写的价格估值，不会自动更新。识别产品代码后可启用自动行情或基金净值。';
}
let positionResolution=null,positionResolveSequence=0,positionCostIdentity=null;
let positionSearchItems=[],positionSearchSequence=0,positionAmountHint=null;
const positionCodePattern=/^[A-Za-z0-9^=._-]+$/;
function positionEntity(p){
 let code=String(p.symbol||p.quote_symbol||'').trim().toUpperCase();if(!code)return null;
 code=code.replace(/^HK\.(\d+)$/,(_,n)=>Number(n)+'.HK').replace(/^0*(\d+)\.HK$/,(_,n)=>Number(n)+'.HK').replace(/^(\d{6})\.SH$/,'$1.SS');
 return [p.provider==='fund_nav'?'fund':'stock',code,p.currency].join('|');
}
function positionIdentityKey(){const f=$('#position-form');return [field(f,'account_id').value,$('#position-entry-kind').value,field(f,'symbol').value.trim().toUpperCase(),$('#position-market').value].join('|');}
function updatePositionSubmit(){
 const f=$('#position-form'),auto=$('#position-entry-kind').value!=='amount'&&f.dataset.manualEntry!=='1';
 $('button[type=submit]',f).textContent=f.dataset.searchPending==='1'?'搜索并选择产品':auto&&(!positionResolution||positionResolution.key!==positionIdentityKey())?'识别并预览':field(f,'id').value?'保存修改':'确认保存持仓';
}
function invalidatePositionResolution(message='产品代码已变化，请重新识别。'){
 positionResolveSequence++;positionResolution=null;
 $('#position-resolve').disabled=false;$('#position-resolve').removeAttribute('aria-busy');$('#position-resolve').textContent='识别产品';
 $('#position-identification-confirm').hidden=true;$('#position-confirm-identity').checked=false;
 const box=$('#position-identification');box.hidden=!message;if(message)box.innerHTML=`<p class="help">${esc(message)}</p>`;
 updatePositionSubmit();
}
function updatePositionEntryKind(reset=false){
 const f=$('#position-form'),kind=$('#position-entry-kind').value,amount=kind==='amount',manual=f.dataset.manualEntry==='1',editing=Boolean(field(f,'id').value);
 f.dataset.amountOnly=amount?'1':'';
 f.dataset.currentEntryKind=kind;
 $('#position-code-label').hidden=false;$('#position-quantity-label').hidden=amount;
 $('#position-code-label').firstChild.textContent=amount?'产品代码（选填）':'产品代码';
 $('#position-name-label').hidden=!amount&&!manual&&!editing;
 $('#position-amount-label').hidden=!amount;$('#position-amount').required=amount;
 field(f,'quantity').required=!amount;field(f,'name').required=amount||manual||editing;
 field(f,'symbol').required=!amount&&!manual;
 $('#position-price-label').hidden=amount;
 $('#position-market').closest('label').hidden=amount||kind==='fund';
 $('#position-resolve').hidden=amount;$('#position-manual').hidden=amount;
 $('#position-manual').textContent=manual?'使用自动识别':'改为手动填写';
 $('#position-quantity-label').firstChild.textContent=kind==='fund'?'持有份额':'持有股数';
 field(f,'symbol').placeholder=amount?'例如：182681043A；不知道可留空':kind==='fund'?'例如：161125（6位份额代码）':'VOO / 9990.HK / 600519.SS';
 field(f,'symbol').maxLength=80;
 $('#position-code-help').textContent=amount?'保留平台上的原产品代码，按金额记录，不自动套用基金净值。':kind==='fund'?'只填具体份额的6位代码，名称请在上方搜索，A/C类分别选择。':'场内ETF选股票；港股、A股可带交易市场后缀，名称请在上方搜索。';
 for(const key of ['cost_basis','provider','quote_symbol','is_snapshot'])field(f,key).closest('label').hidden=amount;
 if(reset){
  positionCostIdentity=null;
  field(f,'quantity').value=amount?'1':'';field(f,'price').value=1;field(f,'unit_cost').value='';field(f,'cost_basis').value='';
  field(f,'asset_class').value=amount?'wealth':kind==='fund'?'other':'equity';
  field(f,'strategy').value='other';field(f,'provider').value=amount?'manual':kind==='fund'?'fund_nav':'yahoo';
  field(f,'symbol').value='';field(f,'quote_symbol').value='';field(f,'is_snapshot').checked=false;$('#position-market').value='';
  if(amount){const a=state.accounts.find(a=>a.id===field(f,'account_id').value);if(a)field(f,'currency').value=a.currency;}
 }
 if(amount)$('#position-intro').textContent='填写名称和持有金额即可。产品代码可保留，银行理财、资管、余额和公积金可按金额管理。';
 else $('#position-intro').textContent=editing?'可搜索产品名称或输入代码更新持仓；产品名称与代码分别保存。实际买卖仍在「收支记录」登记。':'先搜索名称并选择产品，或直接填代码；再填写持有数量，价格和分类会自动带入。';
 $('#position-amount-upgrade').hidden=!amount||!editing||!/基金|QDII|标普|纳斯|指数|债券|短债|长债|丰禄/i.test(field(f,'name').value);
 updatePositionCost();providerHelp();updateSnapshotOptions();updatePositionCodeHint();updatePositionSubmit();showMetadata();
}
function updatePositionCodeHint(){
 const f=$('#position-form'),kind=$('#position-entry-kind').value,code=field(f,'symbol').value.trim();
 $('#position-code-format-tip').hidden=!code||positionCodePattern.test(code);
 const unusual=kind==='fund'&&code&&positionCodePattern.test(code)&&!/^\d{6}$/.test(code);
 if(unusual)positionAmountHint={kind:'amount',code,name:field(f,'name').value||''};
 $('#position-amount-hint').hidden=!unusual;
}
function clearPositionSearch(message='输入名称关键词后选择具体产品；也可直接在下方填写代码。'){
 positionSearchSequence++;positionSearchItems=[];positionAmountHint=null;
 $('#position-search').disabled=false;$('#position-search').removeAttribute('aria-busy');$('#position-search').textContent='搜索';$('#position-search-results').innerHTML='';$('#position-search-results').hidden=true;
 $('#position-search-status').textContent=message;
}
async function searchPositionProducts(){
 const f=$('#position-form'),query=$('#position-product-query').value.trim();
 if(!query)throw new Error('请输入要搜索的产品名称关键词或代码。');
 const button=$('#position-search');if(button.disabled)return false;
 const sequence=++positionSearchSequence;
 button.disabled=true;button.setAttribute('aria-busy','true');button.textContent='搜索中…';
 f.dataset.searchPending='1';positionSearchItems=[];$('#position-search-results').hidden=true;$('#position-search-results').innerHTML='';$('#position-search-status').textContent='正在查找匹配的产品…';updatePositionSubmit();
 try{
  const entry=$('#position-entry-kind').value,kind=entry==='amount'?'amount':entry==='fund'?'fund':'all';
  const result=await api('/api/instruments/search',{kind,query});
  if(sequence!==positionSearchSequence||query!==$('#position-product-query').value.trim()||!$('#position-dialog').open)return false;
  positionSearchItems=Array.isArray(result.items)?result.items.slice(0,40):[];
  const warnings=Array.isArray(result.warnings)?result.warnings:[];
  $('#position-search-status').textContent=(positionSearchItems.length?`找到 ${positionSearchItems.length} 项，请选择具体产品；搜索不会保存持仓。`:'没有找到可确认的产品；可换个关键词或直接填写代码。')+(warnings.length?' '+warnings.join('；'):'');
  $('#position-search-results').innerHTML=positionSearchItems.map((item,index)=>{
   const amount=item.valuation_mode==='amount'||item.kind==='amount',kindLabel=({stock:'股票 / 场内ETF',fund:'公募基金',amount:'金额产品'})[item.kind]||'产品';
   const tags=[kindLabel,item.product_type&&item.product_type!==kindLabel?item.product_type:'',item.needs_market_verification?'交易市场需核对':'',amount?'按金额记录':item.kind==='stock'?'按股票行情估值':'按正式单位净值'].filter(Boolean);
   const details=[item.code||'未提供代码',item.share_class?`${item.share_class}类`:item.kind==='fund'?'份额类别需核对':'',item.currency||'币种需核对',item.manager].filter(Boolean);
   return `<div class="position-candidate" role="listitem"><button type="button" data-position-candidate="${index}"><span class="position-candidate-main"><strong>${esc(item.name||item.code||'未命名产品')}</strong><small>${esc(details.join(' · '))}</small><span class="position-candidate-tags">${tags.map(t=>`<i>${esc(t)}</i>`).join('')}</span>${item.source?`<small>来源：${esc(item.source)}</small>`:''}</span><span class="position-candidate-select">${amount?'按金额记录':'选择'} →</span></button></div>`;
  }).join('');$('#position-search-results').hidden=!positionSearchItems.length;
  if(result.entry_hint?.kind==='amount'){
   positionAmountHint={...result.entry_hint};$('#position-amount-hint').hidden=false;
   $('#position-amount-hint p').textContent='这不是当前支持的六位公募基金代码。如果这是银行理财、资管等产品，可保留代码并按金额记录。';
  }
  return true;
 }finally{if(sequence===positionSearchSequence){button.disabled=false;button.removeAttribute('aria-busy');button.textContent='搜索';}}
}
function applyPositionAmountChoice(item){
 const f=$('#position-form'),code=String(Object.hasOwn(item,'code')?item.code||'':field(f,'symbol').value||'').trim(),name=String(item.name||field(f,'name').value||'');
 if(code&&!positionCodePattern.test(code))throw new Error('产品代码含名称或不支持的字符，请分别填写名称与代码。');
 const current=state.positions.find(p=>p.id===field(f,'id').value),sameProduct=current&&((code&&code===current.symbol)||(!code&&name===current.name));
 const oldClass=field(f,'asset_class').value,oldDirection=field(f,'exposure_group').value;
 f.dataset.manualEntry='';f.dataset.searchPending='';$('#position-entry-kind').value='amount';invalidatePositionResolution('');updatePositionEntryKind(true);
 field(f,'symbol').value=code;field(f,'quote_symbol').value=code;field(f,'name').value=name;
 field(f,'asset_class').value=sameProduct?oldClass:'other';field(f,'exposure_group').value=sameProduct?oldDirection:'';
 if(['CNY','HKD','USD'].includes(item.currency))field(f,'currency').value=item.currency;
 $('#position-amount-hint').hidden=true;$('#position-code-format-tip').hidden=true;
 $('#position-search-status').textContent='已选择按金额记录；请核对产品名称、币种和当前持有金额。不会使用公募基金净值。';
 $('#position-search-results').hidden=true;updatePositionEntryKind();field(f,'name').focus();
}
document.addEventListener('keydown',async event=>{if(event.key==='Enter'&&!event.isComposing&&event.target.id==='position-product-query'){event.preventDefault();try{await searchPositionProducts();}catch(e){$('#position-search-status').textContent=e.message;}}});
async function selectPositionCandidate(index){
 const item=positionSearchItems[index];if(!item)throw new Error('搜索结果已变化，请重新搜索。');
 if(item.kind==='amount'||item.valuation_mode==='amount')return applyPositionAmountChoice(item);
 if(!['stock','fund'].includes(item.kind)||!positionCodePattern.test(String(item.code||'')))throw new Error('此结果缺少可确认的产品代码，请手动核对。');
 const f=$('#position-form');f.dataset.searchPending='';f.dataset.manualEntry='';
 if($('#position-entry-kind').value!==item.kind){$('#position-entry-kind').value=item.kind;updatePositionEntryKind(true);}
 field(f,'symbol').value=item.code;field(f,'name').value=item.name||'';$('#position-market').value=item.market||'';
 invalidatePositionResolution('');updatePositionEntryKind();await resolvePosition();
}
async function resolvePosition(){
 const f=$('#position-form'),kind=$('#position-entry-kind').value,code=field(f,'symbol').value.trim();
 if(kind==='amount')return false;
 if(!code)throw new Error('请先填写产品代码。');
 if(!positionCodePattern.test(code))throw new Error('产品代码只填写代码；请在上方按名称搜索并选择产品。');
 if(kind==='fund'&&!/^\d{6}$/.test(code)){updatePositionCodeHint();throw new Error('这个代码不是当前支持的六位公募基金代码；请核对产品，或选择按金额记录。');}
 f.dataset.searchPending='';
 const button=$('#position-resolve');if(button.disabled)return false;
 const key=positionIdentityKey(),sequence=++positionResolveSequence;
 button.disabled=true;button.setAttribute('aria-busy','true');button.textContent='正在识别…';$('.form-error',f).textContent='';
 try{
  const result=await api('/api/instruments/resolve',{kind,code,...($('#position-market').value?{market:$('#position-market').value}:{})});
  if(sequence!==positionResolveSequence||key!==positionIdentityKey()||!$('#position-dialog').open)return false;
  const p=result.position;
  if(!p||!p.name||!p.symbol||!p.currency||p.price==null||!p.quote_date)throw new Error('未取得完整产品资料，请重试或手动填写。');
  const identity=positionEntity(p),differentProduct=positionCostIdentity&&identity!==positionCostIdentity;
  const clearedCost=differentProduct&&(field(f,'unit_cost').value!==''||field(f,'cost_basis').value!=='');
  if(differentProduct){field(f,'unit_cost').value='';field(f,'cost_basis').value='';f.dataset.costMode='';}
  positionCostIdentity=identity;
  for(const name of ['name','symbol','quote_symbol','currency','asset_class','strategy','investment_style','region','issuer','provider','price','quote_date','exposure_group']){const el=field(f,name);if(el&&p[name]!=null)el.value=p[name];}
  field(f,'is_snapshot').checked=false;
  f.dataset.manualEntry='';positionResolution={key:positionIdentityKey(),position:p,code,market:$('#position-market').value,identification:result.identification||{},needsConfirmation:result.needs_confirmation===true};
  const warnings=Array.isArray(result.warnings)?[...result.warnings]:[];
  if(clearedCost)warnings.push('已识别为另一项产品，原成本已清空；如需记录成本，请重新填写。');
  $('#position-identification').innerHTML=`<div class="position-resolved-heading"><strong>${esc(p.name)}</strong><span class="pill">${kind==='fund'?'正式基金净值':'自动行情'}</span></div><p>${esc(p.symbol)} · ${esc(p.currency)} · ${esc(state.exposure_allocation.labels[p.exposure_group]||state.classifications[p.asset_class]||'分类可调整')}</p><dl><div><dt>${kind==='fund'?'单位净值':'价格'}</dt><dd>${fmt(p.price,p.price<1?6:4)} ${esc(p.currency)}</dd></div><div><dt>数据日期</dt><dd>${esc(p.quote_date)}</dd></div></dl><small>${esc(p.quote_source||'来源按账户连接设置')}。${kind==='fund'?'请核对完整名称及A/C类，净值日期可能早于今天。':'请核对股票名称和交易市场。'}</small>${warnings.map(w=>`<p class="position-identification-warning">${esc(w)}</p>`).join('')}`;
  $('#position-identification').hidden=false;$('#position-identification-confirm').hidden=!positionResolution.needsConfirmation;$('#position-confirm-identity').checked=false;
  $('#position-confirm-identity').parentElement.lastChild.textContent=result.identification?.currency_status==='requires_user_confirmation'?'我已核对平台中该代码对应人民币份额，且A/C类一致':'我已核对产品名称、交易市场及基金份额类别';
  updatePositionEntryKind();return true;
 }finally{if(sequence===positionResolveSequence){button.disabled=false;button.removeAttribute('aria-busy');button.textContent='重新识别';}}
}
function openPosition(id,editBaseline=false) {
  const form=$('#position-form');form.reset();submittedBodies.delete(form);form.dataset.requestId=newRequestId();form.dataset.costMode='';form.dataset.manualEntry='';positionResolveSequence++;positionResolution=null;$('.form-error',form).textContent='';
  form.dataset.searchPending='';clearPositionSearch();$('#position-product-query').value='';$('#position-amount-hint').hidden=true;$('#position-code-format-tip').hidden=true;
  const original=state.positions.find(p=>p.id===id), split=original?.is_snapshot&&!original?.account_sync_provider&&!original?.amount_only&&!editBaseline;
  positionCostIdentity=original&&!split?positionEntity(original):null;
  $('#position-title').textContent=split?'从账户余额拆出具体持仓':original?'编辑持仓':'添加持仓';
  fillAccountSelect(field(form,'account_id'),original?.account_id);
  if(!original)field(form,'account_id').insertAdjacentHTML('afterbegin','<option value="">请选择存放账户</option>');
  field(form,'asset_class').innerHTML=Object.entries(state.classifications).map(([k,v])=>`<option value="${k}">${esc(v)}</option>`).join('');
  field(form,'strategy').innerHTML=Object.entries(state.strategies).map(([k,v])=>`<option value="${k}">${esc(v)}</option>`).join('');
  const p=original&&!split?original:{account_id:original?.account_id,currency:original?.currency||'CNY',quantity:'',price:1,asset_class:original?.asset_class||'equity',strategy:original?.strategy||'index',provider:'manual',include_allocation:true,quote_date:original?.quote_date||dateToday(),region:'OTHER'};
  for(const [k,v] of Object.entries(p)) { const el=field(form,k);if(el) {if(el.type==='checkbox')el.checked=Boolean(v);else el.value=v??'';} }
  if(original&&!split)field(form,'name').value=productName(original,true);
  field(form,'exposure_group').innerHTML='<option value="">自动识别</option>'+Object.entries(state.exposure_allocation.labels).map(([k,v])=>`<option value="${k}">${esc(v)}</option>`).join('');
  field(form,'exposure_group').value=state.settings.exposure_overrides?.[original?.id]||'';
  field(form,'id').value=original&&!split?original.id:'';
  field(form,'quote_date').max=dateToday();
  updateSnapshotOptions(split?original.id:'');
  field(form,'deduct_from_snapshot_id').disabled=Boolean(original&&!split);
  const amountOnly=Boolean(original&&!split&&(original.amount_only||original.provider==='manual'&&!original.symbol&&original.quantity===1));
  const kind=amountOnly?'amount':p.provider==='fund_nav'?'fund':'stock';$('#position-entry-kind').value=kind;
  $('#position-advanced').open=Boolean(original&&!amountOnly&&!split);
  $('#position-identification').hidden=true;$('#position-identification-confirm').hidden=true;$('#position-resolve').disabled=false;$('#position-resolve').removeAttribute('aria-busy');$('#position-resolve').textContent='识别产品';
  $('#position-amount').value=amountOnly?p.price:'';
  if(original&&!split&&!amountOnly){
   if(p.provider==='manual')form.dataset.manualEntry='1';
   else positionResolution={key:positionIdentityKey(),position:p,code:p.symbol,market:'',needsConfirmation:false};
  }
  if(amountOnly)$('#position-title').textContent='更新持有金额';
  positionMetadata(p);updatePositionEntryKind();
  form.dataset.managed=p.account_sync_provider?'1':'';showMetadata();
  $('#position-managed-note').hidden=field(form,'note').disabled=!p.account_sync_provider;
  if(p.account_sync_provider){
    $('#position-title').textContent='编辑持仓备注';
    $('#position-intro').textContent=productName(p)+' · 持仓由券商管理。请同步或解除关联后再修改余额和份额。';
    $('button[type=submit]',form).textContent='保存备注与补充信息';
  }
  $('#position-dialog').showModal();
}
function updatePositionCost() {
  const f=$('#position-form'),unit=field(f,'unit_cost'),total=field(f,'cost_basis');
  const stock=f.dataset.amountOnly!=='1'&&field(f,'asset_class').value==='equity'&&!field(f,'is_snapshot').checked;
  const quantity=Number(field(f,'quantity').value);
  if(stock&&f.dataset.costMode!=='unit'&&unit.value===''&&total.value!==''&&quantity>0)unit.value=Number((Number(total.value)/quantity).toFixed(10));
  f.dataset.costMode=stock?'unit':'total';
  unit.closest('label').hidden=!stock;
  unit.closest('label').firstChild.textContent=$('#position-entry-kind').value==='fund'?'每份成本（选填，同币种）':'每股成本（选填，同币种）';
  total.readOnly=stock;
  total.closest('label').firstChild.textContent=stock?'总成本（自动计算，同币种）':'总成本（选填，同币种）';
  if(stock)total.value=unit.value===''?'':Number((Number(unit.value)*quantity).toFixed(10));
  $('#position-cost-note').textContent=stock?(unit.value===''?'填写单位成本后自动计算；不知道可留空。':`单位成本 ${unit.value} × ${quantity} = 总成本 ${fmt(Number(total.value),2)} ${field(f,'currency').value}`):'';
}

function updateSnapshotOptions(selected) {
  const form=$('#position-form'), aid=field(form,'account_id').value, curr=field(form,'currency').value, own=field(form,'id').value;
  selected ??= field(form,'deduct_from_snapshot_id').value;
  field(form,'deduct_from_snapshot_id').innerHTML='<option value="">不扣除；新增资产将计为持仓基准校正</option>'+state.positions.filter(p=>p.is_snapshot&&!p.account_sync_provider&&p.account_id===aid&&p.id!==own).map(p=>`<option value="${p.id}">${esc(productName(p))} · 剩余 ${fmt(p.native_value)} ${esc(p.currency)}${p.currency!==curr?'（按保存汇率等值扣减）':''}</option>`).join('');
  field(form,'deduct_from_snapshot_id').value=selected;
}
async function savePositionForm(form){
 if(form.dataset.managed){
  const data=formData(form);readMetadata(form,data);
  const metadata=Object.fromEntries(['note','maturity_date','redeem_window','expected_yield','lookthrough']
    .filter(k=>k in data).map(k=>[k,data[k]]));
  const result=await api('/api/positions/'+data.id,metadata);
  $('#position-dialog').close();return finishWrite(result,'已保存补充信息，券商持仓未变');
 }
 const kind=$('#position-entry-kind').value,amount=kind==='amount',automatic=!amount&&form.dataset.manualEntry!=='1';
 if(form.dataset.searchPending==='1'){await searchPositionProducts();return;}
 if(automatic&&(!positionResolution||positionResolution.key!==positionIdentityKey())){await resolvePosition();return;}
 if(automatic&&positionResolution.needsConfirmation&&!$('#position-confirm-identity').checked)throw new Error('请先核对并勾选产品币种及基金份额类别。');
 if(amount){
  field(form,'quantity').value=1;field(form,'price').value=$('#position-amount').value;
  field(form,'provider').value='manual';field(form,'symbol').value=field(form,'symbol').value.trim();field(form,'quote_symbol').value=field(form,'symbol').value;field(form,'is_snapshot').checked=false;
 }
 const invalid=$$('input,select',form).find(el=>!el.validity.valid);
 if(invalid){if($('#position-advanced').contains(invalid))$('#position-advanced').open=true;$('.form-error',form).textContent='请补全必填项，并核对输入格式。';form.reportValidity();return;}
 if(!field(form,'id').value&&!amount&&Number(field(form,'quantity').value)<=0)throw new Error('请输入大于0的持有股数或份额。');
 const data=formData(form);data.amount_only=amount;readMetadata(form,data);
 if(form.dataset.costMode==='unit')delete data.cost_basis;else delete data.unit_cost;
 if(automatic){
  data.instrument_kind=kind;data.instrument_code=positionResolution.code||field(form,'symbol').value;data.instrument_market=positionResolution.market||'';
  data.instrument_confirmed=!positionResolution.needsConfirmation||$('#position-confirm-identity').checked;
  data.quote_source=positionResolution.position.quote_source;
 }
 const duplicate=data.symbol&&state.positions.find(p=>p.id!==data.id&&p.account_id===data.account_id&&p.symbol===data.symbol&&p.currency===data.currency);
 if(duplicate)throw new Error('该账户已有这项产品，请编辑已有持仓，避免重复计算资产。');
 if(!data.id)data.request_id=identifySubmission(form,data);
 const result=await api(data.id?`/api/positions/${data.id}`:'/api/positions',data);
 $('#position-dialog').close();await finishWrite(result,'持仓已保存，修改基准不算投资收益');
}
function openAccount(){
  const form=$('#account-form');
  form.reset();
  $('.form-error',form).textContent='';
  $('#account-dialog').showModal();
}
function openTransaction() {
  const form=$('#transaction-form');form.reset();submittedBodies.delete(form);form.dataset.requestId=newRequestId();delete form.dataset.payroll;$('.form-error',form).textContent='';field(form,'date').value=dateToday();field(form,'date').max=dateToday();fillAccountSelect(field(form,'account_id'));fillAccountSelect(field(form,'target_account_id'));
  field(form,'currency').value=state.accounts.find(a=>a.id===field(form,'account_id').value)?.currency||'CNY';updateTransaction();$('#transaction-dialog').showModal();
}
function cashChoice(form,name,account,currency,enabled){
 let select=field(form,name);
 if(!select){
  const label=document.createElement('label');
  label.textContent=name==='to_cash_position_id'?'转入现金余额':'本次使用的现金余额';
  select=document.createElement('select');select.name=name;
  label.append(select);
  (field(form,'amount')||field(form,'quantity')||field(form,'eligible_quantity')).closest('label').before(label);
 }
 const previous=select.value;
 const rows=enabled?state.positions.filter(p=>p.account_id===account&&p.currency===currency&&p.asset_class==='cash'&&p.active!==0&&p.active!==false):[];
 select.disabled=rows.length<2;select.required=!select.disabled;select.parentElement.hidden=select.disabled;
 select.replaceChildren(new Option('请选择具体现金持仓',''));
 if(select.disabled)return;
 rows.forEach((p,i)=>select.add(new Option(`${i+1}. ${p.name} · ${fmt(p.native_value)} ${currency} · ${p.quote_date||'日期待取得'}`,p.id)));
 if(rows.some(p=>p.id===previous))select.value=previous;
}
function updateTransaction() {
  const form=$('#transaction-form'), kind=field(form,'kind').value, aid=field(form,'account_id').value, curr=field(form,'currency').value;
  const trade=kind==='buy'||kind==='sell';$$('.trade-field',form).forEach(x=>x.hidden=!trade);$$('.transfer-field',form).forEach(x=>x.hidden=kind!=='transfer');
  const selected=field(form,'position_id').value;
  field(form,'position_id').innerHTML='<option value="">请选择具体持仓</option>'+state.positions.filter(p=>p.account_id===aid&&p.currency===curr&&!p.is_snapshot&&!p.amount_only&&!p.account_sync_provider&&!['cash','liability','restricted'].includes(p.asset_class)).map(p=>`<option value="${p.id}">${esc(productName(p))} · ${fmt(p.quantity,4)}份</option>`).join('');
  ['quantity','price','position_id'].forEach(k=>field(form,k).required=trade);
  if(selected&&trade)field(form,'position_id').value=selected;
  field(form,'amount').readOnly=trade;
  const recordOnly=field(form,'record_only');recordOnly.disabled=!['income','expense'].includes(kind);if(recordOnly.disabled)recordOnly.checked=false;
  const fx=field(form,'fx_rate');
  if(curr==='CNY'||fx.dataset.currency!==curr)fx.value='';
  fx.dataset.currency=curr;fx.disabled=curr==='CNY';fx.min='0.000001';
  fx.placeholder=fx.disabled?'人民币按 1 折算':state.fx[curr]?.rate?`当前保存 ${state.fx[curr].rate} · ${state.fx[curr].as_of||'日期待取得'}`:'缺少已保存的参考汇率';
  cashChoice(form,'cash_position_id',aid,curr,!recordOnly.checked);
  cashChoice(form,'to_cash_position_id',field(form,'target_account_id').value,curr,kind==='transfer');
  field(form,'target_account_id').required=kind==='transfer';
}
function formData(form) { const data=Object.fromEntries(new FormData(form));$$('input[type=checkbox]',form).forEach(el=>data[el.name]=el.checked);return data; }
async function submit(form, task) {
  if(form.getAttribute('aria-busy')==='true')return;
  const button=$('button[type=submit]',form),error=$('.form-error',form);
  if(button.disabled)return;
  const release=busyControl(button);
  form.setAttribute('aria-busy','true');error.textContent='';error.classList.add('form-feedback','status-error');
  try{await task();}catch(e){
    error.textContent=e.message;toast(e.message,'error');
    if(error.closest('dialog[open]'))error.scrollIntoView({block:'nearest'});
  }finally{form.removeAttribute('aria-busy');release();}
}

document.addEventListener('click',async event=>{
  const button=event.target.closest('button');if(!button)return;
  if(button.hasAttribute('data-adjustment-remove'))return changeAdjustment(button);
  if(button.hasAttribute('data-export-ledger'))return downloadLedger(button);
  if(button.hasAttribute('data-workspace-retry'))return withBusyButton(button,async()=>{showWorkspaceLoading();if(await refresh())toast('账本已重新读取');});
  if(button.classList.contains('close'))return button.closest('dialog').close();
  if(button.hasAttribute('data-restore-filters')&&savedHoldingFilters){
    filters=savedHoldingFilters.filters;holdingCollapsed.clear();
    savedHoldingFilters.collapsed.forEach(k=>holdingCollapsed.add(k));savedHoldingFilters=null;return holdings();
  }
  if(button.matches('#holding-clear,[data-clear-filters]')){
    filters={query:'',category:'',account:'',status:'',sort:'value'};
    holdingCollapsed.clear();holdings();resetHoldingScroll();
    return $('#holding-search').focus({preventScroll:true});
  }
  if(button.hasAttribute('data-holdings-for'))return showAffectedHoldings(button.dataset.holdingsFor,button.dataset.positionIds);
  if(button.dataset.page)return changePage(button.dataset.page,{focus:true});
  if(button.dataset.go){
    const fromHome=button.closest('#page-overview,#page-glance');
    if(button.dataset.linkAccount)connectionTarget=button.dataset.linkAccount;
    if(button.dataset.allocationView)allocationView=button.dataset.allocationView;
    if(button.hasAttribute('data-risk-priority'))allocationView='structure';
    changePage(button.dataset.go,{focus:true});
    if(button.hasAttribute('data-risk-priority')){
      const lines=$('#page-allocation .risk-lines');
      if(lines){lines.open=true;revealCard(lines,$('summary',lines));}
    }
    if(button.dataset.allocationView==='plan')revealCard($('#exposure-plan-form'),$('#exposure-plan-form [name=funding_mode]'));
    if(button.hasAttribute('data-fx-gap'))revealCard($('#fx-panel'),$('#fx-panel'));
    if(fromHome&&!button.hasAttribute('data-fx-gap')&&button.dataset.go==='data'){
      const details=$('#page-data .home-update-details');
      if(details){
       details.open=true;
       const target=$('[data-holdings-for],[data-link-account]',details)||$('summary',details);
       revealCard(details,target);
      }
    }
    return;
  }
  if(button.hasAttribute('data-holding-group')){const key=button.dataset.holdingGroup;holdingCollapsed.has(key)?holdingCollapsed.delete(key):holdingCollapsed.add(key);return updateHoldingBody();}
  if(button.hasAttribute('data-holding-expand')){holdingCollapsed.clear();return updateHoldingBody();}
  if(button.hasAttribute('data-holding-collapse')){document.querySelectorAll('[data-holding-group]').forEach(b=>holdingCollapsed.add(b.dataset.holdingGroup));return updateHoldingBody();}
  if(button.hasAttribute('data-holding-detail')){holdingsMobileDetail=!holdingsMobileDetail;return holdings();}
  if(button.id==='add-button')return state.accounts.length?openPosition():openAccount();
  if(button.dataset.edit)return openPosition(button.dataset.edit);
  if(button.dataset.editBaseline)return openPosition(button.dataset.editBaseline,true);
  if(button.dataset.remove) {
    if(button.disabled||!confirm('移除此持仓基准？它会保留校正记录，并影响当前估值。真实卖出请取消后到「收支与交易」中记录。'))return;
    return withBusyButton(button,async()=>{
      const result=await api(`/api/positions/${button.dataset.remove}`,{action:'remove'});
      await finishWrite(result,'已移除并保留基准校正记录');
    });
  }
  if(button.id==='position-resolve'){
    try{await resolvePosition();}catch(e){$('.form-error',$('#position-form')).textContent=e.message;if(/市场|歧义/.test(e.message))$('#position-advanced').open=true;}return;
  }
  if(button.id==='position-manual'){
    const f=$('#position-form');f.dataset.searchPending='';f.dataset.manualEntry=f.dataset.manualEntry==='1'?'':'1';invalidatePositionResolution('');
    $('#position-advanced').open=f.dataset.manualEntry==='1';updatePositionEntryKind();return;
  }
  if(button.id==='position-convert-fund'){
    $('#position-entry-kind').value='fund';$('#position-entry-kind').dispatchEvent(new Event('change',{bubbles:true}));field($('#position-form'),'quantity').focus();return;
  }
  if(button.id==='position-search'){
    try{await searchPositionProducts();}catch(e){$('#position-search-status').textContent=e.message;}return;
  }
  if(button.hasAttribute('data-position-candidate')){
    const release=busyControl(button);
    try{await selectPositionCandidate(Number(button.dataset.positionCandidate));}
    catch(e){$('.form-error',$('#position-form')).textContent=e.message;toast(e.message,'error');}
    finally{release();}
    return;
  }
  if(button.id==='position-use-amount'){
    try{applyPositionAmountChoice(positionAmountHint||{});}catch(e){$('.form-error',$('#position-form')).textContent=e.message;}return;
  }
  if(button.id==='position-code-to-search'){
    const f=$('#position-form'),query=field(f,'symbol').value.trim();field(f,'symbol').value='';$('#position-product-query').value=query;f.dataset.searchPending='1';invalidatePositionResolution('');updatePositionCodeHint();
    try{await searchPositionProducts();}catch(e){$('#position-search-status').textContent=e.message;}return;
  }
  if(button.id==='sync-button') {
    // The original job might still be running. Recover with a read, never another submission.
    if(button.disabled||syncSubmitting)return;
    const epoch=workspaceIdentityEpoch;
    syncSubmitting=true;renderSyncHeader();
    try{
      if(syncPollPaused()){await refresh({background:true,syncPoll:true});return;}
      await api('/api/sync',{});
      toast('正在后台更新资产，失败项会保留原值');
      state.sync={...state.sync,running:true};recordRevision++;
      setTimeout(()=>{if(epoch===workspaceIdentityEpoch&&state&&!workspaceSuspended&&syncInProgress())refresh({background:true,syncPoll:true});},500);
    }catch(e){if(epoch===workspaceIdentityEpoch)toast(e.message,'error');}
    finally{syncSubmitting=false;if(epoch===workspaceIdentityEpoch&&state)renderSyncHeader();}
    return;
  }
  const action=button.dataset.action;
  if(action==='transaction')return openTransaction();
  if(action==='account')return openAccount();
  if(action==='import') {$('#import-form').reset();$('#import-preview').textContent='';$('.form-error',$('#import-form')).textContent='';$('#commit-csv').disabled=true;csvText='';return $('#import-dialog').showModal();}
  if(action==='snapshot'){
    if(button.disabled)return;const release=busyControl(button);
    try{const result=await api('/api/snapshot',{});await finishWrite(result,'已保存今天的估值与行情日期');}
    catch(e){toast(e.message,'error');}finally{release();}
    return;
  }
  if(button.id==='preview-csv') {
    const release=busyControl(button);
    const file=$('#csv-file').files[0],form=$('#import-form');$('.form-error',form).textContent='';$('#commit-csv').disabled=true;
    try {
      if(!file)throw new Error('请先选择CSV文件');csvText=await file.text();
      const result=await api('/api/import/preview',{csv:csvText});
      $('#import-preview').innerHTML=`<div class="import-summary"><strong>识别到 ${result.count} 笔持仓</strong>${result.duplicate?' · 该文件已导入，不能重复':''}<ul>${result.rows.slice(0,15).map(p=>`<li>${esc(p.account)} · ${esc(productName(p))} · ${fmt(p.quantity,4)} × ${fmt(p.price,4)} ${esc(p.currency)}</li>`).join('')}</ul>${result.count>15?'<p>仅展示前15笔，确认后将导入全部记录。</p>':''}</div>`;
      $('#commit-csv').disabled=result.duplicate;
    }catch(e){$('.form-error',form).textContent=e.message;toast(e.message,'error');}finally{release();}return;
  }
});
document.addEventListener('compositionend',event=>{
 if(event.target.id==='holding-search'){filters.query=event.target.value;filterHoldings();}
});
document.addEventListener('input',event=>{
  const el=event.target;
  if(el.closest('#position-form')&&el.name==='symbol'){const f=$('#position-form');f.dataset.searchPending='';invalidatePositionResolution($('#position-entry-kind').value==='amount'?'':'填写完成后重新识别产品。');updatePositionCodeHint();}
  if(el.id==='position-product-query'){
    const f=$('#position-form');clearPositionSearch('输入完成后搜索并选择具体产品。');f.dataset.searchPending=el.value.trim()?'1':'';invalidatePositionResolution('');updatePositionCodeHint();
  }
  if(el.closest('#position-form')&&['unit_cost','quantity'].includes(el.name))updatePositionCost();
  if(el.id==='holding-search'&&!event.isComposing){filters.query=el.value;return filterHoldings();}
  if(el.closest('#transaction-form')&&['quantity','price'].includes(el.name)) {const f=$('#transaction-form');field(f,'amount').value=Number((Number(field(f,'quantity').value)*Number(field(f,'price').value)).toFixed(8));}
});
document.addEventListener('change',async event=>{
  const el=event.target;
  if(el.matches('[data-adjustment-category]'))return changeAdjustment(el);
  if(el.id==='holding-group'){holdingGroupMode=el.value;return filterHoldings();}
  if(['holding-account','holding-status'].includes(el.id))delete filters.positionIds;
  if(el.id==='holding-category'){filters.category=el.value;return filterHoldings();}
  if(el.id==='holding-status'){filters.status=el.value;return filterHoldings();}
  if(el.id==='holding-sort'){filters.sort=el.value;return filterHoldings();}
  if(el.id==='holding-account'){filters.account=el.value;return filterHoldings();}
  if(el.closest('#position-form')){
    if(el.id==='position-entry-kind') {const f=$('#position-form'),previous=f.dataset.currentEntryKind,name=field(f,'name').value,code=field(f,'symbol').value;f.dataset.manualEntry='';f.dataset.searchPending='';clearPositionSearch();invalidatePositionResolution('');updatePositionEntryKind(true);if(previous==='amount'&&el.value==='fund'&&name){$('#position-product-query').value=name;field(f,'symbol').value='';f.dataset.searchPending='1';updatePositionSubmit();}else if(el.value==='amount'&&code){field(f,'symbol').value=positionCodePattern.test(code)?code:'';field(f,'quote_symbol').value=field(f,'symbol').value;field(f,'name').value=name;}return;}
    if(el.id==='position-market')invalidatePositionResolution('交易市场已变化，请重新识别。');
    if(el.name==='provider'){const f=$('#position-form');f.dataset.manualEntry='1';invalidatePositionResolution('');updatePositionEntryKind();}
    if(el.name==='account_id') {const f=$('#position-form');if($('#position-entry-kind').value==='amount'){const a=state.accounts.find(x=>x.id===el.value);if(a)field(f,'currency').value=a.currency;}invalidatePositionResolution($('#position-entry-kind').value==='amount'||!field(f,'symbol').value?'':'账户已变化，请重新识别产品。');updateSnapshotOptions();}
    if(el.name==='currency')updateSnapshotOptions();
    if(['asset_class','is_snapshot','currency','account_id'].includes(el.name))updatePositionCost();
    if(el.name==='asset_class'&&['restricted','liability'].includes(el.value))field($('#position-form'),'include_allocation').checked=false;
  }
  if(el.closest('#transaction-form')&&['kind','account_id','currency','target_account_id','record_only'].includes(el.name)){
    if(el.name==='account_id'&&!el.form.dataset.payroll) {const a=state.accounts.find(x=>x.id===el.value);if(a)field($('#transaction-form'),'currency').value=a.currency;}
    updateTransaction();
  }
  if(el.id==='csv-file'){$('#commit-csv').disabled=true;$('#import-preview').textContent='';}
  if(el.id==='auto-sync'||el.id==='verify-flows') {
    const release=busyControl(el);
    try{await api('/api/settings',{[el.id==='auto-sync'?'auto_sync':'cashflows_verified']:el.checked});await refresh();toast('设置已保存');}catch(e){toast(e.message,'error');el.checked=!el.checked;}finally{release();}
  }
});
document.addEventListener('submit',event=>{
  const form=event.target, formId=form.getAttribute('id');event.preventDefault();
  if(formId==='position-form')return submit(form,()=>savePositionForm(form));
  if(formId==='transaction-form')return submit(form,async()=>{
    const data=formData(form);
    if(data.currency==='CNY')delete data.fx_rate;
    if(data.record_only){delete data.cash_position_id;delete data.to_cash_position_id;}
    const result=await api('/api/ledger',{...data,request_id:identifySubmission(form,data)});
    $('#transaction-dialog').close();await finishWrite(result,'流水已记账，请重新核对资金流完整性');
  });
  if(formId==='account-form')return submit(form,async()=>{const result=await api('/api/accounts',formData(form));$('#account-dialog').close();await finishWrite(result,'账户已创建');});
  if(formId==='import-form')return submit(form,async()=>{const result=await api('/api/import/commit',{csv:csvText,replace_snapshots:$('#replace-snapshots').checked});$('#import-dialog').close();await finishWrite(result,'持仓导入完成，重复账户快照已按选择扣除');});
});
window.addEventListener('hashchange',()=>{const page=location.hash.slice(1);if(page!==currentPage)changePage(page,{focus:true});});
// Paint a useful view while the remaining defer scripts are still downloading.
if(!state)changePage(location.hash.slice(1)||(matchMedia('(max-width: 780px)').matches?'glance':'overview'),{initial:true});
window.addEventListener('DOMContentLoaded',()=>{
 for(const dialog of $$('dialog:not([aria-label]):not([aria-labelledby])')){
  const title=$('h2',dialog);if(!title)continue;
  title.id||=dialog.id+'-title';dialog.setAttribute('aria-labelledby',title.id);
 }
 changePage(location.hash.slice(1)||'overview',{initial:true});refresh();});
async function pollWorkspace(){
  if(!state||workspaceSuspended)return;
  if(syncInProgress())return refresh({background:true,syncPoll:true});
  if($$('dialog[open]').length||['allocation','monthly','reviews','collection','connections'].includes(currentPage))return;
  const active=document.activeElement;
  if(active?.matches('input,select,textarea,[contenteditable=true]'))return;
  if(Date.now()-lastFetch>=300000)await refresh({background:true});
}
