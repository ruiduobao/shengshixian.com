#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""最小本地测试站集成测试（仅标准库；全部执行，无 skip）。

真实 QA 模式：
  CTAMAP_ERRATA_QA_ROOT=<含 review-site 与冻结 changes/index.json 的根> 运行。
  例：CTAMAP_ERRATA_QA_ROOT=<local-ctamap>/work（可解析
  work/revision-view-f-20261222/review-site/ 与
  work/trace-web-20261222/demo/changes/index.json，SHA-256=7aee1de3…；
  dist 真实构建从 <local-ctamap>/git-work/web-next/dist 读取，或由 CTAMAP_ERRATA_QA_DIST 指定；
  冻结索引也可由 CTAMAP_ERRATA_QA_INDEX 指定）。真实输入只读，反例在临时副本运行。
未设置环境变量时使用明确标注的 Vite 布局夹具和合成勘误页，仍全部执行。
"""
from __future__ import annotations

import hashlib
import http.client
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.parse import urljoin, urlsplit

WEB_NEXT = Path(__file__).resolve().parents[1]
TASK_ROOT = WEB_NEXT.parent
ENV_QA_ROOT = "CTAMAP_ERRATA_QA_ROOT"
ENV_QA_DIST = "CTAMAP_ERRATA_QA_DIST"
ENV_QA_INDEX = "CTAMAP_ERRATA_QA_INDEX"
FROZEN_INDEX_SHA = "7aee1de3d453e13e9315012bd34aec7fa821f2315a57c20999562515b5693afe"
TOOL_ENTRY_PATH = WEB_NEXT / "tools" / "add_local_errata_entry.py"
TOOL_SERVE_PATH = WEB_NEXT / "tools" / "serve_local_test_site.py"
CHANGES_PATH = WEB_NEXT / "src" / "views" / "Changes.vue"
HOST_PATH_RE = re.compile(r"(?i)(?<![A-Za-z0-9])[A-Za-z]:[\\/]|@(?:work|geo_ctamap|mainline_repo|f_root|root_id)/|Users\\Administrator")


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


ENTRY = _load("local_errata_entry_r2", TOOL_ENTRY_PATH)
SERVE = _load("local_test_site_r2", TOOL_SERVE_PATH)


def sha_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def sha_file(path: Path) -> str:
    return sha_bytes(path.read_bytes())


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _looks_like_dist(path: Path) -> bool:
    return (path / "index.html").is_file() and (path / "assets").is_dir()


def _looks_like_generated(path: Path) -> bool:
    idx = path / "index.html"
    if not idx.is_file():
        return False
    text = idx.read_text(encoding="utf-8", errors="replace")
    return "研究勘误与修订本地审阅" in text and "review/EV_" in text


def _write_fixture_qa(root: Path) -> dict:
    dist = root / "dist"
    gen = root / "review-site"
    fixture_index = root / "changes" / "index.json"
    write(dist / "assets" / "index-fixture.js", "// real Vite-shaped fixture asset\nconsole.log('ctamap fixture')\n")
    write(dist / "assets" / "index-fixture.css", "body{font-family:sans-serif}\n")
    write(dist / "index.html", (
        "<!DOCTYPE html><html lang=\"zh-CN\"><head><meta charset=\"UTF-8\">"
        "<title>CTAmap · SPA 夹具</title>"
        "<script type=\"module\" crossorigin src=\"/assets/index-fixture.js\"></script>"
        "<link rel=\"stylesheet\" crossorigin href=\"/assets/index-fixture.css\">"
        "</head><body><div id=\"app\"></div></body></html>\n"
    ))
    write(fixture_index, json.dumps([
        {"id": "PUBLIC-LOCAL-FIXTURE", "year": 2024, "title": "公开事件索引本地夹具"}
    ], ensure_ascii=False) + "\n")
    write(gen / "robots.txt", "User-agent: *\nDisallow: /\n")
    write(gen / "index.html", (
        "<!doctype html><html lang='zh-CN'><head><title>CTAmap 研究勘误与修订本地审阅（非公开可检索）</title></head>"
        "<body><main id='main' class='wrap' tabindex='-1'>"
        "<h1>CTAmap 研究勘误与修订本地审阅</h1>"
        "<p>不进入公开站点、正式事件索引或公开可检索区。</p>"
        "<a href='review/EV_9000_0001/rev-fixture-a/index.html'>EV_9000_0001 已核验</a>"
        "<a href='review/EV_9000_0002/rev-fixture-b/index.html'>EV_9000_0002 字段不足</a>"
        "<p>乐山对象：文件级通过，但字段不足。</p></main></body></html>\n"
    ))
    write(gen / "review" / "EV_9000_0001" / "rev-fixture-a" / "index.html", (
        "<!doctype html><html><head><title>fixture jiaoqu verified</title></head><body><main>"
        "<h1>EV_9000_0001 已核验</h1><p>独立审签状态：已核验。</p>"
        "<p>出处：<a href='https://example.org/source'>公开来源</a></p>"
        "<a href='../../../index.html'>返回</a></main></body></html>\n"
    ))
    write(gen / "review" / "EV_9000_0002" / "rev-fixture-b" / "index.html", (
        "<!doctype html><html><head><title>fixture leshan insufficient</title></head><body><main>"
        "<h1>EV_9000_0002 乐山</h1><p>独立审签状态：文件级通过，但字段不足。</p>"
        "<p>缺结构化对象绑定字段：event_id、package_id；仅按路径前缀与文件哈希核对。</p>"
        "<a href='../../../index.html'>返回</a></main></body></html>\n"
    ))
    write(gen / "private.txt", "must-not-be-served\n")
    return {"mode": "fixture", "generated_dir": gen, "changes_index": fixture_index,
            "dist_source": dist, "root": root}


def discover_qa(tmp_root: Path) -> dict:
    env_root = os.environ.get(ENV_QA_ROOT)
    if not env_root:
        return _write_fixture_qa(tmp_root / "fixture-qa")
    root = Path(env_root).expanduser().resolve()
    if not root.is_dir():
        raise AssertionError("CTAMAP_ERRATA_QA_ROOT 不存在：%s" % root)

    gen_candidates = [root / "review-site", root / "revision-view-f-20261222" / "review-site",
                      root / "generated-errata", root]
    generated = next((p for p in gen_candidates if _looks_like_generated(p)), None)
    if generated is None:
        raise AssertionError("CTAMAP_ERRATA_QA_ROOT 下未找到真实已核勘误生成目录（review-site）")

    ci_candidates = []
    if os.environ.get(ENV_QA_INDEX):
        ci_candidates.append(Path(os.environ[ENV_QA_INDEX]).expanduser())
    ci_candidates += [
        root / "trace-web-20261222" / "demo" / "changes" / "index.json",
        root / "demo" / "changes" / "index.json",
        root / "changes" / "index.json",
        root / "frozen" / "changes" / "index.json",
        root.parent / "trace-web-20261222" / "demo" / "changes" / "index.json",
        root.parent.parent / "trace-web-20261222" / "demo" / "changes" / "index.json",
    ]
    changes_index = None
    for cand in ci_candidates:
        if cand.is_file() and sha_file(cand) == FROZEN_INDEX_SHA:
            changes_index = cand
            break
    if changes_index is None:
        raise AssertionError("未找到冻结 changes/index.json（SHA-256=%s）" % FROZEN_INDEX_SHA)

    dist_candidates = []
    if os.environ.get(ENV_QA_DIST):
        dist_candidates.append(Path(os.environ[ENV_QA_DIST]).expanduser())
    dist_candidates += [
        root / "dist", root / "web-next" / "dist",
        root.parent / "git-work" / "web-next" / "dist",
        root.parent.parent / "git-work" / "web-next" / "dist",
        root.parent.parent.parent / "git-work" / "web-next" / "dist",
    ]
    dist_source = next((p.resolve() for p in dist_candidates if _looks_like_dist(p.resolve())), None)
    if dist_source is None:
        raise AssertionError("已指定真实 QA 根但未找到实际构建；请设置 CTAMAP_ERRATA_QA_DIST")
    return {"mode": "real", "generated_dir": generated.resolve(), "changes_index": changes_index.resolve(),
            "dist_source": dist_source, "root": root}


def copy_light_dist(source: Path, dest: Path) -> list[str]:
    """轻量复制入口及 Vite 静态/动态资源依赖，不写真实 dist。"""
    index_bytes = (source / "index.html").read_bytes()
    (dest / "assets").mkdir(parents=True, exist_ok=True)
    (dest / "index.html").write_bytes(index_bytes)
    text = index_bytes.decode("utf-8", errors="replace")
    pending = [x.lstrip('/') for x in re.findall(r'''(?:src|href)=["'](/assets/[^"']+)["']''', text)]
    if not pending:
        raise AssertionError("dist/index.html 未引用 /assets 构建产物")
    dependency = re.compile(r"(/assets/|assets/|\./)([A-Za-z0-9_./-]+\.(?:js|mjs|css|svg|woff2?|ttf|png|jpe?g|webp))")
    seen = set()
    while pending:
        rel = pending.pop()
        if rel in seen:
            continue
        if not rel.startswith('assets/') or '..' in rel.split('/') or '\\' in rel:
            raise AssertionError("非法资源路径：%s" % rel)
        src = source / rel
        if src.is_symlink() or not src.is_file():
            raise AssertionError("dist 缺少被引用的构建资源：%s" % rel)
        raw = src.read_bytes()
        out = dest / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(raw)
        seen.add(rel)
        if src.suffix.lower() in ('.js', '.mjs', '.css'):
            for prefix, name in dependency.findall(raw.decode('utf-8', errors='replace')):
                candidate = (Path(rel).parent / name).as_posix() if prefix == './' else 'assets/' + name
                if '..' not in candidate.split('/') and (source / candidate).is_file():
                    pending.append(candidate)
    fav = source / "favicon.svg"
    if fav.is_file() and "/favicon.svg" in text:
        (dest / "favicon.svg").write_bytes(fav.read_bytes())
    return ['/' + rel for rel in sorted(seen)]


def start_server(dist: Path, gen: Path | None, local_test: bool, changes_index: Path):
    srv = SERVE.make_server(dist, gen, local_test, "127.0.0.1", 0, changes_index=changes_index)
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    t.start()
    return srv, srv.server_address[1], t


def stop_server(srv, t) -> None:
    srv.shutdown()
    srv.server_close()
    t.join(timeout=5)


def http_req(port: int, path: str, method: str = "GET", host: str = "127.0.0.1"):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request(method, path, headers={"Host": host})
        resp = conn.getresponse()
        body = resp.read()
        headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, headers, body
    finally:
        conn.close()


def vue_gate_http(port: int, flag: str) -> dict:
    """执行组件真实门控代码并请求测试服务器，不进行 Vue 构建。"""
    text = CHANGES_PATH.read_text(encoding='utf-8')
    gate = 'const LOCAL_RESEARCH_ERRATA_BUILD' + text.split('const LOCAL_RESEARCH_ERRATA_BUILD', 1)[1].split('\nconst PAGE_SIZE', 1)[0]
    gate = gate.replace('import.meta.env.VITE_LOCAL_RESEARCH_ERRATA', 'buildFlag')
    program = r'''
const vm = require('node:vm');
let calls = 0;
const context = {
  buildFlag: process.argv[3],
  window: {location: {protocol: 'http:', hostname: '127.0.0.1'}},
  ref: value => ({value}), AbortController,
  fetch: (path, options) => { calls++; return fetch('http://127.0.0.1:' + process.argv[2] + path, options); }
};
vm.runInNewContext(process.argv[1] + '\ncheckLocalResearchErrata().then(() => localResearchErrataLink.value)', context)
  .then(link => console.log(JSON.stringify({link, calls})))
  .catch(error => {console.error(error); process.exitCode = 1});
'''
    proc = subprocess.run(['node', '-e', program, gate, str(port), flag], capture_output=True, text=True, encoding='utf-8')
    if proc.returncode:
        raise AssertionError(proc.stderr)
    return json.loads(proc.stdout)


class LocalErrataIntegrationTests(unittest.TestCase):
    maxDiff = 800
    _tmp: tempfile.TemporaryDirectory | None = None
    qa: dict = {}

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.qa = discover_qa(Path(cls._tmp.name))

    @classmethod
    def tearDownClass(cls):
        if cls._tmp is not None:
            cls._tmp.cleanup()

    def _prepared_dist(self, tmp: Path) -> tuple[Path, list[str]]:
        dist = tmp / "dist"
        refs = copy_light_dist(self.qa["dist_source"], dist)
        return dist, refs

    def test_changes_vue_local_build_switch_loopback_accessible_link(self):
        text = CHANGES_PATH.read_text(encoding="utf-8")
        self.assertIn("import.meta.env.VITE_LOCAL_RESEARCH_ERRATA === '1'", text)
        self.assertIn("const LOCAL_RESEARCH_ERRATA_HOSTS = new Set(['127.0.0.1', 'localhost', '::1', '[::1]'])", text)
        self.assertIn("if (!LOCAL_RESEARCH_ERRATA_BUILD || typeof window === 'undefined'", text)
        self.assertIn("LOCAL_RESEARCH_ERRATA_HOSTS.has(window.location.hostname)", text)
        self.assertIn("localResearchErrataLink.value = '/research-errata/'", text)
        self.assertIn("response.headers.get('X-Local-Test-Mode') !== 'on'", text)
        self.assertIn("checkLocalResearchErrata()", text)
        self.assertIn("localResearchErrataController?.abort()", text)
        m = re.search(r"<div v-if=\"localResearchErrataLink\"[^>]*>.*?</div>", text, re.S)
        self.assertIsNotNone(m)
        block = m.group(0)
        self.assertIn('class="local-research-errata-link"', block)
        self.assertIn(':href="localResearchErrataLink"', block)
        self.assertIn(">研究勘误</a>", block)
        self.assertIn('aria-label="研究勘误（本地测试独立入口，不计入公开事件索引）"', block)
        self.assertIn("独立于公开事件索引", block)
        self.assertLess(text.index("</header>"), text.index('<div v-if="localResearchErrataLink"'))
        self.assertLess(text.index('<div v-if="localResearchErrataLink"'), text.index('class="mode-tabs"'))
        # 执行组件中的实际门控代码：构建开关、主机与服务端开关必须同时满足。
        gate = text.split("const LOCAL_RESEARCH_ERRATA_BUILD", 1)[1].split("\nconst PAGE_SIZE", 1)[0]
        gate = "const LOCAL_RESEARCH_ERRATA_BUILD" + gate
        gate = gate.replace("import.meta.env.VITE_LOCAL_RESEARCH_ERRATA", "buildFlag")
        program = r'''
const vm = require('node:vm');
const assert = require('node:assert/strict');
const source = process.argv[1];
async function check(flag, host, mode, manifest, fail = false) {
  let calls = 0;
  const context = {
    buildFlag: flag,
    window: {location: {protocol: 'http:', hostname: host}},
    ref: value => ({value}), AbortController,
    fetch: async () => {
      calls++;
      if (fail) throw new Error('offline');
      return {ok: true, headers: {get: () => mode}, json: async () => manifest};
    }
  };
  const result = await vm.runInNewContext(source + '\ncheckLocalResearchErrata().then(() => localResearchErrataLink.value)', context);
  return [result, calls];
}
(async () => {
  const valid = {mode:'local-test', local_test_only:true, loopback_only:true,
                 publish_allowed:false, entry_route:'/research-errata/'};
  assert.deepEqual(await check(undefined, '127.0.0.1', 'on', valid), ['', 0]);
  assert.deepEqual(await check('0', 'localhost', 'on', valid), ['', 0]);
  assert.deepEqual(await check('1', 'example.com', 'on', valid), ['', 0]);
  assert.deepEqual(await check('1', '127.0.0.1', 'off', valid), ['', 1]);
  assert.deepEqual(await check('1', '127.0.0.1', 'on', {...valid, publish_allowed:true}), ['', 1]);
  assert.deepEqual(await check('1', '127.0.0.1', 'on', valid, true), ['', 1]);
  assert.deepEqual(await check('1', '127.0.0.1', 'on', valid), ['/research-errata/', 1]);
  assert.deepEqual(await check('1', 'localhost', 'on', valid), ['/research-errata/', 1]);
})().catch(error => {console.error(error); process.exitCode = 1});
'''
        proc = subprocess.run(['node', '-e', program, gate], capture_output=True, text=True, encoding='utf-8')
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_entry_tool_real_vite_dist_default_off_and_manifest(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            dist, refs = self._prepared_dist(tmp)
            gen = self.qa["generated_dir"]
            ci = self.qa["changes_index"]
            before = {p.relative_to(dist).as_posix(): sha_file(p) for p in dist.rglob("*") if p.is_file()}
            before_ci = sha_file(ci)
            # 默认关闭：不写任何文件
            with self.assertRaises(ENTRY.LocalErrataError):
                ENTRY.add_entry(dist, gen, False, ci)
            self.assertFalse((dist / "research-errata").exists())
            # 生成目录不得位于 dist 内；没有内置索引时必须显式指定。
            with self.assertRaises(ENTRY.LocalErrataError):
                ENTRY.add_entry(dist, dist / "generated", True, ci)
            with self.assertRaises(ENTRY.LocalErrataError):
                ENTRY.add_entry(dist, gen, True)
            self.assertFalse((dist / "research-errata").exists())
            # 假/无标记生成目录拒绝
            badgen = tmp / "badgen"
            badgen.mkdir()
            write(badgen / "index.html", "<html>not verified errata</html>")
            with self.assertRaises(ENTRY.LocalErrataError):
                ENTRY.add_entry(dist, badgen, True, ci)
            hostile = tmp / 'hostile-copy'
            shutil.copytree(gen, hostile, symlinks=True)
            host_index = hostile / 'index.html'
            clean = host_index.read_text(encoding='utf-8')
            host_index.write_text(clean + '<script>alert(1)</script>', encoding='utf-8')
            with self.assertRaises(ENTRY.LocalErrataError):
                ENTRY.add_entry(dist, hostile, True, ci)
            host_index.write_text(clean + 'D:\\private\\secret', encoding='utf-8')
            with self.assertRaises(ENTRY.LocalErrataError):
                ENTRY.add_entry(dist, hostile, True, ci)
            self.assertFalse((dist / "research-errata").exists())

            res = ENTRY.add_entry(dist, gen, True, ci)
            self.assertTrue(res["ok"] and res["local_test_only"])
            self.assertTrue(res["public_event_index_unchanged"] and res["existing_dist_files_unchanged"])
            self.assertEqual(res["public_event_index_source"], "explicit_external")
            self.assertEqual(res["public_event_index_sha256"], before_ci)
            self.assertEqual(before_ci, sha_file(ci))
            if self.qa["mode"] == "real":
                self.assertEqual(before_ci, FROZEN_INDEX_SHA)
            self.assertTrue((dist / "research-errata" / "index.html").is_file())
            self.assertTrue((dist / "research-errata" / "manifest.json").is_file())
            self.assertFalse((dist / "changes" / "index.html").exists())
            self.assertFalse((dist / "changes" / "local-test.html").exists())
            manifest = json.loads((dist / "research-errata" / "manifest.json").read_text(encoding="utf-8"))
            entry_text = (dist / "research-errata" / "index.html").read_text(encoding="utf-8")
            self.assertEqual(manifest["mode"], "local-test")
            self.assertTrue(manifest["local_test_only"] and manifest["loopback_only"])
            self.assertFalse(manifest["publish_allowed"] or manifest["public_event_index_modified"])
            self.assertFalse(manifest["generated_dir_value_included"])
            self.assertEqual(manifest["vite_spa"], {
                "spa_route": "/changes/", "static_assets_prefix": "/assets/",
                "changes_index_route": "/changes/index.json", "dist_entry": "index.html",
                "fake_changes_pages_required": False,
            })
            self.assertEqual(manifest["public_event_index"]["path"], "/changes/index.json")
            self.assertTrue(manifest["public_event_index"]["external_not_copied"])
            self.assertEqual(manifest["public_event_index"]["before_sha256"], before_ci)
            self.assertEqual(manifest["public_event_index"]["after_sha256"], before_ci)
            self.assertEqual(len(manifest["items"]), 2)
            by_id = {x["event_id"]: x for x in manifest["items"]}
            if self.qa["mode"] == "real":
                self.assertEqual(by_id["EV_1962_0534"]["state"], "verified")
                self.assertEqual(by_id["EV_1953_0024"]["state"], "insufficient")
                self.assertEqual(by_id["EV_1953_0024"]["object_binding_missing"],
                                 ["event_id", "package_id", "revision_root", "target_rows", "target_fids"])
            else:
                self.assertEqual(by_id["EV_9000_0001"]["state"], "verified")
                self.assertEqual(by_id["EV_9000_0002"]["state"], "insufficient")
                self.assertEqual(by_id["EV_9000_0002"]["object_binding_missing"], ["event_id", "package_id"])
            self.assertTrue(any(x["state"] == "insufficient" and x.get("insufficiency_preserved")
                                for x in manifest["items"]))
            self.assertIn("本地测试模式", entry_text)
            self.assertIn("字段不足", entry_text)
            for href in [x["file"] for x in manifest["items"]]:
                self.assertIn(href, entry_text)
            manifest_text = (dist / "research-errata" / "manifest.json").read_text(encoding="utf-8")
            for text in (manifest_text, entry_text):
                self.assertNotIn(str(tmp), text)
                self.assertNotIn(str(gen), text)
                self.assertIsNone(HOST_PATH_RE.search(text) or None)
            after = {p.relative_to(dist).as_posix(): sha_file(p) for p in dist.rglob("*") if p.is_file()}
            for rel, old in before.items():
                self.assertEqual(after[rel], old, rel)
            self.assertEqual(set(after) - set(before), {"research-errata/index.html", "research-errata/manifest.json"})
            self.assertGreaterEqual(len(refs), 1)

    def test_server_real_spa_assets_frozen_index_and_whitelist_flow(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            dist, refs = self._prepared_dist(tmp)
            source = self.qa["generated_dir"]
            original_hashes = {p.relative_to(source).as_posix(): sha_file(p) for p in source.rglob('*') if p.is_file()}
            gen = tmp / 'generated-copy'
            shutil.copytree(source, gen, symlinks=True)
            ci = self.qa["changes_index"]
            write(dist / 'assets' / 'private.txt', 'must not be served')
            write(dist / 'assets' / '.private.js', 'must not be served')
            ENTRY.add_entry(dist, gen, True, ci)
            if self.qa['mode'] == 'real':
                self.assertTrue(any('Changes-' in ref and ref.endswith('.js') for ref in refs),
                                '真实 Vite 依赖图必须包含 Changes 组件资源')
            index_bytes = (dist / "index.html").read_bytes()
            ci_bytes = ci.read_bytes()
            asset_bytes = {ref: (dist / ref.lstrip("/")).read_bytes() for ref in refs}
            self.assertIn(b"<div id=\"app\"", index_bytes)

            # 1) 默认完全关闭：真实 SPA、assets、changes/index.json 正常；研究勘误 404。
            srv, port, t = start_server(dist, None, False, ci)
            try:
                st, hdr, body = http_req(port, "/changes/")
                self.assertEqual(st, 200)
                self.assertEqual(body, index_bytes)
                self.assertEqual(hdr.get("x-local-test-mode"), "off")
                self.assertIn("text/html", hdr.get("content-type", ""))
                self.assertIn("noindex", hdr.get("x-robots-tag", ""))
                self.assertEqual(vue_gate_http(port, '0'), {'link': '', 'calls': 0})
                self.assertEqual(vue_gate_http(port, '1'), {'link': '', 'calls': 1})
                for path in ("/", "/changes", "/changes/index.html"): 
                    self.assertEqual(http_req(port, path)[2], index_bytes, path)
                for ref, expected in asset_bytes.items():
                    st, ah, ab = http_req(port, ref)
                    self.assertEqual(st, 200, ref)
                    self.assertEqual(ab, expected, ref)
                    self.assertEqual(ah.get("cache-control"), "no-store")
                st, _, idx = http_req(port, "/changes/index.json")
                self.assertEqual(st, 200)
                self.assertEqual(idx, ci_bytes)
                if self.qa["mode"] == "real":
                    self.assertEqual(sha_bytes(idx), FROZEN_INDEX_SHA)
                for path in ("/research-errata/", "/research-errata/index.html", "/research-errata/manifest.json",
                             "/changes/local-test.html", "/assets/", "/assets/not-built.js",
                             "/assets/%2e%2e/index.html", "/changes/index.json/../index.json"):
                    self.assertEqual(http_req(port, path)[0], 404, path)
            finally:
                stop_server(srv, t)

            # 2) 显式 local-test + 外部生成目录：SPA 仍为真实 index.html；研究勘误独立流程。
            srv, port, t = start_server(dist, gen, True, ci)
            try:
                st, hdr, body = http_req(port, "/changes/")
                self.assertEqual(st, 200)
                self.assertEqual(body, index_bytes)  # 绝不替换为假 demo HTML
                self.assertEqual(hdr.get("x-local-test-mode"), "on")
                self.assertEqual(vue_gate_http(port, '0'), {'link': '', 'calls': 0})
                self.assertEqual(vue_gate_http(port, '1'), {'link': '/research-errata/', 'calls': 1})
                for ref, expected in asset_bytes.items():
                    st, _, ab = http_req(port, ref)
                    self.assertEqual(st, 200)
                    self.assertEqual(ab, expected)
                st, _, entry = http_req(port, "/research-errata/")
                self.assertEqual(st, 200)
                self.assertEqual(http_req(port, '/research-errata/', host='attacker.example')[0], 404)
                self.assertEqual(http_req(port, '/changes/', host='attacker.example')[0], 404)
                entry_text = entry.decode("utf-8")
                self.assertIn("本地测试模式", entry_text)
                self.assertIn("字段不足", entry_text)
                self.assertNotIn(str(source), entry_text)
                self.assertNotIn(str(gen), entry_text)
                self.assertIsNone(HOST_PATH_RE.search(entry_text))
                status, _, manifest_bytes = http_req(port, '/research-errata/manifest.json')
                self.assertEqual(status, 200)
                self.assertNotIn(str(source).encode(), manifest_bytes)
                self.assertNotIn(str(gen).encode(), manifest_bytes)
                hrefs = re.findall(r'''href=["'](review/EV_[^"']+)["']''', entry_text)
                self.assertEqual(len(hrefs), 2)
                for href in hrefs:
                    dpath = "/research-errata/" + href
                    st, _, detail = http_req(port, dpath)
                    self.assertEqual(st, 200, dpath)
                    self.assertEqual(detail, (source / href).read_bytes(), '详情须与外部生成页一致')
                    dtext = detail.decode("utf-8")
                    self.assertNotIn(str(source), dtext)
                    self.assertNotIn(str(gen), dtext)
                    self.assertIsNone(HOST_PATH_RE.search(dtext))
                    self.assertIn("../../../index.html", dtext)
                    back = urlsplit(urljoin("http://127.0.0.1:%d%s" % (port, dpath), "../../../index.html")).path
                    self.assertEqual(back, "/research-errata/index.html")
                    st, _, back_body = http_req(port, back)
                    self.assertEqual(st, 200)
                    self.assertEqual(back_body, entry)
                    if "EV_1953_0024" in href or "EV_9000_0002" in href:
                        self.assertIn("字段不足", dtext)
                        self.assertIn("缺结构化对象绑定字段", dtext)
                    else:
                        self.assertIn("已核验", dtext)
                        self.assertIn("https://", dtext)
                        if self.qa['mode'] == 'real':
                            self.assertIn('https://www.xzqh.org/old/yange/1962.htm', dtext)
                            self.assertIn('撤销广州市芳村、黄浦、江村3区，设立郊区', dtext)
                            self.assertNotIn('撤销广州市芳村、黄浦、江村3区，设立郊区。', dtext)
                            self.assertIn('1962年5月，黄埔区、江村区、芳村区合并为郊区。', dtext)
                # 目录别名不列目录，直接返回详情。
                alias = hrefs[0].rsplit("index.html", 1)[0]
                st, _, alias_body = http_req(port, "/research-errata/" + alias)
                self.assertEqual(st, 200)
                self.assertNotIn(b"Index of", alias_body)
                # 冻结/公开索引原字节不变。
                st, _, idx = http_req(port, "/changes/index.json")
                self.assertEqual(st, 200)
                self.assertEqual(idx, ci_bytes)
                # 安全反例：穿越、编码穿越、非白名单生成文件、外部目录直访、假页面、未知资源。
                blocked = [
                    "/research-errata/../index.html",
                    "/research-errata/%2e%2e/index.html",
                    "/research-errata/review/EV_9000_0001/rev-fixture-a/%2e%2e/%2e%2e/index.html",
                    "/research-errata/private.txt",
                    "/research-errata/review/",
                    "/research-errata/review/EV_1962_0534/1961-jiaoqu-remarks-isolation-r2-20261222/other.html",
                    "/changes/local-test.html", "/assets/not-built.js", "/assets/",
                    "/assets/private.txt", "/assets/.private.js",
                    "/index.html/../research-errata/index.html",
                ]
                for path in blocked:
                    st, _, b = http_req(port, path)
                    self.assertEqual(st, 404, path)
                    self.assertNotIn(b"Index of", b)
                # 篡改白名单生成文件 -> SHA 不匹配即 404。
                target = gen / hrefs[0]
                orig = target.read_bytes()
                try:
                    target.write_bytes(orig + b"tampered")
                    self.assertEqual(http_req(port, "/research-errata/" + hrefs[0])[0], 404)
                finally:
                    target.write_bytes(orig)
                self.assertEqual(http_req(port, "/research-errata/" + hrefs[0])[0], 200)
            finally:
                stop_server(srv, t)

            # 篡改清单以暴露其他文件、或改动入口后，服务拒绝启动。
            manifest_path = dist / 'research-errata' / 'manifest.json'
            manifest_bytes = manifest_path.read_bytes()
            forged = json.loads(manifest_bytes)
            forged['whitelist'][0]['file'] = 'private.txt'
            forged['whitelist'][0]['route'] = '/research-errata/private.txt'
            manifest_path.write_text(json.dumps(forged), encoding='utf-8')
            with self.assertRaises(SERVE.LocalSiteError):
                SERVE.build_routes(dist, gen, True, ci)
            manifest_path.write_bytes(manifest_bytes)
            entry_path = dist / 'research-errata' / 'index.html'
            entry_bytes = entry_path.read_bytes()
            entry_path.write_bytes(entry_bytes + b'tampered')
            with self.assertRaises(SERVE.LocalSiteError):
                SERVE.build_routes(dist, gen, True, ci)
            entry_path.write_bytes(entry_bytes)

            # 索引变化/缺失时不回退到假 Changes 页面或其他文件。
            other_index = tmp / 'other-index.json'
            other_index.write_bytes(ci_bytes + b' ')
            with self.assertRaises(SERVE.LocalSiteError):
                SERVE.build_routes(dist, gen, True, other_index)
            with self.assertRaises(SERVE.LocalSiteError):
                SERVE.build_routes(dist, gen, True, None)

            # 3) 非回环 / 默认关闭组合被拒绝。
            with self.assertRaises(SERVE.LocalSiteError):
                SERVE.make_server(dist, gen, True, "0.0.0.0", 0, changes_index=ci)
            with self.assertRaises(SERVE.LocalSiteError):
                SERVE.make_server(dist, gen, False, "127.0.0.1", 0, changes_index=ci)
            with self.assertRaises(SERVE.LocalSiteError):
                SERVE.make_server(dist, None, True, "127.0.0.1", 0, changes_index=ci)
            self.assertEqual(original_hashes,
                             {p.relative_to(source).as_posix(): sha_file(p) for p in source.rglob('*') if p.is_file()})

    def test_qa_sources_contract_and_inputs(self):
        self.assertIn(self.qa["mode"], ("real", "fixture"))
        gen_idx = (self.qa["generated_dir"] / "index.html").read_text(encoding="utf-8")
        self.assertIn("研究勘误与修订本地审阅", gen_idx)
        self.assertTrue((self.qa["dist_source"] / "index.html").is_file())
        self.assertTrue((self.qa["dist_source"] / "assets").is_dir())
        if self.qa["mode"] == "real":
            self.assertEqual(sha_file(self.qa["changes_index"]), FROZEN_INDEX_SHA)
            self.assertIn("EV_1962_0534", gen_idx)
            self.assertIn("EV_1953_0024", gen_idx)
            leshan = (self.qa["generated_dir"] / "review" / "EV_1953_0024" /
                      "leshan-1954-1955-parent-code-portable-candidate" / "index.html").read_text(encoding="utf-8")
            self.assertIn("独立审签状态：文件级通过，但字段不足", leshan)
        # 集成到完整 web-next 时允许其他组件存在；仅检查本测试所需文件。
        for required in (CHANGES_PATH, TOOL_ENTRY_PATH, TOOL_SERVE_PATH, Path(__file__)):
            self.assertTrue(required.is_file(), str(required))


if __name__ == "__main__":
    unittest.main(verbosity=2)
