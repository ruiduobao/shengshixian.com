import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from legacy_comments import response_headers, rewrite_local_html
from install_legacy_twikoo import install, TAG, SOURCE


class LegacyCommentProtectionTests(unittest.TestCase):
    def test_article_paths_have_mandatory_network_barriers(self):
        for host in ("localhost", "LOCALHOST", "127.0.0.1"):
            for path in ("/pages/abc123/", "/en/pages/abc123/", "/pages/abc123/?x=1", "/en/", "/blog/"):
                with self.subTest(host=host, path=path):
                    headers = response_headers(path, host)
                    self.assertEqual(headers["Content-Security-Policy"],
                                     "connect-src 'self'; form-action 'self'")
                    self.assertEqual(headers["Cache-Control"], "no-store")
                    self.assertIn(b"legacy-comment-notice", rewrite_local_html(
                        b"<html><head></head><body></body></html>", path, host))

    def test_other_origins_and_paths_are_untouched(self):
        html = b"<html><head></head><body>article</body></html>"
        for path, host in (("/pages/abc/", "example.com"),
                           ("/pages/abc/", "localhost.evil.test"),
                           ("/en/pages/abc/", "[::1]"),
                           ("/legacy/pages/abc/", "localhost"),
                           ("/pages-other/abc/", "localhost"),
                           ("/en/pages-other/abc/", "localhost"),
                           ("https://example.com/pages/abc/", "localhost"),
                           ("//example.com/pages/abc/", "localhost"),
                           ("/article.html", "localhost")):
            with self.subTest(path=path, host=host):
                self.assertEqual(response_headers(path, host), {})
                self.assertEqual(rewrite_local_html(html, path, host), html)

    def test_notice_is_injected_once_and_retains_original_bytes(self):
        html = b"<!doctype html><html><HEAD><title>\xe6\xb5\x8b\xe8\xaf\x95</title></HEAD><body>text</body></html>"
        out = rewrite_local_html(html, "/pages/abc/", "localhost")
        self.assertIn(b"legacy-comment-notice", out)
        self.assertTrue(out.endswith(b"</HEAD><body>text</body></html>"))
        self.assertEqual(rewrite_local_html(out, "/pages/abc/", "localhost"), out)

    def test_document_without_head_gets_notice(self):
        html = b"<p>Article</p>"
        self.assertTrue(rewrite_local_html(html, "/en/pages/abc/", "127.0.0.1").endswith(html))

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the notice script")
    def test_link_tracks_actual_article_path_after_spa_navigation(self):
        html = rewrite_local_html(b"<head></head>", "/pages/abc/", "localhost")
        script = html.split(b"<script>", 1)[1].split(b"</script>", 1)[0].decode("ascii")
        harness = r'''
const assert = require('assert');
let link;
const document = {
  readyState: 'complete',
  getElementById: () => null,
  createTextNode: x => x,
  createElement: tag => {
    const element = {setAttribute() {}, appendChild() {}, addEventListener(event, fn) { this[event] = fn; }};
    if (tag === 'a') link = element;
    return element;
  },
  body: {appendChild() {}}
};
const window = {location: {pathname: '/pages/abc123/'}};
''' + script + r'''
assert.strictEqual(link.href, 'https://www.shengshixian.com/pages/abc123/#tcomment');
window.location.pathname = '/en/pages/xyz/';
link.click();
assert.strictEqual(link.href, 'https://www.shengshixian.com/en/pages/xyz/#tcomment');
window.location.pathname = '/en/'; link.click();
assert.strictEqual(link.href, 'https://www.shengshixian.com/en/#tcomment');
window.location.pathname = '/blog/'; link.click();
assert.strictEqual(link.href, 'https://www.shengshixian.com/blog/#tcomment');
'''
        subprocess.run([shutil.which("node"), "-e", harness], check=True)


class LoaderTests(unittest.TestCase):
    def test_installer_is_repeatable_and_copies_exact_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'legacy'
            root.mkdir()
            page = root / 'index.html'
            original = b'<html><head></head><body>entry</body></html>'
            page.write_bytes(original)
            self.assertEqual(install(root), (1, 1))
            self.assertEqual(page.read_bytes(), original.replace(b'</head>', TAG + b'</head>'))
            self.assertEqual((root / 'assets/ctamap-legacy-comments/twikoo.js').read_bytes(), SOURCE.read_bytes())
            self.assertEqual(install(root), (1, 0))

    @unittest.skipUnless(shutil.which('node'), 'Node.js is needed for the offline browser mock')
    def test_domain_gate_existing_twikoo_and_thread_paths(self):
        harness = r'''
const vm = require('vm'), fs = require('fs'), assert = require('assert');
const source = fs.readFileSync(0, 'utf8');
function make(host, existing) {
  let calls = [], loads = [], listeners = {};
  const page = {appendChild(el) {el.parentNode = this; el.isConnected = true;},
                removeChild(el) {el.parentNode = null; el.isConnected = false;}};
  const window = {location: {hostname: host, pathname: '/pages/abc/'},
    history: {pushState(state, title, url) {window.location.pathname = url;},
              replaceState(state, title, url) {window.location.pathname = url;}},
    addEventListener(name, cb) {listeners[name] = cb;}};
  const doc = {readyState: 'complete', body: page,
    querySelector(selector) {return selector === '.page' ? page : null;},
    querySelectorAll() {return existing ? [{hasAttribute: () => false, getAttribute: () => 'https://cdn.example/twikoo.all.min.js'}] : [];},
    createElement(tag) {return {tagName: tag, isConnected: false};},
    head: {appendChild(script) {loads.push(script.src); window.twikoo = {init(options) {calls.push(options); return Promise.resolve();}}; script.onload();}}};
  vm.runInNewContext(source, {window, document: doc, Promise, setTimeout, console});
  return {window, calls, loads, listeners};
}
const wait = () => new Promise(resolve => setTimeout(resolve, 15));
(async function () {
  for (const host of ['localhost', '127.0.0.1', 'evil.example', 'www.shengshixian.com.evil']) {
    const x = make(host, false); await wait(); assert.strictEqual(x.loads.length, 0); assert.strictEqual(x.calls.length, 0);
  }
  for (const host of ['www.shengshixian.com', 'shengshixian.com']) {
    let x = make(host, true); await wait(); assert.strictEqual(x.loads.length, 0); assert.strictEqual(x.calls.length, 0);
    x = make(host, false); await wait();
    assert.deepStrictEqual(x.loads, ['https://cdn.jsdelivr.net/npm/twikoo@1.5.9/dist/twikoo.all.min.js']);
    const routes = ['/en/pages/xyz/', '/en/', '/blog/'];
    for (const route of routes) { x.window.history.pushState(null, '', route); await wait(); }
    assert.deepStrictEqual(x.calls.map(c => c.path), ['/pages/abc/', ...routes]);
    assert(x.calls.every(c => c.envId === 'https://twikoo.shengshixian.com/'));
    x.window.history.pushState(null, '', '/other/'); await wait();
    assert.strictEqual(x.calls.length, 4);
    x.window.location.pathname = '/pages/back/'; x.listeners.popstate(); await wait();
    assert.strictEqual(x.calls[4].path, '/pages/back/');
  }
})().catch(err => { console.error(err); process.exitCode = 1; });
'''
        subprocess.run([shutil.which('node'), '-e', harness], input=SOURCE.read_bytes(), check=True)


if __name__ == "__main__":
    unittest.main()
