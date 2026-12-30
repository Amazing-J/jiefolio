"use strict";
let setupMode=false,registerMode=false,registrationEnabled=false,inviteEnabled=false;
const el=id=>document.getElementById(id);
async function authRequest(path,body){
 const response=await fetch(path,{method:body===undefined?'GET':'POST',credentials:'same-origin',cache:'no-store',headers:{'Content-Type':'application/json','X-JieFolio-App':'1'},...(body===undefined?{}:{body:JSON.stringify(body)})});
 const data=await response.json();if(!response.ok)throw Error(data.error||'登录服务暂不可用');return data;
}
// 无书签时由工作台按账本状态决定进入建账还是总览。
function enterWorkspace(){location.replace('/'+location.hash);}
function renderMode(){
 const creating=setupMode||registerMode;
 el('login-title').textContent=setupMode?'设置个人账号':registerMode?'注册你的账号':'欢迎回来';
 el('login-description').textContent=setupMode?'先设置管理员账号，再进入资产工作台。':registerMode?'创建独立的空账本；你的账户和资产只属于你。':'登录后查看和管理你的全部资产。';
 el('confirm-label').hidden=!creating;el('password-confirm').required=creating;el('password-help').hidden=!creating;
 el('password').autocomplete=creating? 'new-password' : 'current-password';el('password').minLength=creating?12:1;
 el('login-submit').textContent=setupMode?'设置账号并进入':registerMode?'注册并创建空账本':'登录';
 const needsInvite=registerMode&&!registrationEnabled;
 el('invite-label').hidden=!needsInvite;el('invite-code').required=needsInvite;el('invite-code').value='';
 el('register-toggle').hidden=setupMode||!(registrationEnabled||inviteEnabled);
 el('register-toggle').textContent=registerMode?'已有账号？登录':registrationEnabled?'没有账号？注册':'使用邀请码注册';
 el('login-error').textContent='';el('password').value='';el('password-confirm').value='';
}
el('register-toggle').addEventListener('click',()=>{registerMode=!registerMode;renderMode();});
el('toggle-password').addEventListener('click',()=>{const visible=el('password').type==='password';el('password').type=visible?'text':'password';el('toggle-password').textContent=visible?'隐藏':'显示';el('toggle-password').setAttribute('aria-label',visible?'隐藏密码':'显示密码');el('toggle-password').setAttribute('aria-pressed',String(visible));});
el('login-form').addEventListener('submit',async e=>{
 e.preventDefault();el('login-error').textContent='';
 if((setupMode||registerMode)&&el('password').value!==el('password-confirm').value){el('login-error').textContent='两次输入的密码不一致';return;}
 const button=el('login-submit');button.disabled=true;button.textContent='正在处理…';
 const body={username:el('username').value,password:el('password').value};
 if(registerMode&&!registrationEnabled)body.invite_code=el('invite-code').value.trim();
 try{await authRequest(setupMode?'/api/auth/setup':registerMode?'/api/auth/register':'/api/auth/login',body);el('password').value='';el('password-confirm').value='';el('invite-code').value='';enterWorkspace();}
 catch(error){el('login-error').textContent=error.message;el('password').value='';el('password-confirm').value='';}
 finally{button.disabled=false;button.textContent=setupMode?'设置账号并进入':registerMode?'注册并创建空账本':'登录';}
});
(async()=>{try{
 const s=await authRequest('/api/auth/status');if(s.authenticated)return enterWorkspace();
 if(s.demo){
  el('login-title').textContent='合成演示 · Synthetic demo';
  el('login-description').textContent='多币种虚构组合与演示策略。退出服务后所有数据清除。';
  const launch=document.createElement('button');launch.id='demo-login';launch.className='submit';launch.textContent='进入演示账本';
  launch.onclick=async()=>{launch.disabled=true;try{await authRequest('/api/auth/login',{});enterWorkspace();}catch(error){launch.disabled=false;el('login-error').textContent=error.message;}};
  el('login-description').after(launch);return;
 }
 setupMode=!s.initialized;registrationEnabled=s.registration_enabled;inviteEnabled=s.invite_registration_enabled;
 if(setupMode&&!s.setup_allowed){el('login-title').textContent='等待管理员设置';el('login-description').textContent='首次设置需要在运行服务的设备上完成';el('remote-setup').hidden=false;return;}
 el('login-form').hidden=false;el('username').value='';renderMode();el('username').focus();
 if(sessionStorage.getItem('jiefolio-password-changed')){sessionStorage.removeItem('jiefolio-password-changed');el('login-message').hidden=false;el('login-message').textContent='密码已修改，请使用新密码登录。';}
 }catch(error){el('login-description').textContent='暂时无法连接登录服务，请确认资产服务正在运行。';el('login-error').textContent=error.message;}
})();
