'use strict';
function glancePage(){
 const a=state.advice||{},pending=valuationMissing();
 const card=(title,content)=>`<article class="panel glance-card"><h2>${title}</h2>${content}</article>`;
 const net=pending?missingValuationMarkup():`<strong class="glance-amount">${money(state.total)}</strong><p>可配置资产　${money(state.exposure_allocation.total)}</p>`;
 const change=pending||a.month_change==null?'<p>待补齐可比估值</p>':`<strong class="${profitClass(a.month_change)}">${signMoney(a.month_change)}</strong><p>较 ${esc(a.month_baseline)} · 含资金流${a.month_incomplete?' · 非完整月':''}</p>`;
 updateViewHTML('#page-glance',`<div class="glance-grid">
  ${card('净资产 · 人民币',net+'<button class="text-button" data-go="overview">查看完整总览 →</button>')}
  ${card('配置与风控',riskMarkup())}
  ${card('未来 30 天',eventMarkup(true))}
  ${card('数据新鲜度',homeAssetUpdateMarkup(state.asset_update_summary))}
  ${card('本月净资产变化',change+'<button class="text-button" data-go="reviews">查看复盘 →</button>')}
 </div>`);
}

document.addEventListener('DOMContentLoaded', () => {
  const menu = document.getElementById('mobile-menu-button');
  const toggle = open => {
    menu.setAttribute('aria-expanded', String(open));
    document.body.classList.toggle('mobile-menu-open', open);
  };
  menu.addEventListener('click', () => toggle(menu.getAttribute('aria-expanded') !== 'true'));
  document.querySelector('#main-nav').addEventListener('click', () => toggle(false));
  document.addEventListener('keydown', event => { if (event.key === 'Escape') toggle(false); });
  document.querySelector('#mobile-access-button').addEventListener('click', () => {
    document.querySelector('#mobile-access-content').textContent =
      '本机仅允许回环地址。跨设备访问需管理员配置安全的 HTTPS 入口。登录后可在网址末尾加 #glance 进入速览。';
    document.querySelector('#mobile-access-dialog').showModal();
  });
});
