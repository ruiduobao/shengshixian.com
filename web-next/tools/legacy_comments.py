"""Protect locally served legacy HTML from writing to the production Twikoo.

Integration: for every HTML document response, including /pages/... and
/en/pages/..., pass its URL path and the validated request hostname to *both*
functions. Send every returned header and
serve the rewritten bytes, recalculating Content-Length afterwards. Bind the
server to loopback and reject untrusted Host headers; hostname must be the
hostname only, without a port, exactly as validated by the server. Never apply
this module when publishing static files. CSP is required; HTML rewriting
alone is not a security boundary. SPA navigation keeps the document's CSP.

The connect-src restriction also blocks other cross-origin fetch/XHR/WebSocket
connections from these local documents. The normal link to the original site
is a navigation and is not blocked. No production data is requested here.
"""

import re
from urllib.parse import urlsplit


_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1"})
_MARKER = b'<!-- legacy-local-comments-protection -->'
_HEAD_END = re.compile(br"</head\s*>", re.IGNORECASE)


def _applies(path, hostname):
    if not isinstance(hostname, str) or hostname.lower() not in _LOCAL_HOSTS:
        return False
    if not isinstance(path, str):
        return False
    try:
        parsed = urlsplit(path)
    except ValueError:
        return False
    # Accept origin-form request targets only, never an absolute URL.
    return not parsed.scheme and not parsed.netloc and (
        parsed.path in ("/en/", "/blog/")
        or parsed.path.startswith("/pages/") or parsed.path.startswith("/en/pages/")
    )


def response_headers(path, hostname):
    """Return mandatory protection headers for a validated local HTML request."""
    if not _applies(path, hostname):
        return {}
    return {
        "Content-Security-Policy": "connect-src 'self'; form-action 'self'",
        "Cache-Control": "no-store",
    }


_NOTICE = rb'''<!-- legacy-local-comments-protection -->
<style>
#tcomment, #twikoo { display: none !important; }
#legacy-comment-notice { position: fixed; z-index: 2147483647; bottom: 1rem; right: 1rem; max-width: 24rem; padding: .75rem 1rem; background: #fff; color: #222; border: 1px solid #777; border-radius: .4rem; box-shadow: 0 2px 10px #0003; font: 14px/1.5 sans-serif; }
#legacy-comment-notice a { color: #0759a6; text-decoration: underline; }
</style>
<script>
(function () {
  function showNotice() {
    if (document.getElementById('legacy-comment-notice')) return;
    var box = document.createElement('aside');
    box.id = 'legacy-comment-notice';
    box.setAttribute('aria-label', '\u672c\u5730\u8bc4\u8bba\u63d0\u793a');
    box.appendChild(document.createTextNode('\u672c\u5730\u9884\u89c8\u4e0d\u52a0\u8f7d\u6216\u63d0\u4ea4\u8bc4\u8bba\u3002 '));
    var link = document.createElement('a');
    link.textContent = '\u524d\u5f80\u539f\u7ad9\u6587\u7ae0\u8bc4\u8bba';
    function updateLink() {
      var path = window.location.pathname;
      if (path !== '/en/' && path !== '/blog/' && path.indexOf('/pages/') !== 0 && path.indexOf('/en/pages/') !== 0) path = '/';
      link.href = 'https://www.shengshixian.com' + path + '#tcomment';
    }
    updateLink();
    link.addEventListener('click', updateLink);
    box.appendChild(link);
    document.body.appendChild(box);
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', showNotice);
  else showNotice();
}());
</script>
'''


def rewrite_local_html(html_bytes, path, hostname):
    """Add a local notice to legacy HTML; send response_headers too."""
    if not _applies(path, hostname) or _MARKER in html_bytes:
        return html_bytes
    match = _HEAD_END.search(html_bytes)
    if not match:
        # A visible warning is still preferable for unusual generated HTML.
        return _NOTICE + html_bytes
    return html_bytes[:match.start()] + _NOTICE + html_bytes[match.start():]
