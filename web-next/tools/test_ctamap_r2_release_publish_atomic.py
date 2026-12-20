#!/usr/bin/env python3
"""Automated regression entry for ctamap_r2_release_publish atomic state/journal recovery.

Merge target: web-next/tools/test_ctamap_r2_release_publish_atomic.py
Run: python -m unittest web-next/tools/test_ctamap_r2_release_publish_atomic.py
or:  python web-next/tools/test_ctamap_r2_release_publish_atomic.py
Tool path override: CTAMAP_PUBLISH_TOOL=/path/to/ctamap_r2_release_publish.py
Temp root override: CTAMAP_TEST_WORK_DIR=/scratch/dir

No network, credentials, cloud calls, active state/lock writes, or real process launches.
"""
from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True

TOOL_PATH = Path(
    os.environ.get("CTAMAP_PUBLISH_TOOL")
    or (Path(__file__).resolve().parent / "ctamap_r2_release_publish.py")
)
TMP_ROOT = os.environ.get("CTAMAP_TEST_WORK_DIR") or None


def load_tool(path: Path):
    spec = importlib.util.spec_from_file_location("ctamap_r2_release_publish_under_test", str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


CAND = load_tool(TOOL_PATH)
OLD_BYTES = b'{"old": true, "counts": {"uploaded": 1175}, "note": "keep exact bytes \\u4e2d"}\n'
SECRET_KEY = "fixture/private/key-should-not-leak"
SECRET_VALUE = "SECRET_VALUE_MUST_NOT_LEAK_78913"


def make_os_error(errno_val: int, winerror=None, cls=OSError):
    e = None
    if winerror is not None:
        for args in ((errno_val, "simulated", None, winerror), (errno_val, "simulated")):
            try:
                e = cls(*args)
                break
            except Exception:
                e = None
    if e is None:
        e = cls(errno_val, "simulated")
    if winerror is not None and getattr(e, "winerror", None) != winerror:
        try:
            e.winerror = winerror
        except Exception:
            pass
    return e


class FaultyFile:
    def __init__(self, fh, kind, err):
        self.fh = fh
        self.kind = kind
        self.err = err

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            self.fh.close()
        except Exception:
            pass
        return False

    def write(self, data):
        if self.kind == "write":
            half = max(1, len(data) // 2)
            self.fh.write(data[:half])
            self.fh.flush()
            raise self.err
        return self.fh.write(data)

    def flush(self):
        if self.kind == "flush":
            raise self.err
        return self.fh.flush()

    def fileno(self):
        return self.fh.fileno()


@contextlib.contextmanager
def no_sleep():
    with mock.patch.object(time, "sleep", lambda _seconds: None):
        yield


class AtomicWriteRecoveryRegressionTests(unittest.TestCase):
    def setUp(self):
        if TMP_ROOT:
            Path(TMP_ROOT).mkdir(parents=True, exist_ok=True)
        self._td = tempfile.TemporaryDirectory(prefix="ctamap-atomic-regression-", dir=TMP_ROOT)
        self.tmp = Path(self._td.name)
        self._cwd = os.getcwd()
        os.chdir(self.tmp)

    def tearDown(self):
        os.chdir(self._cwd)
        self._td.cleanup()

    def _seed_foreign_temps(self, target: Path):
        names = [
            target.name + ".tmp",
            target.name + f".tmp.{os.getpid()}.999999999999999999",
            target.name + ".tmp.424242.1",
            "unrelated.keep.tmp",
        ]
        files = {}
        for i, name in enumerate(names):
            p = target.parent / name
            p.write_bytes(f"foreign-temp-{i}\n".encode("utf-8"))
            files[p] = p.read_bytes()
        return files

    def _assert_foreign_unchanged(self, files):
        for p, expected in files.items():
            self.assertTrue(p.is_file(), f"foreign temp removed: {p.name}")
            self.assertEqual(p.read_bytes(), expected, f"foreign temp changed: {p.name}")

    def _assert_dir_contents(self, d: Path, target: Path, foreign, present_target=True):
        expected = set(foreign.keys()) | ({target} if present_target else set())
        self.assertEqual(set(d.iterdir()), expected)

    def test_replace_posix_permission_retry_exhaustion_keeps_old_progress_and_foreign_temps(self):
        d = self.tmp / "replace-posix"
        d.mkdir()
        target = d / "progress.json"
        target.write_bytes(OLD_BYTES)
        foreign = self._seed_foreign_temps(target)
        real_replace = os.replace
        calls = {"n": 0}
        posix_eacces = make_os_error(13, None, PermissionError)
        self.assertFalse(getattr(posix_eacces, "winerror", None))

        def flaky(src, dst):
            calls["n"] += 1
            if calls["n"] <= 2:
                raise posix_eacces
            return real_replace(src, dst)

        with no_sleep(), mock.patch.object(CAND.os, "replace", flaky):
            CAND.atomic_write_json(target, {"replaced": True, "value": "ok"})
        self.assertEqual(calls["n"], 3)
        self.assertEqual(json.loads(target.read_text(encoding="utf-8"))["replaced"], True)
        self._assert_foreign_unchanged(foreign)
        self._assert_dir_contents(d, target, foreign)

        target.write_bytes(OLD_BYTES)
        calls["n"] = 0

        def always_fail(src, dst):
            calls["n"] += 1
            raise posix_eacces

        with no_sleep(), mock.patch.object(CAND.os, "replace", always_fail):
            with self.assertRaises(CAND.PublishError) as ctx:
                CAND.atomic_write_json(target, {"new": SECRET_VALUE, "key": SECRET_KEY})
        err = ctx.exception
        self.assertEqual(err.code, "atomic_write_failed")
        self.assertEqual(err.details.get("operation"), "replace")
        self.assertEqual(err.details.get("errno"), 13)
        self.assertIsNone(err.details.get("winerror"))
        self.assertEqual(calls["n"], CAND.WRITE_REPLACE_ATTEMPTS)
        self.assertEqual(target.read_bytes(), OLD_BYTES)
        self._assert_foreign_unchanged(foreign)
        self._assert_dir_contents(d, target, foreign)
        blob = str(err) + json.dumps(err.details, ensure_ascii=False)
        for forbidden in (str(d), str(target), "progress.json", SECRET_KEY, SECRET_VALUE):
            self.assertNotIn(forbidden, blob)

    def test_replace_windows_share_errors_retry_and_preserve_old_progress(self):
        d = self.tmp / "replace-windows"
        d.mkdir()
        target = d / "progress.json"
        real_replace = os.replace
        for code in (5, 32, 33):
            target.write_bytes(OLD_BYTES)
            foreign = self._seed_foreign_temps(target) if code == 5 else None
            calls = {"n": 0}
            err = make_os_error(13, code, PermissionError)

            def flaky(src, dst, err=err):
                calls["n"] += 1
                if calls["n"] <= 2:
                    raise err
                return real_replace(src, dst)

            with no_sleep(), mock.patch.object(CAND.os, "replace", flaky):
                CAND.atomic_write_json(target, {"winerror": code, "ok": True})
            self.assertEqual(calls["n"], 3, code)
            self.assertEqual(json.loads(target.read_text(encoding="utf-8"))["winerror"], code)
            if foreign is not None:
                self._assert_foreign_unchanged(foreign)
                self._assert_dir_contents(d, target, foreign)

        target.write_bytes(OLD_BYTES)
        foreign = self._seed_foreign_temps(target)
        calls = {"n": 0}
        always = make_os_error(13, 32, PermissionError)

        def always_fail(src, dst):
            calls["n"] += 1
            raise always

        with no_sleep(), mock.patch.object(CAND.os, "replace", always_fail):
            with self.assertRaises(CAND.PublishError) as ctx:
                CAND.atomic_write_json(target, {"new": True})
        self.assertEqual(calls["n"], CAND.WRITE_REPLACE_ATTEMPTS)
        self.assertEqual(ctx.exception.code, "atomic_write_failed")
        self.assertEqual(ctx.exception.details.get("operation"), "replace")
        self.assertEqual(ctx.exception.details.get("errno"), 13)
        self.assertEqual(ctx.exception.details.get("winerror"), 32)
        self.assertEqual(target.read_bytes(), OLD_BYTES)
        self._assert_foreign_unchanged(foreign)
        self._assert_dir_contents(d, target, foreign)

    def test_replace_nontransient_error_is_not_retried(self):
        d = self.tmp / "replace-nontransient"
        d.mkdir()
        target = d / "progress.json"
        target.write_bytes(OLD_BYTES)
        foreign = self._seed_foreign_temps(target)
        calls = {"n": 0}
        err = make_os_error(5, 1117, OSError)

        def fail(src, dst):
            calls["n"] += 1
            raise err

        with no_sleep(), mock.patch.object(CAND.os, "replace", fail):
            with self.assertRaises(CAND.PublishError) as ctx:
                CAND.atomic_write_json(target, {"new": True})
        self.assertEqual(calls["n"], 1)
        self.assertEqual(ctx.exception.code, "atomic_write_failed")
        self.assertEqual(ctx.exception.details.get("operation"), "replace")
        self.assertEqual(ctx.exception.details.get("errno"), getattr(err, "errno", None))
        self.assertIsNotNone(ctx.exception.details.get("errno"))
        self.assertEqual(ctx.exception.details.get("winerror"), 1117)
        self.assertEqual(target.read_bytes(), OLD_BYTES)
        self._assert_foreign_unchanged(foreign)
        self._assert_dir_contents(d, target, foreign)

    def test_atomic_write_open_write_flush_fsync_faults_clean_only_own_tmp_and_keep_old_progress(self):
        cases = [
            ("open", make_os_error(13, None, PermissionError), 13, None),
            ("open", make_os_error(13, 5, PermissionError), 13, 5),
            ("write", make_os_error(28, None, OSError), 28, None),
            ("write", make_os_error(28, 112, OSError), 28, 112),
            ("flush", make_os_error(13, None, PermissionError), 13, None),
            ("fsync", make_os_error(13, 5, PermissionError), 13, 5),
        ]
        for idx, (kind, fault, expected_errno, expected_winerror) in enumerate(cases):
            d = self.tmp / f"fault-{idx}-{kind}"
            d.mkdir()
            target = d / "progress.json"
            target.write_bytes(OLD_BYTES)
            foreign = self._seed_foreign_temps(target)
            orig_open = Path.open

            def patched_open(self, mode="r", *a, _kind=kind, _fault=fault, _target=target, **kw):
                if self.name.startswith(_target.name + ".tmp.") and "w" in mode:
                    if _kind == "open":
                        raise _fault
                    fh = orig_open(self, mode, *a, **kw)
                    return FaultyFile(fh, _kind, _fault)
                return orig_open(self, mode, *a, **kw)

            ctx = mock.patch.object(Path, "open", patched_open) if kind in ("open", "write", "flush") \
                else mock.patch.object(CAND.os, "fsync", side_effect=fault)
            with no_sleep(), ctx:
                with self.assertRaises(CAND.PublishError) as err_ctx:
                    CAND.atomic_write_json(target, {"key": SECRET_KEY, "value": SECRET_VALUE})
            err = err_ctx.exception
            self.assertEqual(err.code, "atomic_write_failed", (kind, err))
            self.assertEqual(err.details.get("operation"), kind, (kind, err.details))
            self.assertEqual(err.details.get("errno"), expected_errno, (kind, err.details))
            self.assertEqual(err.details.get("winerror"), expected_winerror, (kind, err.details))
            self.assertTrue(set(err.details).issubset({"operation", "error_type", "errno", "winerror"}))
            blob = str(err) + json.dumps(err.details, ensure_ascii=False)
            for forbidden in (str(d), str(target), "progress.json", SECRET_KEY, SECRET_VALUE):
                self.assertNotIn(forbidden, blob, (kind, forbidden))
            self.assertEqual(target.read_bytes(), OLD_BYTES, kind)
            self.assertTrue(json.loads(target.read_text(encoding="utf-8"))["old"] is True)
            self._assert_foreign_unchanged(foreign)
            self._assert_dir_contents(d, target, foreign)

    def test_primary_failure_survives_real_secondary_progress_and_journal_failures(self):
        d = self.tmp / "primary"
        d.mkdir()
        progress_dir = d / "progress.json"
        progress_dir.mkdir()
        (progress_dir / "sentinel").write_bytes(b"dir-marker")
        journal_dir = d / "events.jsonl"
        journal_dir.mkdir()
        (journal_dir / "sentinel").write_bytes(b"journal-dir-marker")
        primary = CAND.PublishError("primary_upload_failure", "simulated primary upload failure", 3, {"retryable": False})
        entries = [{"key": SECRET_KEY, "bytes": 1, "sha256": "0" * 64, "activation": False}]
        progress = {"objects": {}}
        state_ctx = {"io_lock": threading.Lock()}

        with no_sleep(), mock.patch.object(CAND, "read_local_entry_bytes", side_effect=primary):
            with self.assertRaises(Exception) as ctx:
                CAND._run_upload_batch(entries, [], None, None, state_ctx, progress, progress_dir,
                                       journal_dir, 1, 1, 0.0, activation=False)
        caught = ctx.exception
        self.assertIs(caught, primary)
        self.assertEqual(caught.code, "primary_upload_failure")
        self.assertFalse((caught.details or {}).get("retryable"))
        sec = (caught.details or {}).get("secondary_errors") or {}
        self.assertEqual(sec.get("progress_save", {}).get("code"), "atomic_write_failed")
        self.assertEqual(sec.get("progress_save", {}).get("operation"), "replace")
        self.assertEqual(sec.get("journal_append", {}).get("code"), "journal_write_failed")
        self.assertEqual(sec.get("journal_append", {}).get("operation"), "open")
        blob = json.dumps(caught.details, ensure_ascii=False) + str(caught)
        for forbidden in (str(d), str(progress_dir), str(journal_dir), SECRET_KEY, SECRET_VALUE):
            self.assertNotIn(forbidden, blob)
        self.assertEqual((progress_dir / "sentinel").read_bytes(), b"dir-marker")
        self.assertEqual((journal_dir / "sentinel").read_bytes(), b"journal-dir-marker")
        self.assertEqual(list(d.glob(progress_dir.name + ".tmp.*")), [])

        non_publish_primary = make_os_error(13, 5, PermissionError)
        progress2 = {"objects": {}}
        with no_sleep(), mock.patch.object(CAND, "read_local_entry_bytes", side_effect=non_publish_primary):
            with self.assertRaises(Exception) as ctx2:
                CAND._run_upload_batch(entries, [], None, None, state_ctx, progress2, progress_dir,
                                       journal_dir, 1, 1, 0.0, activation=False)
        self.assertIs(ctx2.exception, non_publish_primary)

    def test_primary_failure_survives_secondary_failures_in_worker_branches(self):
        d = self.tmp / "workers"
        d.mkdir()
        progress_dir = d / "progress.json"
        progress_dir.mkdir()
        journal_dir = d / "events.jsonl"
        journal_dir.mkdir()
        primary = CAND.PublishError("primary_upload_failure", "simulated future failure", 3, {"branch": "future"})
        entries = [{"key": SECRET_KEY, "bytes": 1, "sha256": "0" * 64, "activation": False}]
        progress = {"objects": {}}
        state_ctx = {"io_lock": threading.Lock()}
        with no_sleep(), mock.patch.object(CAND, "read_local_entry_bytes", return_value=b"x"), \
                mock.patch.object(CAND, "_network_upload_readback", side_effect=primary):
            with self.assertRaises(Exception) as ctx:
                CAND._run_upload_batch(entries, [], None, None, state_ctx, progress, progress_dir,
                                       journal_dir, 2, 1, 0.0, activation=False)
        self.assertIs(ctx.exception, primary)
        sec = (primary.details or {}).get("secondary_errors") or {}
        self.assertEqual(sec.get("progress_save", {}).get("code"), "atomic_write_failed")
        self.assertEqual(sec.get("journal_append", {}).get("code"), "journal_write_failed")

        primary2 = CAND.PublishError("primary_local_read_failure", "simulated local read failure", 3, {})
        progress2 = {"objects": {}}
        with no_sleep(), mock.patch.object(CAND, "read_local_entry_bytes", side_effect=primary2):
            with self.assertRaises(Exception) as ctx2:
                CAND._run_upload_batch(entries, [], None, None, state_ctx, progress2, progress_dir,
                                       journal_dir, 2, 1, 0.0, activation=False)
        self.assertIs(ctx2.exception, primary2)
        sec2 = (primary2.details or {}).get("secondary_errors") or {}
        self.assertEqual(sec2.get("progress_save", {}).get("code"), "atomic_write_failed")
        self.assertEqual(list(d.glob(progress_dir.name + ".tmp.*")), [])

    def test_main_prints_structured_error_and_preserves_old_progress(self):
        d = self.tmp / "main"
        d.mkdir()
        target = d / "progress.json"
        target.write_bytes(OLD_BYTES)
        foreign = self._seed_foreign_temps(target)
        old_cmd = CAND.cmd_prefill

        def boom(args):
            CAND.atomic_write_json(target, {"key": SECRET_KEY, "value": SECRET_VALUE})
            return 0

        CAND.cmd_prefill = boom
        buf = io.StringIO()
        try:
            with no_sleep(), mock.patch.object(CAND.os, "fsync", side_effect=make_os_error(28, 112, OSError)):
                with contextlib.redirect_stdout(buf):
                    rc = CAND.main(["prefill", "--state-dir", str(d), "--plan-sha256", "x", "--apply"])
        finally:
            CAND.cmd_prefill = old_cmd
        self.assertEqual(rc, 3)
        payload = json.loads(buf.getvalue())
        self.assertIs(payload.get("ok"), False)
        err = payload.get("error") or {}
        self.assertEqual(err.get("code"), "atomic_write_failed")
        self.assertEqual(err.get("details", {}).get("operation"), "fsync")
        self.assertEqual(err.get("details", {}).get("errno"), 28)
        self.assertEqual(err.get("details", {}).get("winerror"), 112)
        blob = buf.getvalue()
        for forbidden in (str(d), str(target), SECRET_KEY, SECRET_VALUE):
            self.assertNotIn(forbidden, blob)
        self.assertEqual(target.read_bytes(), OLD_BYTES)
        self._assert_foreign_unchanged(foreign)
        self._assert_dir_contents(d, target, foreign)

    def test_get_verification_behavior_and_resume_plan_binding_unchanged(self):
        key_a, key_b = "fixture/a", "fixture/b"
        sha_a = hashlib.sha256(b"aaa").hexdigest()
        sha_b = hashlib.sha256(b"bbbb").hexdigest()
        entries = [
            {"key": key_a, "bytes": 3, "sha256": sha_a, "activation": False},
            {"key": key_b, "bytes": 4, "sha256": sha_b, "activation": False},
        ]
        calls = []

        class FakeClient:
            def __init__(self, mismatch=False):
                self.mismatch = mismatch

            def get_object_digest(self, key):
                calls.append(key)
                ent = next(e for e in entries if e["key"] == key)
                return {"status": 200, "bytes": ent["bytes"],
                        "sha256": ("f" * 64) if self.mismatch else ent["sha256"],
                        "etag": '"ignored-etag"'}

        limiter = CAND.AdaptiveRateLimiter(0.0)
        ok = CAND._verify_one_required_data(entries[0], FakeClient(), limiter, 1, 0.0)
        self.assertEqual(calls, [key_a])
        self.assertEqual(ok["bytes"], 3)
        self.assertEqual(ok["sha256"], sha_a)
        self.assertEqual(ok["attempts"], 1)

        calls.clear()
        with self.assertRaises(CAND.PublishError) as conflict:
            CAND._verify_one_required_data(entries[0], FakeClient(mismatch=True), limiter, 1, 0.0)
        self.assertEqual(conflict.exception.code, "activate_data_digest_conflict")
        self.assertIs(conflict.exception.details.get("etag_used_as_proof"), False)
        self.assertEqual(calls, [key_a])

        progress = {"objects": {e["key"]: {"key": e["key"], "status": "uploaded", "readback_verified": True,
                                           "readback_bytes": e["bytes"], "readback_sha256": e["sha256"]} for e in entries}}
        journal_claims = {e["key"]: {"verified": True, "events": ["upload_verified"]} for e in entries}
        verify_calls = []

        def fake_verify(ent, client, limiter_arg, max_attempts, retry_base_delay):
            verify_calls.append(ent["key"])
            self.assertIs(limiter_arg, limiter)
            return {"key": ent["key"], "bytes": ent["bytes"], "sha256": ent["sha256"],
                    "etag": '"ignored-etag"', "attempts": 1}

        journal_path = self.tmp / "events.jsonl"
        progress_path = self.tmp / "progress.json"
        with mock.patch.object(CAND, "_verify_one_required_data", fake_verify):
            verified, counts, stats = CAND._verify_prefill_existing_bounded(
                entries, FakeClient(), limiter, {"io_lock": threading.Lock()}, journal_path,
                progress, progress_path, journal_claims, workers=1, max_attempts=1,
                retry_base_delay=0.0, run_id="regression-run", checkpoint_every=16,
            )
        self.assertEqual(set(verify_calls), {key_a, key_b})
        self.assertEqual(len(verify_calls), 2)
        self.assertEqual(set(verified), {key_a, key_b})
        self.assertEqual(counts["selected_existing_sha_verified"], 2)
        self.assertIs(stats["etag_used_as_proof"], False)
        self.assertIs(stats["cross_process_reuse"], False)
        for ent in entries:
            rec = progress["objects"][ent["key"]]
            self.assertEqual(rec["status"], "existing_verified")
            self.assertEqual(rec["verification_basis"], "remote_get_sha256")
            self.assertIs(rec["etag_used_as_proof"], False)
            self.assertIs(rec["reconciled_from_journal"], True)
            self.assertIs(rec["reconciled_from_local_state"], True)
        journal_lines = [json.loads(line) for line in journal_path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(journal_lines), 2)
        self.assertTrue(all(e["event"] == "reconcile_existing_sha_verified" and e["etag_used_as_proof"] is False for e in journal_lines))

        plan = {
            "plan_sha256": "a" * 64,
            "version": "fixture-version",
            "bucket": "fixture-bucket",
            "manifest": {"sha256": "b" * 64},
            "compose_plan": {"sha256": "c" * 64, "planDigest": "d" * 64},
        }
        diagnostic = CAND._prefill_startup_diagnostic(plan, entries, {key_a: {"size": 3}}, {"objects": {}}, journal_path)
        self.assertIs(diagnostic["resume_skip_allowed"], False)
        self.assertEqual(diagnostic["expected_reget_objects"], 1)
        self.assertIs(diagnostic["etag_used_as_proof"], False)

        state_dir = self.tmp / "state"
        state_dir.mkdir()
        existing = {"schema": CAND.SCHEMA_PROGRESS, "release": CAND._progress_signature(plan),
                    "objects": {key_a: {"status": "uploaded"}}, "complete": False}
        (state_dir / "progress.json").write_text(json.dumps(existing), encoding="utf-8")
        loaded, path = CAND._load_or_init_progress(plan, state_dir)
        self.assertEqual(path, state_dir / "progress.json")
        self.assertEqual(loaded["objects"], existing["objects"])
        self.assertIn(key_a, loaded["objects"])
        (state_dir / "progress.json").write_text(json.dumps({**existing, "release": {**existing["release"], "plan_sha256": "z" * 64}}), encoding="utf-8")
        with self.assertRaises(CAND.PublishError) as mismatch:
            CAND._load_or_init_progress(plan, state_dir)
        self.assertEqual(mismatch.exception.code, "progress_release_mismatch")


class _TrackingLock:
    def __init__(self):
        self._lock = threading.Lock()
        self.depth = 0
        self.acquired = 0

    def __enter__(self):
        self._lock.acquire()
        self.depth += 1
        self.acquired += 1
        return self

    def __exit__(self, *exc):
        self.depth -= 1
        self._lock.release()
        return False


class _ProgressDigestClient:
    def __init__(self, entries, interrupt_after=None, error_after=None, delay=0.0):
        self.entries = entries
        self.by_key = {e["key"]: e for e in entries}
        self.interrupt_after = interrupt_after
        self.error_after = error_after
        self.delay = delay
        self.lock = threading.Lock()
        self.successful = 0
        self.get_calls = []
        self.put_calls = 0
        self.list_calls = 0

    def get_object_digest(self, key, timeout=None):
        with self.lock:
            self.get_calls.append(key)
            if self.interrupt_after is not None and self.successful >= self.interrupt_after:
                raise KeyboardInterrupt("synthetic mid-verification interrupt")
            if self.error_after is not None and self.successful >= self.error_after:
                return {"status": 500, "bytes": None, "sha256": None, "error": "synthetic 500"}
            ent = self.by_key[key]
            self.successful += 1
        if self.delay:
            time.sleep(self.delay)
        return {"status": 200, "bytes": ent["bytes"], "sha256": ent["sha256"],
                "etag": 'W/"weak-etag-not-proof"'}

    def put_object_bytes(self, *args, **kwargs):
        self.put_calls += 1
        raise AssertionError("unexpected PUT during verification")

    def list_objects(self, prefix=""):
        self.list_calls += 1
        raise AssertionError("unexpected LIST during verification")


def _progress_entries(n=10):
    out = []
    for i in range(n):
        raw = ("progress-entry-%02d" % i).encode("utf-8")
        out.append({"key": "fixture/progress/%02d" % i, "bytes": len(raw),
                    "sha256": hashlib.sha256(raw).hexdigest()})
    return out


def _progress_doc(entries, run_id, verified_objects=0, verified_bytes=0):
    return {
        "schema": CAND.SCHEMA_PROGRESS,
        "release": {"plan_sha256": "0" * 64},
        "objects": {},
        "data_verification_in_progress": {
            "run_id": run_id,
            "objects": len(entries),
            "bytes": sum(e["bytes"] for e in entries),
            "verified_objects": verified_objects,
            "verified_bytes": verified_bytes,
            "last_verified_utc": None,
            "workers": 3,
            "basis": "remote_get_sha256",
            "etag_used_as_proof": False,
            "cross_process_reuse": False,
            "prior_clues_used_to_skip": 0,
            "started_utc": "2026-12-20T00:00:00+00:00",
        },
    }


class ActivationProgressRegressionTests(unittest.TestCase):
    def setUp(self):
        if TMP_ROOT:
            Path(TMP_ROOT).mkdir(parents=True, exist_ok=True)
        self._td = tempfile.TemporaryDirectory(prefix="ctamap-progress-regression-", dir=TMP_ROOT)
        self.tmp = Path(self._td.name)
        self._cwd = os.getcwd()
        os.chdir(self.tmp)

    def tearDown(self):
        os.chdir(self._cwd)
        self._td.cleanup()

    def _call(self, entries, client, run_id, progress, progress_path, journal_path,
              workers=3, checkpoint_every=3, checkpoint_seconds=0.0, lock=None):
        state = {"io_lock": lock or threading.Lock()}
        return CAND._verify_required_data_bounded(
            entries, client, CAND.AdaptiveRateLimiter(0.0), state, journal_path,
            workers=workers, max_attempts=1, retry_base_delay=0.0, run_id=run_id,
            progress=progress, progress_path=progress_path,
            checkpoint_every=checkpoint_every, checkpoint_seconds=checkpoint_seconds,
        )

    def test_activate_progress_checkpoint_under_io_lock_and_no_extra_io(self):
        entries = _progress_entries(10)
        client = _ProgressDigestClient(entries)
        journal = self.tmp / "events.jsonl"
        progress_path = self.tmp / "progress.json"
        progress = _progress_doc(entries, "run-lock")
        lock = _TrackingLock()
        observed = []
        real_save = CAND._save_progress

        def wrapped_save(prog, path):
            block = prog["data_verification_in_progress"]
            observed.append((lock.depth, block["verified_objects"], block["verified_bytes"]))
            return real_save(prog, path)

        with mock.patch.object(CAND, "_save_progress", side_effect=wrapped_save):
            result = self._call(entries, client, "run-lock", progress, progress_path, journal,
                                workers=3, checkpoint_every=3, checkpoint_seconds=0.0, lock=lock)
        total_bytes = sum(e["bytes"] for e in entries)
        self.assertEqual(result["objects"], 10)
        self.assertEqual(result["bytes"], total_bytes)
        self.assertTrue(2 <= result["progress_checkpoints"] < len(entries), result)
        self.assertEqual(len(observed), result["progress_checkpoints"])
        self.assertTrue(observed)
        self.assertTrue(all(depth >= 1 for depth, _o, _b in observed), observed)
        counts = [o for _d, o, _b in observed]
        self.assertEqual(counts, sorted(counts))
        self.assertTrue(all(0 < n <= 10 for n in counts), counts)
        self.assertEqual(counts[-1], 10)
        saved = json.loads(progress_path.read_text(encoding="utf-8"))
        block = saved["data_verification_in_progress"]
        self.assertEqual(block["verified_objects"], 10)
        self.assertEqual(block["verified_bytes"], total_bytes)
        self.assertEqual(block["progress_run_id"], "run-lock")
        self.assertEqual(block["basis"], "remote_get_sha256")
        self.assertIs(block["etag_used_as_proof"], False)
        self.assertTrue(block["last_verified_utc"])
        self.assertEqual(sorted(client.get_calls), sorted(e["key"] for e in entries))
        self.assertEqual(len(client.get_calls), len(entries))
        self.assertEqual(client.put_calls, 0)
        self.assertEqual(client.list_calls, 0)
        self.assertEqual(list(self.tmp.glob("progress.json.tmp.*")), [])
        rows = [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(rows), len(entries))
        self.assertTrue(all(r["event"] == "data_sha_verified" and r["verify_run_id"] == "run-lock" and
                            r["etag_used_as_proof"] is False for r in rows))

    def test_activate_progress_ignores_old_journal_and_weak_etag(self):
        entries = _progress_entries(6)
        journal = self.tmp / "events.jsonl"
        old_rows = []
        for i in range(99):
            old_rows.append({"event": "data_sha_verified", "key": entries[i % len(entries)]["key"],
                             "bytes": 999, "sha256": "f" * 64, "basis": "remote_get_sha256",
                             "etag_used_as_proof": False, "verify_run_id": "old-run",
                             "observed_bytes": 999, "observed_sha256": "f" * 64, "attempts": 1,
                             "verify_workers": 1})
        journal.write_text("\n".join(json.dumps(r) for r in old_rows) + "\n", encoding="utf-8")
        progress_path = self.tmp / "progress.json"
        progress = _progress_doc(entries, "new-run", verified_objects=97, verified_bytes=123456)
        client = _ProgressDigestClient(entries)
        result = self._call(entries, client, "new-run", progress, progress_path, journal,
                            workers=2, checkpoint_every=2, checkpoint_seconds=0.0)
        saved = json.loads(progress_path.read_text(encoding="utf-8"))
        block = saved["data_verification_in_progress"]
        self.assertEqual(result["objects"], len(entries))
        self.assertEqual(block["verified_objects"], len(entries))
        self.assertEqual(block["verified_bytes"], sum(e["bytes"] for e in entries))
        self.assertEqual(block["progress_run_id"], "new-run")
        rows = [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines()]
        new_rows = [r for r in rows if r.get("verify_run_id") == "new-run"]
        self.assertEqual(len(new_rows), len(entries))
        self.assertEqual(len([r for r in rows if r.get("verify_run_id") == "old-run"]), 99)
        self.assertEqual(len(client.get_calls), len(entries))
        self.assertIs(block["etag_used_as_proof"], False)

    def test_activate_progress_interrupt_failure_restart_and_terminal_no_extra_io(self):
        entries = _progress_entries(8)
        journal = self.tmp / "events.jsonl"
        progress_path = self.tmp / "progress.json"
        # Interrupt after 4 verified; partial counts are flushed under lock.
        client1 = _ProgressDigestClient(entries, interrupt_after=4)
        progress1 = _progress_doc(entries, "run-A")
        with self.assertRaises(KeyboardInterrupt):
            self._call(entries, client1, "run-A", progress1, progress_path, journal,
                       workers=1, checkpoint_every=16, checkpoint_seconds=0.0)
        saved1 = json.loads(progress_path.read_text(encoding="utf-8"))
        block1 = saved1["data_verification_in_progress"]
        self.assertGreater(block1["verified_objects"], 0)
        self.assertLess(block1["verified_objects"], len(entries))
        self.assertEqual(block1["run_id"], "run-A")
        self.assertEqual(list(self.tmp.glob("progress.json.tmp.*")), [])
        # Transient failure after 2 more verified; partial counts flushed again.
        client2 = _ProgressDigestClient(entries, error_after=2)
        progress2 = _progress_doc(entries, "run-B", verified_objects=99, verified_bytes=99)
        with self.assertRaises(CAND.PublishError) as err:
            self._call(entries, client2, "run-B", progress2, progress_path, journal,
                       workers=1, checkpoint_every=16, checkpoint_seconds=0.0)
        self.assertEqual(err.exception.code, "activate_data_get_retries_exhausted")
        saved2 = json.loads(progress_path.read_text(encoding="utf-8"))
        block2 = saved2["data_verification_in_progress"]
        self.assertEqual(block2["run_id"], "run-B")
        self.assertGreater(block2["verified_objects"], 0)
        self.assertLess(block2["verified_objects"], len(entries))
        self.assertEqual(block2["verified_objects"], 2)
        self.assertEqual(list(self.tmp.glob("progress.json.tmp.*")), [])
        # Restart in a new run resets cumulative counts and re-GETs every object once.
        client3 = _ProgressDigestClient(entries)
        progress3 = _progress_doc(entries, "run-C")
        result3 = self._call(entries, client3, "run-C", progress3, progress_path, journal,
                             workers=3, checkpoint_every=2, checkpoint_seconds=0.0)
        saved3 = json.loads(progress_path.read_text(encoding="utf-8"))
        block3 = saved3["data_verification_in_progress"]
        total_bytes = sum(e["bytes"] for e in entries)
        self.assertEqual(result3["objects"], len(entries))
        self.assertEqual(result3["bytes"], total_bytes)
        self.assertEqual(block3["run_id"], "run-C")
        self.assertEqual(block3["progress_run_id"], "run-C")
        self.assertEqual(block3["verified_objects"], len(entries))
        self.assertEqual(block3["verified_bytes"], total_bytes)
        self.assertEqual(sorted(client3.get_calls), sorted(e["key"] for e in entries))
        self.assertEqual(len(client3.get_calls), len(entries))
        self.assertEqual(client3.put_calls, 0)
        self.assertEqual(client3.list_calls, 0)
        self.assertEqual(list(self.tmp.glob("progress.json.tmp.*")), [])
        rows = [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines()]
        self.assertTrue(any(r.get("verify_run_id") == "run-A" for r in rows))
        self.assertTrue(any(r.get("verify_run_id") == "run-B" for r in rows))
        self.assertEqual(len([r for r in rows if r.get("verify_run_id") == "run-C"]), len(entries))
        self.assertTrue({"objects", "bytes", "workers", "run_id"}.issubset(result3))
        self.assertEqual(result3["workers"], 3)
        self.assertEqual(result3["run_id"], "run-C")


if __name__ == "__main__":
    unittest.main(verbosity=2)
