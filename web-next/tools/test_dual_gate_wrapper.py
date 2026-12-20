#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Portable stdlib tests for dual_gate_wrapper.py on the normal CLI.

No local absolute paths and no real annual objects: tiny synthetic SQLite
fixtures are created in temporary directories by test_generic_single_copy_entry
helpers. The constrained-space regression uses a test-only shutil.disk_usage
shim over the actual generic copy path.
"""

from __future__ import annotations

import contextlib
import io
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import dual_gate_wrapper as w  # noqa: E402
import generic_single_copy_entry as g  # noqa: E402
import test_generic_single_copy_entry as gt  # noqa: E402


class DualGateWrapperTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="dual_gate_wrapper_test_")
        self.addCleanup(self._tmp.cleanup)
        self.td = Path(self._tmp.name)
        self.fixture = self.td / "fixture.sqlite"
        gt.make_fixture(self.fixture)
        bundle_obj = gt.make_bundle(self.fixture)
        self.bundle = self.td / "bundle.json"
        self.bundle_sha = gt.write_bundle(self.bundle, bundle_obj)
        self.bundle_obj = json.loads(self.bundle.read_text(encoding="utf-8"))
        self.fixture_bytes = self.fixture.stat().st_size
        self.fixture_sha = w.sha_file(self.fixture)
        self.generic_path = HERE / "generic_single_copy_entry.py"
        self.generic_sha = w.sha_file(self.generic_path)
        self.thresholds = w.compute_thresholds(self.fixture_bytes)

    def make_window(self, name: str, patches: dict | None = None, drop: tuple[str, ...] = ()) -> Path:
        path = self.td / name
        doc = {
            "schema": "ctamap.generic-single-copy.window-proof.v1",
            "window_granted": True,
            "clear_for_real_copy": True,
            "rule_sha256": self.bundle_sha,
            "source": self.fixture.resolve().as_posix(),
            "source_sha256_pin": self.fixture_sha,
            "source_bytes": self.fixture_bytes,
        }
        if patches:
            doc.update(patches)
        for key in drop:
            doc.pop(key, None)
        path.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return path

    def test_formula_exact(self):
        y97 = w.compute_thresholds(108593152)
        self.assertEqual(y97["journal_bound_bytes"], 125370368)
        self.assertEqual(y97["pre_transaction_required_bytes"], 427360256)
        self.assertEqual(y97["pre_copy_required_bytes"], 535953408)
        y98 = w.compute_thresholds(108920832)
        self.assertEqual(y98["journal_bound_bytes"], 125698048)
        self.assertEqual(y98["pre_transaction_required_bytes"], 427687936)
        self.assertEqual(y98["pre_copy_required_bytes"], 536608768)
        self.assertEqual(self.thresholds["pre_transaction_required_bytes"], self.fixture_bytes + 16777216 + 268435456 + 33554432)
        self.assertEqual(self.thresholds["pre_copy_required_bytes"], self.fixture_bytes + self.thresholds["pre_transaction_required_bytes"])

    def test_binding_rejections(self):
        window = self.make_window("window-ok.json")
        out_parent = self.td / "out-parent"
        out_parent.mkdir()
        cases = [
            ("bundle_sha_mismatch", dict(rule_sha256="0" * 64), window, None, None),
            ("window_rule_pin", dict(rule_sha256="0" * 64), None, None, None),
            ("window_source_binding_mismatch", None, self.make_window("w-path.json", {"source": (self.td / "other.sqlite").as_posix()}), None, None),
            ("window_source_sha_binding_mismatch", None, self.make_window("w-sha.json", {"source_sha256_pin": "0" * 64}), None, None),
            ("window_source_bytes_binding_mismatch", None, self.make_window("w-bytes.json", {"source_bytes": self.fixture_bytes + 1}), None, None),
            ("window_source_binding_missing", None, self.make_window("w-missing.json", drop=("source", "source_sha256_pin")), None, None),
        ]
        for name, bundle_override, win_path, _, _ in cases:
            with self.subTest(case=name):
                bundle_sha = (bundle_override or {}).get("rule_sha256", self.bundle_sha)
                win = win_path or window
                with self.assertRaises(Exception) as cm:
                    w.build_context(
                        g, self.generic_path, self.generic_sha, self.bundle, bundle_sha,
                        self.fixture, "real", str(self.td), out_parent / name, None, win,
                        self.td / f"ev_{name}",
                    )
                self.assertTrue(getattr(cm.exception, "code", type(cm.exception).__name__))

    def test_pre_transaction_hard_reject_without_original_call(self):
        out_dir = self.td / "reject-out"
        out_dir.mkdir()
        target = out_dir / "T2099.gpkg"
        shutil.copy2(self.fixture, target)
        window = self.make_window("window-reject.json")
        ctx = w.build_context(
            g, self.generic_path, self.generic_sha, self.bundle, self.bundle_sha,
            self.fixture, "real", str(self.td), out_dir, None, window, self.td / "ev-reject",
        )
        calls = []
        def sentinel(*args, **kwargs):
            calls.append((args, kwargs))
            return {"sentinel": True}
        required = ctx["thresholds"]["pre_transaction_required_bytes"]
        hook = w.make_pre_transaction_hook(
            g, ctx, self.td / "ev-reject", sentinel,
            disk_usage_fn=lambda probe: SimpleNamespace(total=10**12, used=10**12 - (required - 1), free=required - 1),
        )
        plan = {"source": self.fixture.resolve().as_posix(), "source_bytes": self.fixture_bytes, "source_sha256": self.fixture_sha}
        with self.assertRaises(Exception) as cm:
            hook(target, plan, self.bundle_obj, fault_after_update=False)
        self.assertEqual(getattr(cm.exception, "code", None), "headroom_pre_transaction")
        self.assertEqual(calls, [])
        rec = json.loads((self.td / "ev-reject" / w.PRE_TXN_RECORD_NAME).read_text(encoding="utf-8"))
        self.assertFalse(rec["passed"])
        self.assertEqual(rec["shortfall_bytes"], 1)
        self.assertEqual(rec["required_bytes"], required)
        self.assertEqual(rec["binding"]["bundle"]["sha256"], self.bundle_sha)
        self.assertEqual(rec["binding"]["window_proof"]["sha256"], w.sha_file(window))
        self.assertEqual(rec["binding"]["source"]["sha256"], self.fixture_sha)
        self.assertFalse(rec["checks"]["original_apply_transaction_called"])

    def test_normal_cli_actual_copy_precopy_sufficient_postcopy_insufficient(self):
        out_dir = self.td / "actual-fail-out"
        ev_dir = self.td / "actual-fail-ev"
        pre_copy = self.thresholds["pre_copy_required_bytes"]
        pre_txn = self.thresholds["pre_transaction_required_bytes"]

        def constrained_usage(probe):
            total = 10**12
            copied = 0
            if out_dir.exists():
                copied = sum(p.stat().st_size for p in out_dir.rglob("*") if p.is_file())
            free = pre_copy - copied - (1 if copied else 0)
            return SimpleNamespace(total=total, used=total - free, free=free)

        args = [
            "apply", "--rule-bundle", str(self.bundle), "--rule-sha256", self.bundle_sha,
            "--source", str(self.fixture), "--profile", "sample",
            "--work-root", str(self.td), "--output-dir", str(out_dir),
            "--evidence-dir", str(ev_dir),
        ]
        with mock.patch.object(shutil, "disk_usage", side_effect=constrained_usage), contextlib.redirect_stdout(io.StringIO()):
            rc = w.main(args)
        self.assertEqual(rc, 1)
        failure_path = out_dir / "failure-receipt.json"
        self.assertTrue(failure_path.is_file())
        failure = json.loads(failure_path.read_text(encoding="utf-8"))
        self.assertEqual(failure["status"], "failed")
        self.assertEqual(failure["error_code"], "headroom_pre_transaction")
        self.assertFalse(failure["transaction_committed"])
        self.assertTrue(failure["output_exists"])
        self.assertTrue(failure["single_copy_created"])
        rec = json.loads((ev_dir / w.PRE_TXN_RECORD_NAME).read_text(encoding="utf-8"))
        self.assertFalse(rec["passed"])
        self.assertEqual(rec["shortfall_bytes"], 1)
        self.assertEqual(rec["free_bytes"], pre_txn - 1)
        self.assertEqual(rec["required_bytes"], pre_txn)
        self.assertEqual(rec["probe_path"], out_dir.resolve().as_posix())
        self.assertEqual(rec["checks"]["copied_output_bytes"], self.fixture_bytes)
        self.assertFalse((out_dir / "apply-receipt.json").exists())
        self.assertFalse((ev_dir / w.POST_APPLY_BINDING_NAME).exists())
        target = out_dir / "T2099.gpkg"
        self.assertTrue(target.is_file())
        self.assertEqual(w.sha_file(target), self.fixture_sha)

    def test_normal_cli_pass_and_post_apply_receipt_binding(self):
        out_dir = self.td / "actual-pass-out"
        ev_dir = self.td / "actual-pass-ev"
        fake_usage = lambda probe: SimpleNamespace(total=10**12, used=0, free=10**12)
        args = [
            "apply", "--rule-bundle", str(self.bundle), "--rule-sha256", self.bundle_sha,
            "--source", str(self.fixture), "--profile", "sample",
            "--work-root", str(self.td), "--output-dir", str(out_dir),
            "--evidence-dir", str(ev_dir),
        ]
        with mock.patch.object(shutil, "disk_usage", side_effect=fake_usage), contextlib.redirect_stdout(io.StringIO()):
            rc = w.main(args)
        self.assertEqual(rc, 0)
        self.assertTrue((out_dir / "apply-receipt.json").is_file())
        rec = json.loads((ev_dir / w.PRE_TXN_RECORD_NAME).read_text(encoding="utf-8"))
        self.assertTrue(rec["passed"])
        self.assertEqual(rec["shortfall_bytes"], 0)
        bind = json.loads((ev_dir / w.POST_APPLY_BINDING_NAME).read_text(encoding="utf-8"))
        self.assertTrue(bind["all_checks_passed"])
        self.assertEqual(bind["pre_transaction_record"]["sha256"], w.sha_file(ev_dir / w.PRE_TXN_RECORD_NAME))

    def test_pre_copy_floor_wiring_to_generic(self):
        captured = {}
        class FakeGeneric:
            def verify_window_proof(self, *a, **kw):
                return {"ok": True}
            def apply_transaction(self, *a, **kw):
                return {"sentinel": True}
            def apply_bundle(self, rule_path, rule_sha, profile, source_path, work_root, output_dir, output_name,
                             window_path, min_headroom_bytes, fault_after_update, fault_after_commit):
                captured["min_headroom_bytes"] = min_headroom_bytes
                captured["rule_sha"] = rule_sha
                raise RuntimeError("stop_after_capture")
        args = SimpleNamespace(
            generic_entry=str(self.generic_path), expected_generic_sha256=self.generic_sha,
            rule_bundle=str(self.bundle), rule_sha256=self.bundle_sha, source=str(self.fixture),
            source_sha256=None, profile="sample", work_root=str(self.td),
            output_dir=str(self.td / "precopy-out"), output_name=None,
            window_proof=None, evidence_dir=str(self.td / "precopy-ev"),
        )
        with mock.patch.object(w, "load_generic_entry", return_value=FakeGeneric()):
            with self.assertRaises(RuntimeError):
                w.run_apply(args)
        self.assertEqual(captured["min_headroom_bytes"], self.thresholds["pre_copy_required_bytes"])
        self.assertNotEqual(captured["min_headroom_bytes"], 268435456)


if __name__ == "__main__":
    unittest.main()
