/* Optional Twikoo loader for the generated legacy mirror. */
(function () {
  'use strict';
  var host = window.location.hostname.toLowerCase();
  if (host !== 'www.shengshixian.com' && host !== 'shengshixian.com') return;
  if (window.__ctamapTwikooLoader) return;

  // An existing Twikoo script, global or widget belongs to the original site.
  // Do not compete with its own initialization and route handling.
  function hasOriginal() {
    if (window.twikoo || document.querySelector('#tcomment, #twikoo, .twikoo')) return true;
    var scripts = document.querySelectorAll('script[src]');
    for (var i = 0; i < scripts.length; i++) {
      if (!scripts[i].hasAttribute('data-ctamap-twikoo-loader') &&
          /twikoo/i.test(scripts[i].getAttribute('src') || '')) return true;
    }
    return false;
  }
  if (hasOriginal()) return;
  window.__ctamapTwikooLoader = true;

  var root = null;
  var library = null;
  var activePath = null;
  var busy = false;
  var scheduled = false;
  var failed = false;

  function allowed(path) {
    return path === '/en/' || path === '/blog/' ||
      /^\/pages\/[^/]+\/$/.test(path) || /^\/en\/pages\/[^/]+\/$/.test(path);
  }
  function removeRoot() {
    if (root && root.parentNode) root.parentNode.removeChild(root);
    root = null;
    activePath = null;
  }
  function loadLibrary() {
    if (library) return library;
    library = new Promise(function (resolve, reject) {
      var script = document.createElement('script');
      script.src = 'https://cdn.jsdelivr.net/npm/twikoo@1.5.9/dist/twikoo.all.min.js';
      script.onload = function () { resolve(window.twikoo); };
      script.onerror = reject;
      document.head.appendChild(script);
    });
    return library;
  }
  function schedule() {
    if (scheduled) return;
    scheduled = true;
    setTimeout(function () { scheduled = false; refresh(); }, 0);
  }
  function refresh() {
    if (busy || failed) return;
    var path = window.location.pathname;
    if (!allowed(path)) { removeRoot(); return; }
    if (activePath === path && root && root.isConnected) return;
    // Another integration might have appeared since this loader started.
    if (!library && hasOriginal()) { failed = true; return; }
    busy = true;
    loadLibrary().then(function (twikoo) {
      path = window.location.pathname;
      if (!allowed(path)) { removeRoot(); return; }
      removeRoot();
      root = document.createElement('div');
      root.id = 'ctamap-twikoo-root';
      (document.querySelector('.page') || document.querySelector('main') || document.body).appendChild(root);
      activePath = path;
      if (!twikoo || typeof twikoo.init !== 'function') throw new Error('Twikoo unavailable');
      return twikoo.init({
        envId: 'https://twikoo.shengshixian.com/',
        el: '#ctamap-twikoo-root',
        path: path,
        lang: 'zh-CN'
      });
    }).catch(function (error) {
      failed = true;
      removeRoot();
      console.error('Twikoo could not be loaded', error);
    }).then(function () {
      busy = false;
      if (!failed && window.location.pathname !== activePath) schedule();
    });
  }
  ['pushState', 'replaceState'].forEach(function (name) {
    var original = window.history[name];
    window.history[name] = function () {
      var result = original.apply(this, arguments);
      schedule();
      return result;
    };
  });
  window.addEventListener('popstate', schedule);
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', schedule);
  else schedule();
}());
