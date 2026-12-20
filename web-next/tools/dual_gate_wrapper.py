#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Portable b405 v1.2 two-phase headroom wrapper for unchanged generic_single_copy_entry.py.

This wrapper does not implement copying or SQLite transactions. It delegates the
actual work to generic_single_copy_entry.py (expected sha256
c6b7e3896c74d3887cc282959ded51822f8163fdd1e69cd061a6388c55adb095):

  pre-copy floor         = source_bytes + pre_transaction_floor
  journal_bound          = source_bytes + 16 MiB
  pre_transaction_floor  = journal_bound + 256 MiB + 32 MiB
                         = source_bytes + 16 MiB + 256 MiB + 32 MiB

The generic entry already enforces the pre-copy floor when given
min_headroom_bytes. This wrapper additionally wraps the module's
apply_transaction callable so that, immediately after the generic entry has
finished copying/verifying the output and immediately before BEGIN IMMEDIATE,
live disk free space is remeasured and hard-rejected if below pre_transaction_floor.
It writes a small pre-transaction record bound to generic entry, bundle, window
proof (real profile), source, output target and receipt target, and after a
successful apply writes a small post-apply receipt binding record.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import shutil
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

MIB = 1024 * 1024
JOURNAL_GROWTH_BYTES = 16 * MIB
SAME_DISK_REMAIN_BYTES = 256 * MIB
FLUCTUATION_BUFFER_BYTES = 32 * MIB
OVERHEAD_BYTES = JOURNAL_GROWTH_BYTES + SAME_DISK_REMAIN_BYTES + FLUCTUATION_BUFFER_BYTES

DEFAULT_GENERIC_ENTRY_NAME = "generic_single_copy_entry.py"
DEFAULT_GENERIC_SHA256 = "c6b7e3896c74d3887cc282959ded51822f8163fdd1e69cd061a6388c55adb095"
PRE_TXN_RECORD_NAME = "05-pre-transaction-headroom.json"
POST_APPLY_BINDING_NAME = "06-post-apply-receipt-binding.json"


class WrapperError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def sha_file(path: Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def pin_file(path: Any) -> dict[str, Any]:
    p = Path(path).resolve()
    if not p.is_file():
        raise WrapperError("file_missing", f"file missing: {p}")
    return {"path": p.as_posix(), "bytes": p.stat().st_size, "sha256": sha_file(p)}


def write_new_json(path: Path, obj: dict[str, Any]) -> dict[str, Any]:
    path = Path(path)
    if path.exists():
        raise WrapperError("evidence_exists", f"refuse overwrite evidence: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    with path.open("xb") as f:
        f.write(raw)
    return {"path": path.resolve().as_posix(), "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}


def compute_thresholds(source_bytes: int) -> dict[str, int]:
    if not isinstance(source_bytes, int) or source_bytes < 0:
        raise WrapperError("source_bytes_bad", f"source_bytes must be non-negative int: {source_bytes!r}")
    journal_bound = source_bytes + JOURNAL_GROWTH_BYTES
    pre_txn = journal_bound + SAME_DISK_REMAIN_BYTES + FLUCTUATION_BUFFER_BYTES
    pre_copy = source_bytes + pre_txn
    return {
        "source_bytes": source_bytes,
        "journal_growth_and_header_margin_bytes": JOURNAL_GROWTH_BYTES,
        "same_disk_remaining_bytes": SAME_DISK_REMAIN_BYTES,
        "fluctuation_buffer_bytes": FLUCTUATION_BUFFER_BYTES,
        "overhead_total_bytes": OVERHEAD_BYTES,
        "journal_bound_bytes": journal_bound,
        "pre_transaction_required_bytes": pre_txn,
        "pre_copy_required_bytes": pre_copy,
    }


def load_generic_entry(path: Path, expected_sha256: str) -> Any:
    p = Path(path).resolve()
    if not p.is_file():
        raise WrapperError("generic_entry_missing", f"generic entry missing: {p}")
    actual = sha_file(p)
    if actual != expected_sha256:
        raise WrapperError("generic_entry_sha_mismatch", f"generic entry sha {actual} != expected {expected_sha256}")
    spec = importlib.util.spec_from_file_location("generic_single_copy_entry_runtime", str(p))
    if spec is None or spec.loader is None:
        raise WrapperError("generic_entry_load_failed", f"cannot load generic entry: {p}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _norm_path(value: Any) -> str:
    return os.path.normcase(str(Path(value).resolve()))


def _path_within(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def build_context(
    generic_module: Any,
    generic_path: Path,
    generic_sha256: str,
    rule_bundle: Path,
    rule_sha256: str,
    source: Path,
    profile: str,
    work_root: str,
    output_dir: Path,
    output_name: str | None,
    window_proof: Path | None,
    evidence_dir: Path,
    source_sha256_expected: str | None = None,
) -> dict[str, Any]:
    if profile not in ("real", "sample"):
        raise WrapperError("profile_bad", f"unsupported profile: {profile}")
    bundle_pin = pin_file(rule_bundle)
    if bundle_pin["sha256"] != rule_sha256:
        raise WrapperError("bundle_sha_mismatch", f"bundle sha {bundle_pin['sha256']} != expected {rule_sha256}")
    bundle = json.loads(Path(rule_bundle).read_text(encoding="utf-8"))
    source_pin = bundle.get("source_pin") or {}
    if not isinstance(source_pin, dict) or "bytes" not in source_pin or "sha256" not in source_pin:
        raise WrapperError("source_pin_missing", "bundle source_pin bytes/sha256 required")
    src = Path(source).resolve()
    if not src.is_file():
        raise WrapperError("source_missing", f"source missing: {src}")
    source_bytes = src.stat().st_size
    if source_bytes != int(source_pin["bytes"]):
        raise WrapperError("source_bytes_binding_mismatch", f"source bytes {source_bytes} != bundle {source_pin['bytes']}")
    if source_sha256_expected is not None and source_sha256_expected != source_pin["sha256"]:
        raise WrapperError("source_sha_binding_mismatch", "explicit source sha does not match bundle source_pin")
    thresholds = compute_thresholds(source_bytes)
    target_name = output_name or bundle.get("output_target_name") or f"T{bundle.get('year')}.gpkg"
    out_dir = Path(output_dir).resolve()
    target = out_dir / target_name
    receipt_target = out_dir / "apply-receipt.json"

    window_info = None
    if profile == "real":
        if window_proof is None or not Path(window_proof).is_file():
            raise WrapperError("window_proof_required", "--window-proof file is required for real profile")
        wp = Path(window_proof).resolve()
        verify = getattr(generic_module, "verify_window_proof", None)
        if verify is not None:
            verify("real", wp, rule_sha256)
        wdoc = json.loads(wp.read_text(encoding="utf-8"))
        if wdoc.get("rule_sha256") != rule_sha256:
            raise WrapperError("window_bundle_binding_mismatch", "window proof rule_sha256 missing or does not match bundle sha")
        if wdoc.get("source") is not None and _norm_path(wdoc["source"]) != _norm_path(src):
            raise WrapperError("window_source_binding_mismatch", "window proof source path does not match source")
        if wdoc.get("source_sha256_pin") is not None and wdoc["source_sha256_pin"] != source_pin["sha256"]:
            raise WrapperError("window_source_sha_binding_mismatch", "window proof source_sha256_pin does not match bundle source pin")
        if wdoc.get("source_bytes") is not None and int(wdoc["source_bytes"]) != source_bytes:
            raise WrapperError("window_source_bytes_binding_mismatch", "window proof source_bytes does not match source")
        if wdoc.get("source") is None and wdoc.get("source_sha256_pin") is None:
            raise WrapperError("window_source_binding_missing", "window proof does not bind source path or source sha")
        window_info = pin_file(wp)
        window_info.update({
            "rule_sha256": wdoc.get("rule_sha256"),
            "window_granted": wdoc.get("window_granted"),
            "clear_for_real_copy": wdoc.get("clear_for_real_copy"),
        })
    elif window_proof is not None:
        window_info = pin_file(window_proof)

    ev_dir = Path(evidence_dir).resolve()
    if _path_within(ev_dir, out_dir):
        raise WrapperError("evidence_dir_inside_output", "evidence-dir must be outside output-dir")
    if (ev_dir / PRE_TXN_RECORD_NAME).exists() or (ev_dir / POST_APPLY_BINDING_NAME).exists():
        raise WrapperError("evidence_exists", f"pre-existing evidence in {ev_dir}")

    return {
        "profile": profile,
        "work_root": str(work_root),
        "output_dir": out_dir.as_posix(),
        "output_target_name": target_name,
        "output_target": target.as_posix(),
        "apply_receipt_target": receipt_target.as_posix(),
        "evidence_dir": ev_dir.as_posix(),
        "source": src.as_posix(),
        "source_bytes": source_bytes,
        "source_sha256": source_pin["sha256"],
        "source_sha256_binding": "bundle.source_pin; generic apply stream-verifies before pre-transaction hook",
        "bundle": {**bundle_pin, "rule_sha256": rule_sha256},
        "window_proof": window_info,
        "generic_entry": {"path": Path(generic_path).resolve().as_posix(), "bytes": Path(generic_path).stat().st_size, "sha256": generic_sha256},
        "thresholds": thresholds,
        "output_binding_target": {
            "output_dir": out_dir.as_posix(),
            "output_target": target.as_posix(),
            "apply_receipt_target": receipt_target.as_posix(),
        },
    }


def make_pre_transaction_hook(
    generic_module: Any,
    context: dict[str, Any],
    evidence_dir: Path,
    original_apply_transaction: Callable[..., Any],
    disk_usage_fn: Callable[[Any], Any] | None = None,
    now_fn: Callable[[], str] = now_iso,
) -> Callable[..., Any]:
    """Return a drop-in replacement for generic_module.apply_transaction.

    The returned function checks live free space immediately after the generic
    copy/verification path and immediately before calling original_apply_transaction
    (which opens BEGIN IMMEDIATE). It never calls original_apply_transaction when
    the pre-transaction floor is not met.
    """
    ev_dir = Path(evidence_dir).resolve()
    record_path = ev_dir / PRE_TXN_RECORD_NAME
    usage_fn = disk_usage_fn or shutil.disk_usage
    expected_source = context["source"]
    expected_source_bytes = context["source_bytes"]
    expected_source_sha = context["source_sha256"]
    thresholds = context["thresholds"]

    def hook(db_path: Any, plan: dict[str, Any], bundle: dict[str, Any], fault_after_update: bool = False) -> Any:
        plan_source = plan.get("source")
        if plan_source is None or _norm_path(plan_source) != _norm_path(expected_source):
            raise WrapperError("source_binding_mismatch", "plan source does not match wrapper-bound source")
        if int(plan.get("source_bytes", -1)) != expected_source_bytes:
            raise WrapperError("source_bytes_binding_mismatch", "plan source_bytes does not match wrapper-bound source")
        if plan.get("source_sha256") != expected_source_sha:
            raise WrapperError("source_sha_binding_mismatch", "plan source_sha256 does not match wrapper-bound source")
        if _norm_path(db_path) != _norm_path(context["output_target"]):
            raise WrapperError("output_binding_mismatch", "apply_transaction target does not match wrapper-bound output target")
        dbp = Path(db_path)
        if not dbp.is_file():
            raise WrapperError("copied_output_missing", f"copied output file missing before pre-transaction check: {dbp}")
        if dbp.stat().st_size != expected_source_bytes:
            raise WrapperError("copied_output_bytes_mismatch", "copied output bytes do not match source preimage bytes")
        current_thresholds = compute_thresholds(expected_source_bytes)
        if current_thresholds != thresholds:
            raise WrapperError("threshold_binding_mismatch", "thresholds drifted from bound context")
        probe = dbp.parent
        usage = usage_fn(str(probe))
        free = int(usage.free)
        required = int(thresholds["pre_transaction_required_bytes"])
        shortfall = max(0, required - free)
        passed = free >= required
        binding_core = {
            "profile": context["profile"],
            "generic_entry": context["generic_entry"],
            "bundle": context["bundle"],
            "window_proof": context["window_proof"],
            "source": {
                "path": expected_source,
                "bytes": expected_source_bytes,
                "sha256": expected_source_sha,
                "sha256_binding": context["source_sha256_binding"],
            },
            "output_target": context["output_target"],
            "output_dir": context["output_dir"],
            "apply_receipt_target": context["apply_receipt_target"],
        }
        binding_can = json.dumps(binding_core, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        record = {
            "schema": "ctamap.generic-dual-gate.pre-transaction-headroom.v1",
            "checked_local": now_fn(),
            "stage": "after_copy_before_BEGIN_IMMEDIATE",
            "policy_version": "b405-v1.2",
            "probe_path": probe.resolve().as_posix(),
            "db_path": dbp.resolve().as_posix(),
            "source_bytes": expected_source_bytes,
            "required_bytes": required,
            "free_bytes": free,
            "thresholds": thresholds,
            "live": {"total_bytes": int(usage.total), "used_bytes": int(usage.used), "free_bytes": free},
            "passed": passed,
            "shortfall_bytes": shortfall,
            "checks": {
                "pre_transaction_ok_now": passed,
                "copied_output_exists": True,
                "copied_output_bytes": dbp.stat().st_size,
                "source_plan_matches_wrapper_binding": True,
                "original_apply_transaction_called": False,
            },
            "binding": binding_core,
            "binding_sha256": hashlib.sha256(binding_can).hexdigest(),
            "note": (
                "Portable scheduler stage-2 check executed immediately before BEGIN IMMEDIATE by wrapping "
                "generic_single_copy_entry.apply_transaction; threshold fixed to source_bytes + 16MiB + 256MiB + 32MiB; "
                "hard reject with no original transaction call if insufficient; no copy engine added."
            ),
        }
        write_new_json(record_path, record)
        if not passed:
            err_cls = getattr(generic_module, "EntryError", WrapperError)
            if err_cls is WrapperError:
                raise WrapperError("headroom_pre_transaction", f"pre-transaction free {free} < required {required}")
            raise err_cls("headroom_pre_transaction", f"pre-transaction free {free} < required {required}")
        try:
            result = original_apply_transaction(db_path, plan, bundle, fault_after_update=fault_after_update)
        except Exception:
            # Leave the failed 05 record intact; never retry or recopy in this wrapper.
            raise
        return result

    return hook


def bind_post_apply_receipt(context: dict[str, Any], result_receipt: dict[str, Any]) -> dict[str, Any]:
    receipt_path = Path(context["apply_receipt_target"])
    if not receipt_path.is_file():
        raise WrapperError("apply_receipt_missing", f"post-apply receipt missing: {receipt_path}")
    receipt_pin = pin_file(receipt_path)
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    checks = {
        "status_ok": receipt.get("status") == "ok",
        "profile_match": receipt.get("profile") == context["profile"],
        "rule_sha256_match": receipt.get("rule_sha256") == context["bundle"]["rule_sha256"],
        "source_path_match": receipt.get("source") is not None and _norm_path(receipt.get("source")) == _norm_path(context["source"]),
        "source_sha256_match": receipt.get("source_sha256_verified_streamed") == context["source_sha256"],
        "output_path_match": (receipt.get("output") or {}).get("path") is not None and _norm_path(receipt["output"]["path"]) == _norm_path(context["output_target"]),
        "output_bytes_match_target_stat": (receipt.get("output") or {}).get("bytes") == Path(context["output_target"]).stat().st_size,
        "result_matches_receipt": isinstance(result_receipt, dict) and result_receipt.get("rule_sha256") == context["bundle"]["rule_sha256"],
    }
    binding = {
        "schema": "ctamap.generic-dual-gate.post-apply-receipt-binding.v1",
        "created_local": now_iso(),
        "stage": "after_apply_receipt_written",
        "apply_receipt": receipt_pin,
        "pre_transaction_record": pin_file(Path(context["evidence_dir"]) / PRE_TXN_RECORD_NAME),
        "checks": checks,
        "all_checks_passed": all(checks.values()),
        "binding": {
            "generic_entry": context["generic_entry"],
            "bundle": context["bundle"],
            "window_proof": context["window_proof"],
            "source": {"path": context["source"], "bytes": context["source_bytes"], "sha256": context["source_sha256"]},
            "output_target": context["output_target"],
            "apply_receipt_target": context["apply_receipt_target"],
        },
    }
    if not binding["all_checks_passed"]:
        failed = [k for k, v in checks.items() if not v]
        write_new_json(Path(context["evidence_dir"]) / POST_APPLY_BINDING_NAME, binding)
        raise WrapperError("receipt_binding_mismatch", f"post-apply receipt binding failed: {failed}")
    write_new_json(Path(context["evidence_dir"]) / POST_APPLY_BINDING_NAME, binding)
    return {"receipt": receipt_pin, "post_apply_binding": pin_file(Path(context["evidence_dir"]) / POST_APPLY_BINDING_NAME), "all_checks_passed": True}


def run_apply(args: argparse.Namespace) -> dict[str, Any]:
    generic_path = Path(args.generic_entry)
    generic = load_generic_entry(generic_path, args.expected_generic_sha256)
    context = build_context(
        generic, generic_path, args.expected_generic_sha256,
        Path(args.rule_bundle), args.rule_sha256, Path(args.source), args.profile,
        args.work_root, Path(args.output_dir), args.output_name,
        Path(args.window_proof) if args.window_proof else None, Path(args.evidence_dir),
        args.source_sha256,
    )
    evidence_dir = Path(context["evidence_dir"])
    original_apply_transaction = generic.apply_transaction
    hook = make_pre_transaction_hook(generic, context, evidence_dir, original_apply_transaction)
    previous = generic.apply_transaction
    generic.apply_transaction = hook
    try:
        receipt = generic.apply_bundle(
            Path(args.rule_bundle), args.rule_sha256, args.profile, Path(args.source),
            args.work_root, Path(args.output_dir), args.output_name,
            Path(args.window_proof) if args.window_proof else None,
            context["thresholds"]["pre_copy_required_bytes"], False, False,
        )
        post_binding = bind_post_apply_receipt(context, receipt)
    finally:
        generic.apply_transaction = previous
    pre_txn_pin = pin_file(evidence_dir / PRE_TXN_RECORD_NAME)
    return {
        "ok": True,
        "profile": args.profile,
        "year": receipt.get("year"),
        "table": receipt.get("table"),
        "output": receipt.get("output"),
        "apply_receipt": pin_file(Path(context["apply_receipt_target"])),
        "pre_transaction_evidence": pre_txn_pin,
        "post_apply_binding": post_binding,
    }


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="command", required=True)
    p = sub.add_parser("apply", help="run generic apply with b405 v1.2 pre-copy + pre-transaction hard gates")
    p.add_argument("--generic-entry", default=str(Path(__file__).resolve().with_name(DEFAULT_GENERIC_ENTRY_NAME)))
    p.add_argument("--expected-generic-sha256", default=DEFAULT_GENERIC_SHA256)
    p.add_argument("--rule-bundle", required=True)
    p.add_argument("--rule-sha256", required=True)
    p.add_argument("--source", required=True)
    p.add_argument("--source-sha256", default=None, help="optional explicit expected source sha256; also checked against bundle source_pin")
    p.add_argument("--profile", required=True, choices=["real", "sample"])
    p.add_argument("--work-root", required=True)
    p.add_argument("--output-dir", required=True)
    p.add_argument("--output-name", default=None)
    p.add_argument("--window-proof", default=None)
    p.add_argument("--evidence-dir", required=True)
    return ap


def main(argv: list[str] | None = None) -> int:
    sys.dont_write_bytecode = True
    args = build_parser().parse_args(argv)
    try:
        if args.command == "apply":
            result = run_apply(args)
        else:
            raise WrapperError("bad_command", f"unknown command: {args.command}")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        err = {
            "ok": False,
            "command": getattr(args, "command", None),
            "error_code": getattr(exc, "code", type(exc).__name__),
            "message": str(exc),
        }
        print(json.dumps(err, ensure_ascii=False, indent=2))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
