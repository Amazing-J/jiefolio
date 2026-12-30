'use strict';
const toggle = document.getElementById('privacy-toggle');
function nextPrivacyView() {
  const target = toggle.dataset.exit === '1' ? '/' : '/privacy?mode=unit100';
  document.body.replaceChildren();
  location.replace(target + location.hash);
}
toggle.addEventListener('click', nextPrivacyView);
addEventListener('keydown', event => {
  if(event.shiftKey && event.key.toLowerCase()==='p' && !event.repeat) nextPrivacyView();
});
addEventListener('pagehide', () => document.body.replaceChildren());
addEventListener('pageshow', event => { if(event.persisted) location.reload(); });
document.addEventListener('visibilitychange', () => {
  if(document.hidden) document.body.hidden=true;
  else location.reload();
});
addEventListener('storage', () => location.reload());
