/* Kept outside Vue's mount tree so hydration and router links stay untouched. */
(() => {
  'use strict';
  let navigation;
  let queued = false;
  function refresh() {
    queued = false;
    const path = location.pathname.toLowerCase();
    const article = !/(?:^|\/)crowd(?:\/|$)/.test(path) &&
      !/(?:^|\/)404(?:\.html|\/|$)/.test(path) &&
      !!document.querySelector('.page .articleInfo-wrap') &&
      !!document.querySelector('.page .content-wrapper > .theme-vdoing-content');
    document.documentElement.classList.toggle('ctamap-legacy-reading', article);
    if (article && !navigation) {
      navigation = document.createElement('nav');
      navigation.className = 'ctamap-legacy-nav';
      navigation.setAttribute('aria-label', '新版地图集快捷入口');
      navigation.innerHTML = '<span>CTAmap</span><a href="/">新站首页</a><a href="/atlas/">年度地图</a><a href="/download/">数据下载</a>';
      document.body.appendChild(navigation);
    }
    if (navigation) navigation.hidden = !article;
  }
  function schedule() {
    if (!queued) {
      queued = true;
      requestAnimationFrame(refresh);
    }
  }
  function start() {
    refresh();
    new MutationObserver(schedule).observe(document.body, { childList: true, subtree: true });
    window.addEventListener('popstate', schedule);
    window.addEventListener('hashchange', schedule);
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start, { once: true });
  else start();
})();
