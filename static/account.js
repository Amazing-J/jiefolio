"use strict";
async function personalStatus(){
 const session=await api('/api/auth/status');
 if(!session.authenticated){
  if(session.initialized===false&&!workspaceViewerId)return null;
  clearWorkspacePrivateState();location.replace('/login');return null;
 }
 if((session.viewer_id??null)!==workspaceViewerId){viewerChanged();return null;}
 return session;
}
document.addEventListener('click',async e=>{
 const button=e.target.closest('button');
 if(button?.id==='personal-account-button')return withBusyButton(button,async()=>{
  const s=await personalStatus();if(!s)return;
  $('#personal-username').textContent=s.username;
  $('#personal-role').textContent=s.role==='admin'?'管理员':'用户';
  $('#admin-user-panel').hidden=s.demo||s.role!=='admin';
  $('#personal-password-form').closest('details').hidden=!!s.demo;
  if(!s.demo&&s.role==='admin')await loadAdminUsers();
  $('#personal-password-form').reset();$('#personal-password-error').textContent='';
  const dialog=$('#personal-account-dialog');
  dialog.showModal();
  // Disabling the opener during the read cleared native focus restoration.
  if(dialog.open)dialog.addEventListener('close',()=>{
   if(!dialog.open&&button.isConnected&&!button.disabled&&button.getClientRects().length)button.focus({preventScroll:true});
  },{once:true});
 });
 if(button?.id==='personal-logout')return withBusyButton(button,async()=>{
  await api('/api/auth/logout',{});clearWorkspacePrivateState();location.replace('/login');
 });
});
document.addEventListener('submit',async e=>{
 if(e.target.id!=='personal-password-form')return;e.preventDefault();
 const form=e.target,button=$('button[type=submit]',form),error=$('#personal-password-error');error.textContent='';
 if(form.elements.new_password.value!==form.elements.confirm_password.value){error.textContent='两次输入的新密码不一致';return;}
 if(button.disabled)return;
 const release=busyControl(button);
 try{await api('/api/auth/password',{current_password:form.elements.current_password.value,new_password:form.elements.new_password.value});form.reset();clearWorkspacePrivateState();sessionStorage.setItem('jiefolio-password-changed','1');location.replace('/login');}
 catch(e){error.textContent=e.message;toast(e.message,'error');form.elements.current_password.value='';}
 finally{release();}
});
// A native modal makes even a fixed, high-z-index sibling inert. Stack the
// notice above open editors without closing them or replacing their drafts.
const workspaceNotice=$('#workspace-session-status');
const workspaceMask=document.createElement('dialog');
workspaceMask.id='workspace-session-mask';
workspaceMask.setAttribute('aria-label','登录状态');
workspaceMask.setAttribute('closedby','none');
let workspaceFocus=null,workspaceHiddenDuringCheck=false;
function suspendWorkspace(){
 if(!state||workspaceSuspended)return;
 workspaceFocus=document.activeElement;
 workspaceSuspended=true;
 document.documentElement.classList.add('session-checking');
 document.body.append(workspaceMask);
 workspaceMask.append(workspaceNotice);
 workspaceMask.showModal();
}
function hideWorkspace(){
 workspaceHiddenDuringCheck=true;
 suspendWorkspace();
}
function removeWorkspaceMask(){
 if(!workspaceMask.isConnected)return;
 document.body.prepend(workspaceNotice);
 workspaceMask.close();
 workspaceMask.remove();
}
function restoreWorkspaceSession(retry=false){
 if(!state||workspaceRequests.signal.aborted||workspaceCheck||document.hidden)return workspaceCheck;
 if(!retry&&$('[data-workspace-session-retry]',workspaceNotice))return;
 suspendWorkspace();
 workspaceNotice.innerHTML='<p>正在确认登录状态…</p>';
 workspaceMask.focus({preventScroll:true});
 workspaceCheck=(async()=>{
  try{
   // A reply from before another tab switch cannot unlock the page on return.
   do{
    workspaceHiddenDuringCheck=false;
    const session=await personalStatus();
    // An unauthenticated single-user server serves /state with a null viewer.
    if(workspaceRequests.signal.aborted||(!session&&workspaceViewerId)||document.hidden)return;
   }while(workspaceHiddenDuringCheck);
   removeWorkspaceMask();
   workspaceSuspended=false;
   document.documentElement.classList.remove('session-checking');
   if(workspaceFocus?.isConnected&&workspaceFocus!==document.activeElement)workspaceFocus.focus({preventScroll:true});
   workspaceFocus=null;
  }catch{
   if(workspaceRequests.signal.aborted)return;
   workspaceNotice.innerHTML='<div><p>暂未确认登录状态，请检查连接后重试。</p><button type="button" class="button" data-workspace-session-retry>重新确认</button></div>';
   $('[data-workspace-session-retry]',workspaceNotice).focus({preventScroll:true});
  }finally{workspaceCheck=null;}
 })();
 return workspaceCheck;
}
window.addEventListener('pagehide',hideWorkspace);
window.addEventListener('pageshow',e=>{if(e.persisted)restoreWorkspaceSession();});
window.addEventListener('focus',()=>{if(!document.hidden)restoreWorkspaceSession();});
document.addEventListener('visibilitychange',()=>{if(document.hidden)hideWorkspace();else restoreWorkspaceSession();});
window.addEventListener('workspace:clear-private',()=>{
 workspaceFocus=null;
 // The caller empties all dialogs next, then redirects or writes a switch notice.
 removeWorkspaceMask();
 workspaceNotice.innerHTML='<div><p>已关闭账本，正在返回登录页面…</p><a class="button" href="/login">返回登录</a></div>';
});
// A late response must not open another top-layer view over the retry button.
document.addEventListener('beforetoggle',e=>{
 if(workspaceSuspended&&e.newState==='open'&&e.target!==workspaceMask&&e.target.matches('dialog,[popover]'))e.preventDefault();
},true);
for(const name of ['click','submit','keydown','cancel','pointerdown'])window.addEventListener(name,e=>{
 if(!workspaceSuspended)return;
 e.stopImmediatePropagation();
 if(e.target.closest?.('#workspace-session-status')){
  if(name==='click'&&e.target.closest('[data-workspace-session-retry]'))restoreWorkspaceSession(true);
  if(e.key!=='Escape')return;
 }
 e.preventDefault();
},true);

const inviteStatuses={active:'可使用',used:'已使用',revoked:'已撤销',expired:'已过期'};
function adminInviteRow(invite){
 const active=invite.status==='active',used=invite.status==='used';
 const time=new Date((used?invite.used_at:invite.expires_at)*1000).toLocaleString('zh-CN',{dateStyle:'medium',timeStyle:'short'});
 const detail=used?`${invite.used_username} 于 ${time} 使用`:`${time} 到期`;
 return `<div class="mini-row"><span><strong>${esc(invite.code_hint)}</strong>
  <span class="pill ${active?'blue':''}">${esc(inviteStatuses[invite.status])}</span> ${esc(invite.note)}
  <span class="help">${esc(detail)}</span></span>
  ${active?`<button type="button" class="button small" data-revoke-invite="${esc(invite.id)}" data-busy-key="revoke:${esc(invite.id)}">撤销</button>`:''}</div>`;
}
function clearInviteCode(){
 const result=$('#admin-invite-result');
 if(!result)return;
 clearTimeout(copyReset);$('#admin-copy-invite').textContent='复制';
 result.hidden=true;delete result.dataset.id;
 $('#admin-invite-code').textContent='';
}
async function loadAdminUsers(){
 const d=await api('/api/auth/admin/users',{});
 $('#admin-users').innerHTML=d.users.map(u=>`<div class="mini-row"><span>${esc(u.username)} · ${u.role==='admin'?'管理员':'用户'} · ${u.active?'已启用':'已停用'}</span>${u.role==='admin'?'':`<button type="button" class="button small" data-user-status="${esc(u.id)}" data-busy-key="status:${esc(u.id)}" data-user-active="${u.active?'0':'1'}">${u.active?'停用':'启用'}</button>`}</div>`).join('');
 const invites=d.invites||[],shown=$('#admin-invite-result').dataset.id;
 if(shown&&!invites.some(i=>i.id===shown&&i.status==='active'))clearInviteCode();
 $('#admin-invites').innerHTML=invites.map(adminInviteRow).join('')||'<span class="help">暂无邀请码</span>';
 lockPendingActions($('#admin-user-panel'));
}
$('#personal-account-dialog').addEventListener('close',()=>{
 clearInviteCode();
 $$('#admin-user-panel form').forEach(form=>form.reset());
 $$('#admin-user-panel [role="status"]').forEach(el=>adminMessage(el,''));
});
function adminMessage(el,text,error=false){
 el.textContent=text;el.classList.toggle('form-error',error);
}
let copyReset;
$('#admin-copy-invite').addEventListener('click',e=>withBusyButton(e.currentTarget,async()=>{
 const button=e.currentTarget,message=$('#admin-invite-message');
 const result=$('#admin-invite-result'),id=result.dataset.id;
 if(!id)return;
 clearTimeout(copyReset);button.textContent='复制';
 try{
  await navigator.clipboard.writeText($('#admin-invite-code').textContent);
  if(result.dataset.id!==id)return;
  button.textContent='已复制 ✓';
  copyReset=setTimeout(()=>button.textContent='复制',2000);
  adminMessage(message,'邀请码已复制');toast('邀请码已复制');
 }catch{
  if(result.dataset.id!==id)return;
  adminMessage(message,'无法自动复制，请选中邀请码手动复制。',true);toast('请选中邀请码手动复制','error');
 }
}));
$('#admin-user-panel').addEventListener('submit',async e=>{
 e.preventDefault();
 const form=e.target,button=$('button[type=submit]',form),invite=form.id==='admin-invite-form';
 const message=$(invite?'#admin-invite-message':'#admin-create-message');
 if(button.disabled)return;
 const release=busyControl(button);adminMessage(message,'');
 try{
  if(invite){
   const result=await api('/api/auth/admin/invites',{note:$('#admin-invite-note').value,expires_days:Number($('#admin-invite-days').value)});
   if(!$('#personal-account-dialog').open)return;
   clearInviteCode();$('#admin-invite-code').textContent=result.code;
   $('#admin-invite-result').dataset.id=result.id;
   $('#admin-invite-result').hidden=false;
  }else{
   const user=await api('/api/auth/admin/members/create',{username:$('#admin-username').value,password:$('#admin-password').value});
   adminMessage(message,`已创建普通用户 ${user.username}`);
  }
  form.reset();toast(invite?'邀请码已生成，请及时复制':'普通用户已创建');
  await loadAdminUsers();
 }catch(error){adminMessage(message,error.message,true);toast(error.message,'error');}
 finally{release();}
});
$('#admin-invites').addEventListener('click',async e=>{
 const button=e.target.closest('[data-revoke-invite]');
 if(!button)return;
 const message=$('#admin-invite-message');
 return withBusyButton(button,async()=>{
  try{
   await api('/api/auth/admin/invites/revoke',{invite_id:button.dataset.revokeInvite});
   if($('#admin-invite-result').dataset.id===button.dataset.revokeInvite)clearInviteCode();
   adminMessage(message,'邀请码已撤销');toast('邀请码已撤销');
   await loadAdminUsers();
  }catch(error){adminMessage(message,error.message,true);throw error;}
 });
});
document.addEventListener('click',e=>{
 const button=e.target.closest('[data-user-status]');
 if(!button)return;
 return withBusyButton(button,async()=>{
  await api('/api/auth/admin/status',{user_id:button.dataset.userStatus,active:button.dataset.userActive==='1'});
  await loadAdminUsers();
  toast('用户登录权限已更新');
 });
});
