"use strict";
// Keep labels, icons and accessible names intact. A live render may change
// availability while the request is outstanding (e.g. a background sync).
const pendingControls=new WeakMap();
// A row can disappear and return during a write. All instances of the same
// action share its lifetime, but each restores its own rendered availability.
const pendingActions=new Map();
function lockPendingActions(root){
 if(!pendingActions.size)return;
 for(const button of root.querySelectorAll('[data-busy-key]')){
  const releases=pendingActions.get(button.dataset.busyKey);
  if(releases&&!pendingControls.has(button))releases.add(busyControl(button));
 }
}
function busyControl(control){
 const lock={disabled:control.disabled};
 pendingControls.set(control,lock);
 control.disabled=true;control.setAttribute('aria-busy','true');
 return (disabled=lock.disabled)=>{
  if(pendingControls.get(control)!==lock)return;
  pendingControls.delete(control);
  control.removeAttribute('aria-busy');
  control.disabled=disabled||(typeof workspaceRequests!=='undefined'&&workspaceRequests.signal.aborted);
 };
}
async function withBusyButton(button,task){
 const key=button.dataset.busyKey;
 if(button.disabled||pendingControls.has(button)||pendingActions.has(key))return;
 const releases=new Set([busyControl(button)]);
 if(key){
  pendingActions.set(key,releases);
  lockPendingActions(document);
 }
 try{return await task();}
 catch(error){toast(error.message,'error');}
 finally{
  if(key)pendingActions.delete(key);
  for(const release of releases)release();
 }
}

// Reconcile server-rendered markup in place. Keep the user's reading/interaction state.
function liveNodeKey(node){
 if(node.nodeType!==1)return null;
 if(node.id)return 'id:'+node.id;
 if(node.dataset.liveKey)return 'key:'+node.dataset.liveKey;
 if(node.dataset.busyKey)return 'action:'+node.dataset.busyKey;
 if(node.dataset.chartKey)return node.tagName+':chart:'+node.dataset.chartKey;
 if(node.dataset.lineDate)return node.tagName+':date:'+node.dataset.lineDate;
 if(node.tagName==='DETAILS')return 'details:'+node.querySelector('summary')?.textContent;
 return null;
}
function reconcileLiveNode(current,next){
 if(current.nodeType!==1){if(current.nodeValue!==next.nodeValue)current.nodeValue=next.nodeValue;return;}
 if(current.matches('.chart-tooltip,.chart-crosshair'))return;
 const focused=current===document.activeElement;
 const pending=pendingControls.get(current);
 if(pending)pending.disabled=next.disabled;
 const preserveOpen=current.tagName==='DETAILS';
 const runtimeClasses=['chart-active','chart-engaged','touch-open'].filter(c=>current.classList.contains(c));
 for(const a of [...current.attributes]){
  if(pending&&(a.name==='disabled'||a.name==='aria-busy'))continue;
  if((preserveOpen&&a.name==='open')||a.name==='data-touch-pinned'||(focused&&['value','checked','selected'].includes(a.name)))continue;
  if(!next.hasAttribute(a.name))current.removeAttribute(a.name);
 }
 for(const a of [...next.attributes]){
  if(pending&&(a.name==='disabled'||a.name==='aria-busy'))continue;
  if((preserveOpen&&a.name==='open')||(focused&&['value','checked','selected'].includes(a.name)))continue;
  if(current.getAttribute(a.name)!==a.value)current.setAttribute(a.name,a.value);
 }
 runtimeClasses.forEach(c=>current.classList.add(c));
 // Empty placeholders are populated by a second renderer or asynchronous response.
 if(next.hasAttribute('data-live-retain')&&!next.childNodes.length)return;
 if(current.matches('.chart-tooltip,.chart-crosshair')||focused&&current.matches('textarea,select'))return;
 reconcileLiveChildren(current,next);
 if(!focused){
  if(current.tagName==='INPUT'){if(current.value!==next.value)current.value=next.value;current.checked=next.checked;}
  if(current.tagName==='TEXTAREA'&&current.value!==next.value)current.value=next.value;
  if(current.tagName==='SELECT'&&current.value!==next.value)current.value=next.value;
 }
}
function reconcileLiveChildren(parent,next){
 const original=[...parent.childNodes],used=new Set(),keyed=new Map(original.map(n=>[liveNodeKey(n),n]).filter(([k])=>k));
 let cursor=parent.firstChild;
 for(const desired of [...next.childNodes]){
  const key=liveNodeKey(desired);
  let node=key?keyed.get(key):null;
  if(node&&(used.has(node)||node.nodeType!==desired.nodeType||node.nodeName!==desired.nodeName))node=null;
  if(!node&&!key)node=original.find(n=>!used.has(n)&&!liveNodeKey(n)&&n.nodeType===desired.nodeType&&n.nodeName===desired.nodeName);
  if(!node){node=desired.cloneNode(true);parent.insertBefore(node,cursor);}
  else{if(node!==cursor)parent.insertBefore(node,cursor);reconcileLiveNode(node,desired);}
  used.add(node);cursor=node.nextSibling;
 }
 for(const n of original)if(!used.has(n))n.remove();
}
function updateViewHTML(target,markup){
 const root=typeof target==='string'?document.querySelector(target):target;if(!root)return;
 const x=window.scrollX,y=window.scrollY;
 const scrollers=[...root.querySelectorAll('.table-wrap,[data-preserve-scroll]')].map(el=>({el,x:el.scrollLeft,y:el.scrollTop}));
 const next=document.createElement('template');next.innerHTML=markup;
 const trends=[...root.querySelectorAll('.interactive-line-chart')].map(chart=>({
  chart,active:chart.querySelector('.chart-active[data-line-marker]')?.dataset.lineMarker,
  hit:chart.querySelector('.line-hit[tabindex="0"]')
 }));
 reconcileLiveChildren(root,next.content);
 lockPendingActions(root);
 for(const {chart,active,hit} of trends){
  if(!chart.isConnected){if(typeof trendResize!=='undefined')trendResize.unobserve(chart.querySelector('.trend'));continue;}
  if(hit&&chart.contains(hit)){
   for(const point of chart.querySelectorAll('.line-hit'))point.setAttribute('tabindex',point===hit?'0':'-1');
   if(active!=null)showLineDetail(hit);
  }else if(active!=null)hideLineDetail(chart);
 }
 if(typeof trendResize!=='undefined')for(const svg of root.querySelectorAll('.interactive-line-chart svg')){
  trendResize.observe(svg);fitTrendLabels(svg);
 }
 for(const s of scrollers)if(s.el.isConnected&&(s.el.scrollLeft!==s.x||s.el.scrollTop!==s.y))s.el.scrollTo({left:s.x,top:s.y,behavior:"instant"});
 if(window.scrollX!==x||window.scrollY!==y)window.scrollTo({left:x,top:y,behavior:'instant'});
}
