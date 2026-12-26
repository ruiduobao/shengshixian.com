#!/usr/bin/env python3
"""Synthetic local mock regression tests for ctamap_r2_release_publish.py.

Adapted from the local mock-only tests in the old F external candidate
(native-map-r2-release-candidate-13d7848-20261219/tests,
test_publish_tools.py blob e19fcc20bcdfd9dc371b265b92653baf2c136f90 and
test_publish_advanced.py blob 4cd3df344e6233fcffe4b90163860e733e7dd998).

No network, no real credentials, no real bucket writes. A local loopback HTTP
server emulates the narrow Cloudflare REST R2 objects surface. Pages-binding
tool tests and external-fixture tests are intentionally not included.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

TOOL_PATH = Path(
    os.environ.get("CTAMAP_PUBLISH_TOOL")
    or (Path(__file__).resolve().parent / "ctamap_r2_release_publish.py")
)
WORK_ROOT = Path(
    os.environ.get("CTAMAP_TEST_WORK_DIR")
    or (Path(tempfile.gettempdir()) / "ctamap-r2-mock-tests")
)


def load_tool(path: Path):
    spec = importlib.util.spec_from_file_location("ctamap_r2_release_publish_under_test", str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


r2pub = load_tool(TOOL_PATH)


def sha(b):
    return hashlib.sha256(b).hexdigest()


def make_temp_dir(label):
    base = WORK_ROOT / "test-artifacts"
    base.mkdir(parents=True, exist_ok=True)
    path = base / f"{label}-{int(time.time() * 1000)}-{os.getpid()}"
    path.mkdir(parents=True, exist_ok=True)
    return path


class StateServer:
    """Generic loopback HTTP server with pluggable request handler function."""

    def __init__(self, handler_fn):
        self.handler_fn = handler_fn
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                return

            def _handle(self, method):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                status, headers, resp_body = outer.handler_fn(method, self.path, dict(self.headers), body)
                self.send_response(status)
                headers = dict(headers or {})
                if "Content-Length" not in headers and "content-length" not in headers:
                    headers["Content-Length"] = str(len(resp_body or b""))
                for k, v in headers.items():
                    self.send_header(k, str(v))
                self.end_headers()
                if method != "HEAD":
                    self.wfile.write(resp_body or b"")

            def do_GET(self):
                self._handle("GET")

            def do_PUT(self):
                self._handle("PUT")

            def do_PATCH(self):
                self._handle("PATCH")

            def do_POST(self):
                self._handle("POST")

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.port = self.httpd.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *args):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)

    def url(self, path):
        return self.base + path


class FakeR2Backend:
    def __init__(self, api_prefix, account="89db0aeba81a33381ec2474cb24140c9", bucket="ctamap-native-map-prod"):
        self.lock = threading.Lock()
        self.prefix = api_prefix.rstrip("/")
        self.account = account
        self.bucket = bucket
        self.objects = {}
        self.calls = []
        self.faults = []

    def seed(self, key, data):
        if isinstance(data, str):
            data = data.encode()
        with self.lock:
            self.objects[key] = bytes(data)

    def add_fault(self, fault):
        with self.lock:
            self.faults.append(dict(fault))

    def clear_faults(self):
        with self.lock:
            self.faults.clear()

    def put_calls(self):
        with self.lock:
            return [c for c in self.calls if c["method"] == "PUT"]

    def get_calls(self):
        with self.lock:
            return [c for c in self.calls if c["method"] == "GET"]

    def _pop_fault(self, op, key):
        for idx, fault in enumerate(self.faults):
            if fault.get("op") != op:
                continue
            if fault.get("key") not in (None, "*", key):
                continue
            fault = dict(fault)
            if int(fault.get("count", 1)) <= 1:
                self.faults.pop(idx)
            else:
                fault["count"] = int(fault.get("count", 1)) - 1
                self.faults[idx] = fault
            return fault
        return None

    def handle(self, method, raw_path, headers, body):
        parsed = urllib.parse.urlparse(raw_path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        if self.prefix and not path.startswith(self.prefix):
            return 404, {"Content-Type": "application/json"}, b'{"success":false,"errors":[{"code":10000,"message":"bad path"}]}'
        path_no_prefix = path[len(self.prefix):] if self.prefix else path
        expected_prefix = f"/accounts/{self.account}/r2/buckets/{self.bucket}/objects"
        if not path_no_prefix.startswith(expected_prefix):
            return 404, {"Content-Type": "application/json"}, b'{"success":false,"errors":[{"code":10000,"message":"not found"}]}'
        tail = path_no_prefix[len(expected_prefix):]
        with self.lock:
            if method == "GET" and tail == "":
                prefix = (query.get("prefix") or [""])[0]
                per_page = int((query.get("per_page") or ["1000"])[0])
                per_page = max(1, min(per_page, 1000))
                cursor = int((query.get("cursor") or ["0"])[0] or "0")
                keys = sorted(k for k in self.objects if k.startswith(prefix))
                page = keys[cursor:cursor + per_page]
                truncated = cursor + per_page < len(keys)
                result = []
                for k in page:
                    data = self.objects[k]
                    result.append({
                        "key": k,
                        "size": len(data),
                        "etag": '"' + hashlib.md5(data).hexdigest() + '"',
                        "last_modified": "2026-12-19T00:00:00Z",
                        "http_metadata": {"contentType": "application/json"},
                    })
                self.calls.append({"method": "GET", "path": raw_path, "op": "list", "prefix": prefix, "returned": len(page)})
                payload = {
                    "success": True,
                    "result": result,
                    "result_info": possible_result_info(truncated, cursor + per_page, per_page),
                    "errors": [],
                }
                return 200, {"Content-Type": "application/json"}, json.dumps(payload).encode()
            if tail.startswith("/"):
                key = urllib.parse.unquote(tail[1:])
                if method == "GET":
                    self.calls.append({"method": "GET", "path": raw_path, "op": "get", "key": key})
                    fault = self._pop_fault("GET", key)
                    if key not in self.objects:
                        err = {"success": False, "errors": [{"code": 10007, "message": "object not found"}], "result": None}
                        return 404, {"Content-Type": "application/json"}, json.dumps(err).encode()
                    data = self.objects[key]
                    if fault and fault.get("mode") == "corrupt":
                        data = bytes([data[0] ^ 0xFF]) + data[1:] if data else b"\x00"
                    return 200, {
                        "Content-Type": "application/octet-stream",
                        "ETag": '"' + hashlib.md5(self.objects[key]).hexdigest() + '"',
                    }, data
                if method == "PUT":
                    self.calls.append({"method": "PUT", "path": raw_path, "op": "put", "key": key, "bytes": len(body)})
                    fault = self._pop_fault("PUT", key)
                    if fault:
                        mode = fault.get("mode")
                        if mode == "fail":
                            status = int(fault.get("status", 503))
                            hdr = {"Content-Type": "application/json"}
                            if fault.get("retry_after") is not None:
                                hdr["Retry-After"] = str(fault["retry_after"])
                            return status, hdr, json.dumps({"success": False, "errors": [{"code": 10000, "message": "synthetic fault"}]}).encode()
                        if mode == "commit_then_500":
                            self.objects[key] = bytes(body)
                            return 500, {"Content-Type": "application/json"}, b'{"success":false,"errors":[{"code":10000,"message":"synthetic post-commit failure"}]}'
                    self.objects[key] = bytes(body)
                    payload = {"success": True, "result": {"key": key, "size": len(body),
                                                          "etag": '"' + hashlib.md5(body).hexdigest() + '"'}, "errors": []}
                    return 200, {"Content-Type": "application/json", "ETag": '"' + hashlib.md5(body).hexdigest() + '"'}, json.dumps(payload).encode()
            return 404, {"Content-Type": "application/json"}, b'{"success":false,"errors":[{"code":10000,"message":"unsupported"}]}'


def possible_result_info(truncated, next_cursor, per_page):
    info = {"is_truncated": truncated, "per_page": per_page}
    if truncated:
        info["cursor"] = str(next_cursor)
    return info


def write_env_fixture(root, secret="fixture-secret-default-keep", extra=None):
    p = root / "env-fixture.env"
    vals = {
        "CLOUDFLARE_ACCOUNT_ID": "89db0aeba81a33381ec2474cb24140c9",
        "CLOUDFLARE_API_TOKEN": "fixture-token-not-a-real-secret",
        "GITHUB_CLIENT_SECRET": secret,
        "GITHUB_CLIENT_ID": "fixture-client-id",
        "AUTH_ORIGIN": "https://auth.example.invalid",
        "PUBLIC_ORIGIN": "https://shengshixian.com",
    }
    if extra:
        vals.update(extra)
    p.write_text("\n".join(f"{k}={v}" for k, v in vals.items()) + "\n", encoding="utf-8")
    return p


def make_release_fixture(root, version="full-1949-2026-macau-composed-v1", extra_files=None, fail_manifest_sha=False):
    version_root = root / version
    version_root.mkdir(parents=True, exist_ok=True)
    data = {
        "native-features/shards/1949/province/all.json": b'{"year":1949,"features":[]}',
        "native-features/chunks/1949/county/130000/0.json": b'{"chunk":0,"data":"fixture-chunk"}',
    }
    if extra_files:
        data.update(extra_files)
    files_meta = []
    for key in sorted(data):
        p = version_root / key
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data[key])
        files_meta.append({"key": key, "bytes": len(data[key]), "sha256": sha(data[key])})
    # Root index and full registry use the real contract shape.
    root_index_bytes = b'{"version":"fixture","years":{}}'
    (version_root / "native-features" / "index.json").write_bytes(root_index_bytes)
    root_index_ref = {"key": "native-features/index.json", "bytes": len(root_index_bytes), "sha256": sha(root_index_bytes)}
    registry_obj = {
        "schema": "ctamap-native-full-scope-registry-v1",
        "firstYear": 1949,
        "lastYear": 2026,
        "levels": ["province", "prefecture", "county"],
        "years": {},
        "rootIndex": root_index_ref,
    }
    registry_bytes = json.dumps(registry_obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    (version_root / ".native-features-full-scope-registry.json").write_bytes(registry_bytes)
    registry_ref = {"key": ".native-features-full-scope-registry.json",
                    "bytes": len(registry_bytes), "sha256": sha(registry_bytes)}
    manifest = {
        "schemaVersion": 1,
        "format": "ctamap-native-features",
        "scope": "full-national",
        "fullCoverage": True,
        "coverage": {"complete": True, "fullCoverage": True},
        "entryIndex": root_index_ref,
        "fullScopeRegistry": registry_ref,
        "files": files_meta + [dict(root_index_ref)],
    }
    manifest_bytes = json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    manifest_path = version_root / ".native-features-manifest.json"
    manifest_path.write_bytes(manifest_bytes)
    compose_plan = {
        "schema": "macau-overlay-to-full-domain-compose-plan-v1",
        "planDigest": "b" * 64,
        "fixture_only": True,
        "status": "test_fixture",
        "affectedYears": [1995, 1996, 1997, 1998, 1999],
        "versionRoot": str(version_root),
        "stagingRoot": str(version_root) + ".staging",
    }
    compose_plan_path = root / "compose-plan-fixture.json"
    compose_plan_path.write_text(json.dumps(compose_plan), encoding="utf-8")
    compose_sha = hashlib.sha256(compose_plan_path.read_bytes()).hexdigest()
    return {
        "version": version,
        "version_root": version_root,
        "manifest_path": manifest_path,
        "manifest": manifest,
        "compose_plan_path": compose_plan_path,
        "compose_plan_sha": compose_sha,
        "registry_bytes": registry_bytes,
        "registry_sha": sha(registry_bytes),
        "root_index_bytes": root_index_bytes,
        "data_keys": sorted(data),
        "files_meta": files_meta,
    }


class R2PublishToolTests(unittest.TestCase):
    def _build_fixture_plan(self, label, extra_files=None):
        root = make_temp_dir(label)
        fx = make_release_fixture(root, extra_files=extra_files)
        state = root / "state"
        plan = r2pub.build_plan(
            fx["manifest_path"], fx["version_root"], fx["version"],
            "ctamap-native-map-prod", fx["compose_plan_path"], fx["compose_plan_sha"],
            None, state,
        )
        return root, fx, state, plan

    def test_plan_locks_contract_and_compose_version(self):
        root, fx, state, plan = self._build_fixture_plan("plan-lock")
        self.assertEqual(plan["version"], fx["version"])
        self.assertEqual(plan["compose_plan"]["sha256"], fx["compose_plan_sha"])
        self.assertTrue(plan["root_contract"]["present"])
        self.assertTrue(plan["root_contract"]["fullCoverage"])
        self.assertEqual(plan["root_contract"]["full_registry_sha256"], fx["registry_sha"])
        self.assertEqual(plan["pages_env_plan"]["NATIVE_FULL_SCOPE_REGISTRY_SHA256"], fx["registry_sha"])
        keys = [e["key"] for e in plan["entries"]]
        self.assertIn(".native-features-manifest.json", keys)
        self.assertIn(".native-features-full-scope-registry.json", keys)
        self.assertIn("native-features/index.json", keys)
        self.assertEqual(plan["totals"]["activation_keys_ordered"][-1], "native-features/index.json")
        self.assertEqual(plan["totals"]["max_object_bytes"], max(e["bytes"] for e in plan["entries"]))
        self.assertFalse(plan["notes"]["rest_api_has_cas"])
        self.assertTrue((state / "plan.json").is_file())

    def test_wrong_compose_plan_sha_rejected(self):
        root = make_temp_dir("bad-plan-sha")
        fx = make_release_fixture(root)
        with self.assertRaises(r2pub.PublishError) as cm:
            r2pub.build_plan(fx["manifest_path"], fx["version_root"], fx["version"],
                             "ctamap-native-map-prod", fx["compose_plan_path"],
                             "0" * 64, None, root / "state")
        self.assertEqual(cm.exception.code, "compose_plan_sha_mismatch")

    def test_local_sha_mismatch_rejected(self):
        root = make_temp_dir("bad-local-sha")
        fx = make_release_fixture(root)
        # Corrupt a data file after manifest generation.
        victim = fx["version_root"] / fx["data_keys"][0]
        victim.write_bytes(victim.read_bytes() + b"x")
        with self.assertRaises(r2pub.PublishError) as cm:
            r2pub.build_plan(fx["manifest_path"], fx["version_root"], fx["version"],
                             "ctamap-native-map-prod", fx["compose_plan_path"],
                             fx["compose_plan_sha"], None, root / "state")
        self.assertIn(cm.exception.code, ("local_size_mismatch", "local_sha_mismatch"))

    def test_create_readback_progress_and_skip(self):
        root, fx, state, plan = self._build_fixture_plan("create-skip")
        env_file = write_env_fixture(root)
        backend = FakeR2Backend("/client/v4")
        with StateServer(backend.handle) as srv:
            api_base = srv.url("/client/v4")
            receipt = r2pub.execute_upload(plan, env_file, api_base, state, min_put_interval=0, max_attempts=3, retry_base_delay=0.005)
            self.assertTrue(receipt["ok"])
            self.assertEqual(receipt["counts"]["uploaded_this_run"], len(plan["entries"]))
            self.assertTrue((state / "progress.json").is_file())
            self.assertTrue((state / "events.jsonl").is_file())
            prog = json.loads((state / "progress.json").read_text(encoding="utf-8"))
            self.assertTrue(prog["complete"])
            self.assertTrue(prog["root_activation_complete"])
            for e in plan["entries"]:
                self.assertTrue(prog["objects"][e["key"]]["readback_verified"])
            # All objects present with exact manifest content.
            for e in plan["entries"]:
                self.assertEqual(sha(backend.objects[e["key"]]), e["sha256"])
            put_order = [c["key"] for c in backend.put_calls()]
            data_keys = {e["key"] for e in plan["entries"] if not e["activation"]}
            activation_order = [c for c in put_order if c not in data_keys]
            self.assertTrue(data_keys.isdisjoint(set(activation_order)))
            self.assertEqual(activation_order[-1], "native-features/index.json")
            self.assertIn(".native-features-full-scope-registry.json", activation_order)
            # Readback GETs occurred for every uploaded object after PUT.
            get_keys = [c["key"] for c in backend.get_calls() if c.get("op") == "get"]
            for e in plan["entries"]:
                self.assertIn(e["key"], get_keys)

            # Second run: everything skipped with matching full preflight digest compare.
            puts_before = len(backend.put_calls())
            receipt2 = r2pub.execute_upload(plan, env_file, api_base, state, min_put_interval=0, max_attempts=3, retry_base_delay=0.005)
            self.assertTrue(receipt2["ok"])
            self.assertEqual(receipt2["counts"]["uploaded_this_run"], 0)
            self.assertEqual(len(backend.put_calls()), puts_before)
            # Read-only verify passes.
            vrec = r2pub.verify_remote(plan, env_file, api_base, state, verify_all_sha=True)
            self.assertTrue(vrec["ok"])
            self.assertEqual(vrec["remote"]["objects"], len(plan["entries"]))

    def test_failure_restart_resume_does_not_duplicate_existing(self):
        root, fx, state, plan = self._build_fixture_plan("resume-fail")
        env_file = write_env_fixture(root)
        backend = FakeR2Backend("/client/v4")
        fail_key = "native-features/shards/1949/province/all.json"
        backend.add_fault({"op": "PUT", "key": fail_key, "mode": "fail", "status": 503, "count": 99})
        with StateServer(backend.handle) as srv:
            api_base = srv.url("/client/v4")
            with self.assertRaises(r2pub.PublishError) as cm:
                r2pub.execute_upload(plan, env_file, api_base, state, min_put_interval=0, max_attempts=2, retry_base_delay=0.005)
            self.assertEqual(cm.exception.code, "r2_put_retries_exhausted")
            prog = json.loads((state / "progress.json").read_text(encoding="utf-8"))
            self.assertFalse(prog.get("complete", False))
            self.assertEqual(prog["objects"]["native-features/chunks/1949/county/130000/0.json"]["status"], "uploaded")
            self.assertNotIn("native-features/index.json", backend.objects)
            puts_first = len(backend.put_calls())
            self.assertGreaterEqual(puts_first, 2)

            backend.clear_faults()
            # Resume: must skip the already verified object (no extra PUT for it), finish roots.
            receipt = r2pub.execute_upload(plan, env_file, api_base, state, min_put_interval=0, max_attempts=2, retry_base_delay=0.005)
            self.assertTrue(receipt["ok"])
            put_keys_after = [c["key"] for c in backend.put_calls()[puts_first:]]
            self.assertNotIn("native-features/chunks/1949/county/130000/0.json", put_keys_after)
            self.assertIn(fail_key, put_keys_after)
            self.assertEqual(backend.put_calls()[-1]["key"], "native-features/index.json")
            self.assertIn("native-features/index.json", backend.objects)

    def test_restart_refuses_conflicting_existing_object_without_overwrite(self):
        root, fx, state, plan = self._build_fixture_plan("conflict-restart")
        env_file = write_env_fixture(root)
        backend = FakeR2Backend("/client/v4")
        # Existing matching object and a conflicting object with the same key but different bytes.
        first_key = "native-features/shards/1949/province/all.json"
        conflict_key = "native-features/chunks/1949/county/130000/0.json"
        backend.seed(first_key, (fx["version_root"] / first_key).read_bytes())
        conflict_bytes = b'{"conflict":"do-not-overwrite"}'
        backend.seed(conflict_key, conflict_bytes)
        with StateServer(backend.handle) as srv:
            api_base = srv.url("/client/v4")
            with self.assertRaises(r2pub.PublishError) as cm:
                r2pub.execute_upload(plan, env_file, api_base, state, min_put_interval=0, max_attempts=2, retry_base_delay=0.005)
            self.assertIn(cm.exception.code, ("existing_remote_conflict", "existing_remote_digest_conflict"))
            self.assertEqual(len(backend.put_calls()), 0)
            self.assertEqual(backend.objects[conflict_key], conflict_bytes)

    def test_unexpected_remote_object_refused(self):
        root, fx, state, plan = self._build_fixture_plan("unexpected-remote")
        env_file = write_env_fixture(root)
        backend = FakeR2Backend("/client/v4")
        backend.seed("some/unexpected/key.json", b"keep-me")
        with StateServer(backend.handle) as srv:
            with self.assertRaises(r2pub.PublishError) as cm:
                r2pub.execute_upload(plan, env_file, srv.url("/client/v4"), state, min_put_interval=0, max_attempts=1, retry_base_delay=0.001)
            self.assertEqual(cm.exception.code, "unexpected_remote_objects")
            self.assertEqual(len(backend.put_calls()), 0)
            self.assertEqual(backend.objects["some/unexpected/key.json"], b"keep-me")

    def test_corrupt_readback_blocks_root_activation(self):
        root, fx, state, plan = self._build_fixture_plan("readback-corrupt")
        env_file = write_env_fixture(root)
        backend = FakeR2Backend("/client/v4")
        target = "native-features/shards/1949/province/all.json"
        backend.add_fault({"op": "GET", "key": target, "mode": "corrupt", "count": 1})
        with StateServer(backend.handle) as srv:
            with self.assertRaises(r2pub.PublishError) as cm:
                r2pub.execute_upload(plan, env_file, srv.url("/client/v4"), state, min_put_interval=0, max_attempts=2, retry_base_delay=0.005)
            self.assertEqual(cm.exception.code, "readback_mismatch")
            self.assertNotIn("native-features/index.json", backend.objects)
            self.assertNotIn(".native-features-full-scope-registry.json", backend.objects)
            prog = json.loads((state / "progress.json").read_text(encoding="utf-8"))
            self.assertFalse(prog.get("root_activation_complete", False))

    def test_retry_backoff_and_ambiguous_commit_recovered(self):
        root, fx, state, plan = self._build_fixture_plan("retry-ambiguous")
        env_file = write_env_fixture(root)
        backend = FakeR2Backend("/client/v4")
        key1 = "native-features/shards/1949/province/all.json"
        key2 = "native-features/chunks/1949/county/130000/0.json"
        backend.add_fault({"op": "PUT", "key": key1, "mode": "fail", "status": 429, "retry_after": 0, "count": 1})
        backend.add_fault({"op": "PUT", "key": key2, "mode": "commit_then_500", "count": 1})
        with StateServer(backend.handle) as srv:
            receipt = r2pub.execute_upload(plan, env_file, srv.url("/client/v4"), state,
                                           min_put_interval=0, max_attempts=3, retry_base_delay=0.005)
            self.assertTrue(receipt["ok"])
            puts_key1 = [c for c in backend.put_calls() if c["key"] == key1]
            self.assertEqual(len(puts_key1), 2)
            puts_key2 = [c for c in backend.put_calls() if c["key"] == key2]
            self.assertEqual(len(puts_key2), 1)  # recovered by digest check, no blind second PUT
            prog = json.loads((state / "progress.json").read_text(encoding="utf-8"))
            self.assertTrue(prog["objects"][key2].get("ambiguous_recovered"))
            self.assertTrue(prog["complete"])

    def test_single_writer_lock_blocks_second_upload(self):
        root, fx, state, plan = self._build_fixture_plan("writer-lock")
        env_file = write_env_fixture(root)
        state.mkdir(parents=True, exist_ok=True)
        lock_path = state / "ctamap-native-map-prod.writer.lock"
        holder_code = (
            "import sys,time; sys.dont_write_bytecode=True;"
            "import importlib.util as u;"
            f"spec=u.spec_from_file_location('ctamap_r2_release_publish', {json.dumps(str(TOOL_PATH))});"
            "m=u.module_from_spec(spec); spec.loader.exec_module(m);"
            f"l=m.FileLock({json.dumps(str(lock_path))}); l.acquire(); print('LOCKED', flush=True); time.sleep(8); l.release()"
        )
        proc = subprocess.Popen([sys.executable, "-c", holder_code], stdout=subprocess.PIPE, text=True)
        try:
            line = proc.stdout.readline().strip()
            self.assertEqual(line, "LOCKED")
            backend = FakeR2Backend("/client/v4")
            with StateServer(backend.handle) as srv:
                with self.assertRaises(r2pub.PublishError) as cm:
                    r2pub.execute_upload(plan, env_file, srv.url("/client/v4"), state, min_put_interval=0, max_attempts=1, retry_base_delay=0.001)
                self.assertEqual(cm.exception.code, "writer_lock_held")
                self.assertEqual(len(backend.put_calls()), 0)
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()


class AdvancedR2Tests(unittest.TestCase):
    def test_multi_root_zero_copy_overlay_and_lightweight_verify(self):
        root = make_temp_dir("multi-root")
        fx = make_release_fixture(root)
        catalog_root = root / "catalog-output"
        catalog_files = {
            "manifest.json": json.dumps({"years": [1949, 1999, 2026]}).encode(),
            "catalog-1949.json": b'{"year":1949,"layers":[]}',
            "catalog-1999.json": b'{"year":1999,"layers":[]}',
            "catalog-2026.json": b'{"year":2026,"layers":[]}',
        }
        catalog_root.mkdir(parents=True)
        for rel, data in catalog_files.items():
            p = catalog_root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)
        files = []
        data_files = {}
        for key in fx["data_keys"] + [
            ".native-features-manifest.json",
            ".native-features-full-scope-registry.json",
            "native-features/index.json",
        ]:
            data_files[key] = (fx["version_root"] / key).read_bytes()
        for key, data in data_files.items():
            files.append({"key": key, "bytes": len(data), "sha256": sha(data)})
        for key, data in catalog_files.items():
            files.append({"key": key, "bytes": len(data), "sha256": sha(data)})
        release_manifest = root / "release-manifest-dual-root.json"
        release_manifest.write_text(json.dumps({"schema": "ctamap-test-dual-root-v1", "files": files}), encoding="utf-8")
        state = root / "state"
        plan = r2pub.build_plan(
            release_manifest, [f"native={fx['version_root']}", f"catalog={catalog_root}"],
            fx["version"], "ctamap-native-map-prod", fx["compose_plan_path"], fx["compose_plan_sha"],
            None, state,
        )
        self.assertEqual(len(plan["source_roots"]), 2)
        self.assertTrue(plan["notes"]["no_copy_overlay"])
        by_key = {e["key"]: e for e in plan["entries"]}
        self.assertEqual(by_key["catalog-2026.json"]["source_root"], "catalog")
        self.assertTrue(plan["root_contract"]["present"])
        self.assertEqual(plan["pages_env_plan"]["NATIVE_FULL_SCOPE_REGISTRY_SHA256"], fx["registry_sha"])
        env_file = write_env_fixture(root)
        backend = FakeR2Backend("/client/v4")
        metrics = {"active": 0, "max": 0}
        ml = threading.Lock()
        orig_handle = backend.handle

        def delayed_handle(method, raw_path, headers, body):
            with ml:
                metrics["active"] += 1
                metrics["max"] = max(metrics["max"], metrics["active"])
            try:
                time.sleep(0.015)
                return orig_handle(method, raw_path, headers, body)
            finally:
                with ml:
                    metrics["active"] -= 1

        with StateServer(delayed_handle) as srv:
            api_base = srv.url("/client/v4")
            receipt = r2pub.execute_upload(plan, env_file, api_base, state, min_put_interval=0,
                                           max_attempts=2, retry_base_delay=0.001, workers=3)
            self.assertTrue(receipt["ok"])
            self.assertEqual(receipt["workers"], 3)
            self.assertGreaterEqual(metrics["max"], 2)
            self.assertEqual(receipt["counts"]["uploaded_this_run"], len(plan["entries"]))
            for e in plan["entries"]:
                self.assertEqual(sha(backend.objects[e["key"]]), e["sha256"])
            self.assertEqual(receipt["safety"]["activation_order"][-1], "native-features/index.json")
            self.assertEqual(backend.put_calls()[-1]["key"], "native-features/index.json")
            vrec = r2pub.verify_remote(plan, env_file, api_base, state, verify_all_sha=False, sample_sha_count=3)
            self.assertTrue(vrec["ok"])
            self.assertFalse(vrec["full_sha_performed"])
            self.assertLessEqual(vrec["checked_sha_objects"], 3)
            self.assertTrue(vrec["etag_check_available"])
            self.assertEqual(vrec["etag_checked_objects"], len(plan["entries"]))
            self.assertFalse(vrec["etag_mismatch_keys"])
            vmeta = r2pub.verify_remote(plan, env_file, api_base, state, verify_all_sha=False, sample_sha_count=0)
            self.assertTrue(vmeta["ok"])
            self.assertEqual(vmeta["checked_sha_objects"], 0)

    def test_concurrent_failure_resume_and_per_object_readback(self):
        root = make_temp_dir("conc-resume")
        fx = make_release_fixture(root)
        state = root / "state"
        plan = r2pub.build_plan(
            fx["manifest_path"], fx["version_root"], fx["version"],
            "ctamap-native-map-prod", fx["compose_plan_path"], fx["compose_plan_sha"],
            None, state,
        )
        env_file = write_env_fixture(root)
        backend = FakeR2Backend("/client/v4")
        fail_key = "native-features/shards/1949/province/all.json"
        backend.add_fault({"op": "PUT", "key": fail_key, "mode": "fail", "status": 503, "count": 99})
        with StateServer(backend.handle) as srv:
            api_base = srv.url("/client/v4")
            with self.assertRaises(r2pub.PublishError) as cm:
                r2pub.execute_upload(plan, env_file, api_base, state, min_put_interval=0,
                                     max_attempts=1, retry_base_delay=0.001, workers=3)
            self.assertEqual(cm.exception.code, "r2_put_retries_exhausted")
            prog = json.loads((state / "progress.json").read_text(encoding="utf-8"))
            self.assertFalse(prog.get("complete", False))
            self.assertFalse(prog.get("root_activation_complete", False))
            self.assertNotIn("native-features/index.json", backend.objects)
            done_keys = [k for k, v in prog["objects"].items()
                         if v.get("status") == "uploaded" and v.get("readback_verified")]
            self.assertGreaterEqual(len(done_keys), 1)
            for k in done_keys:
                self.assertTrue(prog["objects"][k]["readback_verified"])
            backend.clear_faults()
            puts_before = {c["key"]: 0 for c in backend.put_calls()}
            for c in backend.put_calls():
                puts_before[c["key"]] = puts_before.get(c["key"], 0) + 1
            receipt = r2pub.execute_upload(plan, env_file, api_base, state, min_put_interval=0,
                                           max_attempts=2, retry_base_delay=0.001, workers=3)
            self.assertTrue(receipt["ok"])
            prog2 = json.loads((state / "progress.json").read_text(encoding="utf-8"))
            for k, v in prog2["objects"].items():
                self.assertTrue(v["readback_verified"])
            puts_after = {}
            for c in backend.put_calls():
                puts_after[c["key"]] = puts_after.get(c["key"], 0) + 1
            for k in done_keys:
                self.assertEqual(puts_after.get(k), puts_before.get(k))
            self.assertIn(fail_key, backend.objects)
            self.assertEqual(backend.put_calls()[-1]["key"], "native-features/index.json")

    def test_concurrency_429_slowdown_and_etag_verify(self):
        root = make_temp_dir("conc-429")
        fx = make_release_fixture(root)
        state = root / "state"
        plan = r2pub.build_plan(
            fx["manifest_path"], fx["version_root"], fx["version"],
            "ctamap-native-map-prod", fx["compose_plan_path"], fx["compose_plan_sha"],
            None, state,
        )
        env_file = write_env_fixture(root)
        backend = FakeR2Backend("/client/v4")
        key1 = "native-features/shards/1949/province/all.json"
        backend.add_fault({"op": "PUT", "key": key1, "mode": "fail", "status": 429, "retry_after": 0, "count": 1})
        with StateServer(backend.handle) as srv:
            api_base = srv.url("/client/v4")
            receipt = r2pub.execute_upload(plan, env_file, api_base, state, min_put_interval=0.01,
                                           max_attempts=3, retry_base_delay=0.001, workers=2)
            self.assertTrue(receipt["ok"])
            self.assertGreaterEqual(receipt["rate_limit"]["rate_limit_penalties"], 1)
            self.assertGreaterEqual(receipt["rate_limit"]["current_put_interval_seconds"], 0.02)
            vrec = r2pub.verify_remote(plan, env_file, api_base, state, verify_all_sha=False, sample_sha_count=2)
            self.assertTrue(vrec["ok"])
            self.assertFalse(vrec["full_sha_performed"])

    def test_rejects_staging_root_and_internal_metadata_paths(self):
        root = make_temp_dir("reject-paths")
        fx = make_release_fixture(root)
        staging = fx["version_root"].parent / (fx["version"] + ".staging")
        staging.mkdir(parents=True, exist_ok=True)
        with self.assertRaises(r2pub.PublishError) as cm:
            r2pub.build_plan(fx["manifest_path"], f"native={staging}", fx["version"],
                             "ctamap-native-map-prod", fx["compose_plan_path"], fx["compose_plan_sha"],
                             None, root / "state1")
        self.assertEqual(cm.exception.code, "staging_path_rejected")
        bad_manifest = root / "bad-internal.json"
        bad_manifest.write_text(json.dumps({
            "files": [{"key": ".native-features-build-state.json", "bytes": 1, "sha256": "a" * 64}]
        }), encoding="utf-8")
        with self.assertRaises(r2pub.PublishError) as cm2:
            r2pub.build_plan(bad_manifest, fx["version_root"], fx["version"],
                             "ctamap-native-map-prod", fx["compose_plan_path"], fx["compose_plan_sha"],
                             None, root / "state2")
        self.assertEqual(cm2.exception.code, "internal_state_rejected")
        abs_manifest = root / "bad-abs.json"
        bad_key = fx["data_keys"][0]
        abs_manifest.write_text(json.dumps({
            "files": [{"key": bad_key, "source_path": "D:/some/local/file.json",
                       "bytes": 1, "sha256": "a" * 64}]
        }), encoding="utf-8")
        with self.assertRaises(r2pub.PublishError) as cm3:
            r2pub.build_plan(abs_manifest, fx["version_root"], fx["version"],
                             "ctamap-native-map-prod", fx["compose_plan_path"], fx["compose_plan_sha"],
                             None, root / "state3")
        self.assertEqual(cm3.exception.code, "invalid_key")


if __name__ == "__main__":
    unittest.main(verbosity=2)
