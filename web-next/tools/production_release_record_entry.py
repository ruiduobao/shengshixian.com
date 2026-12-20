#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Fail-closed normal entry for public production release records.

The entry reads an authored public-safe record draft plus the raw production
promotion receipt, the dual-domain acceptance status and the public
availability contract.  It cross-checks the draft against those originals
before stamping the real issuance time and writing create-only record/pin
files.

Guards implemented (all fail closed, no network, stdlib only):
  1. two-level rollback semantics: new-production direct rollback is the
     pre-promotion canonical (``direct_rollback.previous_canonical_id`` /
     ``production_predecessor.canonical_id``); the older predecessor rollback
     is ``direct_rollback.target_id`` / ``production_predecessor.direct_rollback_id``;
     legacy confused ``components.deployment`` blocks are rejected;
  2. timestamps: promotion started / deployment created_on / deploy-stage
     finished / promotion finished are taken verbatim from the raw receipt;
     promotion finished may not be mis-filled with deploy-stage finished;
     generated_at is real issuance time (not activation time), must not precede
     promotion completion, and must match the pin;
  3. formal production deployment: receipt must be an ok single-attempt
     Cloudflare Pages production promotion for the exact target commit/tree on
     master with both public apex/www aliases and post-state canonical checks,
     not an old docs auto-build, preview or pages.dev deployment;
  4. whole acceptance: mandatory gate flags, all author-check origins
     (pages+figures passed==total), e9 browser evidence and data contract must
     all agree; partial/missing origins or claims beyond the contract fail.

CLI: ``python -B production_release_record_entry.py --draft ... --receipt ...
--acceptance ... --contract ... --out-dir ...``
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import re
import sys
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

APEX = "https://shengshixian.com"
WWW = "https://www.shengshixian.com"
PUBLIC_ALIASES = [APEX, WWW]
NEW_RECEIPT_SCHEMA = "ctamap.national_successor.production_promotion_receipt.v1"
EXPECTED_ACCEPTANCE_SCHEMA = "ctamap.national_formal_production_dual_domain.acceptance_status.v1"
EXPECTED_CONTRACT_SCHEMA = "ctamap.public-availability-contract.v1"
FULL_MAP_YEARS = tuple(range(1949, 2027))
REQUIRED_DOWNLOAD_YEAR = 1999
REQUIRED_CORE_GATE_KEYS = (
    "productionReceiptAndPins",
    "sameDeploymentExactApexWww",
    "authorPageFigurePinsAllOrigins",
    "rollbackAndPreviewPreservation",
    "e9FormalBrowserRaw",
    "allMandatoryComplete",
    "finalInScopePass",
)
RECORD_SCHEMA = "ctamap.public-release-record.v1"
PIN_SCHEMA = "ctamap.public-release-record.pin.v1"
FINAL_STATUS = "FINAL_REGISTERED_PUBLIC_RELEASE_RECORD"

SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
SHA1_RE = re.compile(r"^[0-9a-f]{40}$")
UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)
WINDOWS_PATH_RE = re.compile(r"(?i)(?<![A-Za-z0-9])[A-Za-z]:[\\/]")
INTERNAL_HOSTS = ("pages.dev", "github.io", "workers.dev", "vercel.app", "netlify.app")
FORBIDDEN_TEXT = (
    ("local_path", WINDOWS_PATH_RE),
    ("pages_dev", re.compile(r"(?i)pages\.dev")),
    ("github_pages", re.compile(r"(?i)github\.io")),
    ("workers_dev", re.compile(r"(?i)workers\.dev")),
    ("placeholder_secret", re.compile(r"\{\{")),
    ("user_profile", re.compile(r"(?i)(?:Users[\\/]|Administrator)")),
)

REQUIRED_MANDATORY_TRUE = (
    "productionReceiptAndPins",
    "sameDeploymentExactApexWww",
    "authorPageFigurePinsAllOrigins",
    "rollbackAndPreviewPreservation",
    "e9FormalBrowserRaw",
    "allMandatoryComplete",
    "finalInScopePass",
    "disclosedNationalFetchObservation",
    "noZeroNationalClaim",
)
# These observations are allowed to be false only when the record discloses
# coordinator-relayed 304c evidence without a standalone HTTP original.
ALLOWED_FALSE_WITH_DISCLOSURE = {"304cRawPinned", "304cStandaloneHttpFilePinned"}

REQUIRED_POST_CHECKS = (
    "canonical_commit_exact",
    "canonical_is_new_production_deployment",
    "production_apex_www_in_same_deployment_aliases",
    "same_deployment_record_exact_and_alias",
    "direct_rollback_retained_success",
)


class ReleaseRecordError(ValueError):
    def __init__(self, errors):
        self.errors = sorted(set(errors))
        super().__init__("; ".join(self.errors))


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_sha256(value) -> bool:
    return isinstance(value, str) and bool(SHA256_RE.fullmatch(value))


def _is_sha1(value) -> bool:
    return isinstance(value, str) and bool(SHA1_RE.fullmatch(value))


def _is_uuid(value) -> bool:
    return isinstance(value, str) and bool(UUID_RE.fullmatch(value))


def _short(uid) -> str:
    return uid.split("-")[0] if isinstance(uid, str) else ""


def _json_load(path):
    with open(path, "r", encoding="utf-8") as stream:
        return json.load(stream)


def _parse_iso(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _same_instant(left, right):
    a, b = _parse_iso(left), _parse_iso(right)
    return bool(a is not None and b is not None and a == b)


def _dict(value):
    return value if isinstance(value, dict) else {}


def _list(value):
    return value if isinstance(value, list) else []


def _get(container, *keys, default=None):
    cur = container
    for key in keys:
        if not isinstance(cur, dict) or key not in cur:
            return default
        cur = cur[key]
    return cur


def _validate_receipt_and_deployment(receipt, acceptance, record, errors):
    """Formal production deployment / old-docs masquerade guards."""
    if not isinstance(receipt, dict):
        errors.add("raw_receipt_not_object")
        return None
    if receipt.get("ok") is not True or receipt.get("failures") != []:
        errors.add("raw_promotion_not_ok")
    if receipt.get("schema") != NEW_RECEIPT_SCHEMA:
        errors.add("raw_receipt_schema_unsupported")
    mode = receipt.get("mode")
    if not isinstance(mode, str) or "production" not in mode.lower():
        errors.add("raw_receipt_not_production_mode")

    deploy = _dict(receipt.get("deploy"))
    target = _dict(receipt.get("target"))
    post = _dict(receipt.get("post_state"))
    post_checks = _dict(post.get("checks"))
    state_after = _dict(post.get("state_after"))
    counts = _dict(receipt.get("counts"))

    deploy_id = deploy.get("deployment_id")
    deploy_short = deploy.get("deployment_short_id")
    commit = target.get("commit")
    tree = target.get("tree")
    if not _is_uuid(deploy_id):
        errors.add("raw_deploy_id_invalid")
    if deploy_short != _short(deploy_id):
        errors.add("raw_deploy_short_id_mismatch")
    if deploy.get("stage_status") != "success":
        errors.add("raw_deploy_stage_not_success")
    if deploy.get("wrangler_rc") != 0 or deploy.get("timed_out") is not False:
        errors.add("raw_deploy_failed_or_timed_out")
    if deploy.get("attempt_count") != 1:
        errors.add("raw_deploy_attempt_count_not_single")
    if not _is_sha1(commit) or not _is_sha1(tree):
        errors.add("raw_target_commit_tree_invalid")
    if target.get("short") != (commit[:7] if isinstance(commit, str) else ""):
        errors.add("raw_target_short_mismatch")
    for key in ("manifest_sha256", "worker_sha256", "build_receipt_sha256"):
        if not _is_sha256(target.get(key)):
            errors.add("raw_target_hash_invalid:" + key)
    if deploy.get("commit_hash") != commit:
        errors.add("raw_deploy_commit_mismatch_docs_or_old_build")
    if deploy.get("branch") != "master" or target.get("branch") != "master":
        errors.add("raw_deploy_branch_not_master")

    aliases = deploy.get("aliases")
    if aliases != PUBLIC_ALIASES:
        errors.add("raw_deploy_aliases_not_exact_public_dual_domain")
    deploy_url = deploy.get("deployment_url")
    parsed_deploy_url = urlparse(deploy_url) if isinstance(deploy_url, str) else None
    if (
        parsed_deploy_url is None
        or parsed_deploy_url.scheme != "https"
        or not parsed_deploy_url.hostname
        or not parsed_deploy_url.hostname.endswith(".pages.dev")
        or parsed_deploy_url.hostname.split(".")[0] != deploy_short
    ):
        errors.add("raw_deploy_exact_url_invalid")
    elif any(host in parsed_deploy_url.hostname.lower() for host in ("github.io", "workers.dev")):
        errors.add("raw_deploy_exact_url_not_cloudflare_pages")

    command = deploy.get("command_sanitized")
    if not isinstance(command, list) or not all(isinstance(x, str) for x in command):
        errors.add("raw_deploy_command_missing")
    else:
        for required_token in ("pages", "deploy", "--branch", "master", "--commit-hash",
                               "--project-name", commit if isinstance(commit, str) else ""):
            if required_token not in command:
                errors.add("raw_deploy_command_not_formal_pages_production")
                break
        if any("docs" in token.lower() or "vuepress" in token.lower() for token in command):
            errors.add("raw_deploy_command_looks_like_docs_auto_build")

    for key in REQUIRED_POST_CHECKS:
        if post_checks.get(key) is not True:
            errors.add("raw_post_check_failed:" + key)
    if state_after.get("canonical_id") != deploy_id:
        errors.add("raw_post_canonical_id_mismatch")
    if state_after.get("canonical_commit") != commit:
        errors.add("raw_post_canonical_commit_mismatch")
    if state_after.get("canonical_aliases") != PUBLIC_ALIASES:
        errors.add("raw_post_canonical_aliases_mismatch")
    domains = _list(state_after.get("domains"))
    if "shengshixian.com" not in domains or "www.shengshixian.com" not in domains:
        errors.add("raw_post_public_domains_missing")

    # Acceptance deployment must bind to the same formal production deployment.
    acc = _dict(acceptance)
    acc_dep = _dict(acc.get("deployment"))
    if acc_dep.get("deployment_id") != deploy_id:
        errors.add("acceptance_deployment_id_mismatch")
    if acc_dep.get("deployment_short_id") != deploy_short:
        errors.add("acceptance_deployment_short_mismatch")
    if acc_dep.get("aliases") != PUBLIC_ALIASES or _list(acc_dep.get("aliases")) != PUBLIC_ALIASES:
        errors.add("acceptance_aliases_not_exact_public_dual_domain")
    if acc_dep.get("dual_domain_apex") != APEX or acc_dep.get("dual_domain_www") != WWW:
        errors.add("acceptance_dual_domain_mismatch")
    if acc_dep.get("exact_url") != deploy_url:
        errors.add("acceptance_exact_url_mismatch")
    if acc_dep.get("stage_status") != "success" or acc_dep.get("wrangler_rc") != 0:
        errors.add("acceptance_deployment_not_success")
    if acc_dep.get("attempt_count") != 1 or acc_dep.get("same_deployment_record_only") is not True:
        errors.add("acceptance_same_deployment_unproven")

    same_target = _dict(acc.get("sameTargetPackage"))
    for key in ("commit", "tree", "short", "manifest_sha256", "worker_sha256", "build_receipt_sha256"):
        if same_target.get(key) != target.get(key):
            errors.add("acceptance_target_package_mismatch:" + key)
    if same_target.get("package_files") != counts.get("package_files"):
        errors.add("acceptance_package_files_mismatch")
    if same_target.get("package_bytes") != counts.get("package_bytes"):
        errors.add("acceptance_package_bytes_mismatch")

    # Record website release deployment must not blur preview/docs/old builds.
    w = _get(record, "components", "website_release", default={})
    w = _dict(w)
    production = _dict(w.get("production"))
    if production.get("environment") != "production" or production.get("canonical") is not True:
        errors.add("record_production_environment_not_canonical")
    if production.get("deployment_id") != deploy_id or production.get("short_id") != deploy_short:
        errors.add("production_deployment_mismatch_docs_or_preview")
    if production.get("url") != APEX:
        errors.add("production_public_url_not_canonical_domain")
    if production.get("aliases") != PUBLIC_ALIASES:
        errors.add("production_aliases_not_exact_public_dual_domain")
    if production.get("branch") != "master" or production.get("stage_status") != "success":
        errors.add("production_branch_or_stage_invalid")
    for value in [production.get("url")] + _list(production.get("aliases")):
        if not isinstance(value, str) or not value.startswith("https://"):
            errors.add("production_public_origin_not_https")
            continue
        host = (urlparse(value).hostname or "").lower()
        if any(bad in host for bad in INTERNAL_HOSTS) or host in ("localhost", "127.0.0.1"):
            errors.add("production_docs_or_preview_target")
    if production.get("upload_attempt_count") != 1 or production.get("no_retry_no_redeploy") is not True:
        errors.add("production_retry_or_redeploy_flag_invalid")
    if production.get("promotion_receipt_ok") is not True or production.get("promotion_receipt_failures") != []:
        errors.add("production_promotion_receipt_not_ok")
    if not _is_sha256(production.get("promotion_receipt_sha256")):
        errors.add("production_promotion_receipt_sha_invalid")

    if w.get("version") != target.get("short") or w.get("commit") != commit or w.get("tree") != tree:
        errors.add("production_commit_mismatch_docs_or_old_build")
    w_sha = _dict(w.get("sha256"))
    if w_sha.get("manifest") != target.get("manifest_sha256"):
        errors.add("record_manifest_sha_mismatch")
    if w_sha.get("worker") != target.get("worker_sha256"):
        errors.add("record_worker_sha_mismatch")
    if w_sha.get("build_receipt") != target.get("build_receipt_sha256"):
        errors.add("record_build_receipt_sha_mismatch")
    pkg = _dict(w.get("package"))
    if pkg.get("files") != counts.get("package_files") or pkg.get("total_bytes") != counts.get("package_bytes"):
        errors.add("record_package_counts_mismatch")
    if pkg.get("build_receipt_sha256") != target.get("build_receipt_sha256") or pkg.get("frozen_unchanged") is not True:
        errors.add("record_package_binding_invalid")

    preview = _dict(w.get("preview"))
    handshake = _dict(receipt.get("handshake"))
    admission = _dict(handshake.get("independent_pass_validation"))
    if preview.get("deployment_id") != admission.get("preview_deployment_id"):
        errors.add("preview_deployment_id_mismatch")
    if preview.get("environment") != "preview":
        errors.add("preview_environment_invalid")
    for key in ("manifest_sha256", "worker_sha256", "build_receipt_sha256"):
        if preview.get(key) != target.get(key):
            errors.add("preview_package_mismatch:" + key)
    if preview.get("same_package_as_production") is not True:
        errors.add("preview_not_same_package")
    if preview.get("final_admission_pointer_sha256") != _get(handshake, "independent_pass", "actual_sha256"):
        errors.add("preview_admission_pointer_mismatch")
    return {
        "deploy_id": deploy_id,
        "deploy_short": deploy_short,
        "commit": commit,
        "tree": tree,
        "deploy": deploy,
        "target": target,
        "counts": counts,
        "deploy_url": deploy_url,
        "receipt": receipt,
    }


def _validate_rollback(receipt, record, errors):
    w = _dict(_get(record, "components", "website_release", default={}))
    components = _dict(_get(record, "components", default={}))
    if set(components.keys()) != {"website_release"}:
        errors.add("legacy_or_unexpected_components_block")
        legacy = _dict(components.get("deployment"))
        if legacy.get("predecessor_deployment_id") and legacy.get("direct_rollback_deployment_id"):
            errors.add("legacy_rollback_semantics_confusion")
    direct_raw = _dict(receipt.get("direct_rollback"))
    pred_raw = _dict(receipt.get("production_predecessor"))
    previous_canonical = direct_raw.get("previous_canonical_id")
    target_id = direct_raw.get("target_id")
    pred_canonical = pred_raw.get("canonical_id")
    pred_direct = pred_raw.get("direct_rollback_id")
    pred_commit = pred_raw.get("canonical_commit")
    if not all(isinstance(x, str) and x for x in
               (previous_canonical, target_id, pred_canonical, pred_direct)):
        errors.add("rollback_receipt_layers_unresolved")
        return
    if previous_canonical != pred_canonical:
        errors.add("rollback_receipt_direct_layers_disagree")
    if target_id != pred_direct:
        errors.add("rollback_receipt_predecessor_layers_disagree")
    direct_id = previous_canonical
    secondary_id = target_id
    if direct_id == secondary_id:
        errors.add("rollback_receipt_layers_identical")
    if not (_is_uuid(direct_id) and _is_uuid(secondary_id)):
        errors.add("rollback_receipt_ids_invalid")
    if direct_raw.get("retained_live_production_success") is not True:
        errors.add("rollback_receipt_retention_unproven")
    if direct_raw.get("previous_canonical_retained_production_success") is False:
        errors.add("rollback_receipt_previous_canonical_not_retained")
    if not _is_sha1(pred_commit):
        errors.add("rollback_receipt_predecessor_commit_invalid")

    direct = _dict(w.get("direct_rollback"))
    secondary = _dict(w.get("predecessor_rollback"))
    retention = _dict(w.get("rollback_retention"))
    if direct.get("deployment_id") == secondary_id:
        errors.add("rollback_layers_confused")
    if direct.get("deployment_id") != direct_id:
        errors.add("rollback_direct_mismatch")
    if _short(direct.get("deployment_id")) != direct.get("short_id"):
        errors.add("rollback_direct_short_mismatch")
    if direct.get("environment") != "production":
        errors.add("rollback_direct_not_production")
    if direct.get("role") != "direct_production_rollback_target":
        errors.add("rollback_direct_role_mismatch")
    if direct.get("commit") != pred_commit:
        errors.add("rollback_direct_commit_mismatch")
    if isinstance(pred_commit, str) and direct.get("version") != pred_commit[:7]:
        errors.add("rollback_direct_version_mismatch")
    if direct.get("retained") is not True or direct.get("retained_live_production_success") is not True:
        errors.add("rollback_direct_not_retained")
    if secondary.get("deployment_id") == direct_id:
        errors.add("rollback_layers_confused")
    if secondary.get("deployment_id") != secondary_id:
        errors.add("rollback_predecessor_mismatch")
    if _short(secondary.get("deployment_id")) != secondary.get("short_id"):
        errors.add("rollback_predecessor_short_mismatch")
    if secondary.get("environment") != "production":
        errors.add("rollback_predecessor_not_production")
    if secondary.get("role") != "predecessor_rollback_retained_second_level":
        errors.add("rollback_predecessor_role_mismatch")
    sec_commit = secondary.get("commit")
    if not _is_sha1(sec_commit) or secondary.get("version") != sec_commit[:7]:
        errors.add("rollback_predecessor_commit_or_version_invalid")
    if secondary.get("retained") is not True or secondary.get("retained_live_production_success") is not True:
        errors.add("rollback_predecessor_not_retained")
    if retention.get("policy") != "two_level_retention":
        errors.add("rollback_retention_policy_invalid")
    if retention.get("direct_rollback_for_current_production") != direct_id:
        errors.add("rollback_retention_direct_mismatch")
    if retention.get("predecessor_rollback_retained") != secondary_id:
        errors.add("rollback_retention_predecessor_mismatch")
    if retention.get("production_rollback_rehearsal_performed") is not False:
        errors.add("rollback_rehearsal_claim_unexpected")


def _validate_times(receipt, acceptance, record, errors, *, expected_generated_at=None,
                    now=None, record_mtime=None):
    w = _dict(_get(record, "components", "website_release", default={}))
    production = _dict(w.get("production"))
    deploy = _dict(receipt.get("deploy"))
    started = receipt.get("started_utc")
    created = deploy.get("created_on")
    deploy_finished = deploy.get("finished_utc")
    promotion_finished = receipt.get("finished_utc")
    raw_times = {
        "started": _parse_iso(started),
        "created": _parse_iso(created),
        "deploy_finished": _parse_iso(deploy_finished),
        "promotion_finished": _parse_iso(promotion_finished),
    }
    if any(value is None for value in raw_times.values()):
        errors.add("raw_receipt_times_invalid")
    else:
        if raw_times["started"] > raw_times["deploy_finished"]:
            errors.add("raw_time_order_invalid")
        if raw_times["started"] > raw_times["created"]:
            errors.add("raw_time_order_invalid")
        if raw_times["deploy_finished"] > raw_times["promotion_finished"]:
            errors.add("raw_time_order_invalid")
        if raw_times["created"] > raw_times["promotion_finished"]:
            errors.add("raw_time_order_invalid")

    expected_window = {
        "production_started": started,
        "production_created": created,
        "production_deploy_stage_finished": deploy_finished,
        "production_finished": promotion_finished,
    }
    window = _dict(w.get("window_utc"))
    if not window:
        errors.add("time_window_missing")
    stage_differs_from_finish = not _same_instant(promotion_finished, deploy_finished)
    for key, expected in expected_window.items():
        if window.get(key) != expected:
            errors.add("time_window_mismatch:" + key)
            if key == "production_finished" and stage_differs_from_finish and _same_instant(window.get(key), deploy_finished):
                errors.add("time_promotion_finished_misassigned_deploy_stage")
    prod_expected = {
        "promotion_started_utc": started,
        "created_on": created,
        "deploy_stage_finished_utc": deploy_finished,
        "promotion_finished_utc": promotion_finished,
    }
    for key, expected in prod_expected.items():
        if production.get(key) != expected:
            errors.add("production_time_mismatch:" + key)
            if key == "promotion_finished_utc" and stage_differs_from_finish and _same_instant(production.get(key), deploy_finished):
                errors.add("time_promotion_finished_misassigned_deploy_stage")
    observed = _dict(record.get("deployment_status_observed_window"))
    observed_expected = {
        "production_promotion_started_utc": started,
        "production_deployment_created_utc": created,
        "production_deploy_stage_finished_utc": deploy_finished,
        "production_promotion_finished_utc": promotion_finished,
    }
    if not observed:
        errors.add("observed_window_missing")
    for key, expected in observed_expected.items():
        if observed.get(key) != expected:
            errors.add("observed_window_time_mismatch:" + key)
            if key == "production_promotion_finished_utc" and stage_differs_from_finish and _same_instant(observed.get(key), deploy_finished):
                errors.add("time_promotion_finished_misassigned_deploy_stage")

    browser_window = _dict(_get(acceptance, "e9FormalProductionBrowser", "observed_window_utc"))
    first, last, finished = browser_window.get("first"), browser_window.get("last"), browser_window.get("finished")
    if not (isinstance(first, str) and isinstance(last, str) and isinstance(finished, str)):
        errors.add("acceptance_browser_window_missing")
    else:
        if not (_parse_iso(first) and _parse_iso(last) and _parse_iso(finished)):
            errors.add("acceptance_browser_window_invalid")
        else:
            if _parse_iso(first) > _parse_iso(last) or _parse_iso(last) > _parse_iso(finished):
                errors.add("acceptance_browser_window_order_invalid")
        if window.get("e9_core_first_capture") != first:
            errors.add("browser_time_mismatch:first")
        if window.get("e9_core_last_capture") != last:
            errors.add("browser_time_mismatch:last")
        if window.get("e9_core_finished") != finished:
            errors.add("browser_time_mismatch:finished")
        if observed.get("browser_first_capture_utc") != first:
            errors.add("observed_browser_time_mismatch:first")
        if observed.get("browser_last_capture_utc") != last:
            errors.add("observed_browser_time_mismatch:last")
        if observed.get("browser_finished_utc") != finished:
            errors.add("observed_browser_time_mismatch:finished")
        core_obs = _dict(_get(w, "observation_time_only", "e9_core_observed_window_utc"))
        if core_obs.get("first_capture") != first or core_obs.get("last_capture") != last or core_obs.get("finished") != finished:
            errors.add("observation_time_only_browser_mismatch")
        if _parse_iso(first) and _parse_iso(promotion_finished) and _parse_iso(first) < _parse_iso(promotion_finished):
            errors.add("browser_observation_before_promotion_finished")

    gen_raw = record.get("generated_at")
    gen_dt = _parse_iso(gen_raw)
    if gen_dt is None:
        errors.add("generated_at_invalid")
    else:
        if _parse_iso(promotion_finished) and gen_dt < _parse_iso(promotion_finished):
            errors.add("generated_at_before_promotion_finished")
        if gen_dt.microsecond != 0:
            errors.add("generated_at_precision_invalid")
        if expected_generated_at is not None and gen_raw != expected_generated_at:
            errors.add("generated_at_not_issuance_time")
        if now is not None:
            if now.tzinfo is None:
                errors.add("now_timezone_required")
            else:
                expected_now = now.astimezone().isoformat(timespec="seconds")
                if gen_raw != expected_now:
                    errors.add("generated_at_not_issuance_time")
                promo_dt = _parse_iso(promotion_finished)
                if promo_dt and gen_dt < promo_dt:
                    errors.add("generated_at_before_promotion_finished")
                delta = abs((now - gen_dt).total_seconds())
                if delta > 2:
                    errors.add("generated_at_not_now")
        if record_mtime is not None:
            delta = abs((record_mtime - gen_dt).total_seconds())
            if delta > 3:
                errors.add("generated_at_does_not_match_mtime")


def _validate_acceptance(receipt, acceptance, contract, record, receipt_sha, errors):
    if not isinstance(acceptance, dict):
        errors.add("acceptance_not_object")
        return
    acceptance_schema = acceptance.get("schema")
    if not isinstance(acceptance_schema, str) or not acceptance_schema:
        errors.add("acceptance_schema_missing")
    elif acceptance_schema != EXPECTED_ACCEPTANCE_SCHEMA:
        errors.add("acceptance_schema_unsupported")
    status = acceptance.get("status")
    if not isinstance(status, str) or not status.startswith("PASS_FINAL_IN_SCOPE"):
        errors.add("acceptance_not_full_in_scope_pass")
    if isinstance(status, str) and ("PARTIAL" in status.upper() or "FAIL" in status.upper()):
        errors.add("acceptance_partial_or_failed")

    acc_receipt = _dict(acceptance.get("productionReceipt"))
    if acc_receipt.get("sha256") != receipt_sha:
        errors.add("acceptance_receipt_sha_mismatch")
    if acc_receipt.get("schema") != receipt.get("schema") or acc_receipt.get("mode") != receipt.get("mode"):
        errors.add("acceptance_receipt_binding_mismatch")
    if acc_receipt.get("ok") is not True or acc_receipt.get("failures") != []:
        errors.add("acceptance_receipt_not_ok")

    summary = _dict(acceptance.get("mandatoryGateSummary"))
    if not summary:
        errors.add("acceptance_mandatory_gate_incomplete")
    for key in REQUIRED_CORE_GATE_KEYS:
        if summary.get(key) is not True:
            errors.add("acceptance_mandatory_gate_incomplete")
            errors.add("acceptance_mandatory_gate_missing:" + key)
    record_text = json.dumps(record, ensure_ascii=False).lower()
    for key, value in summary.items():
        if value is not True:
            if key in ALLOWED_FALSE_WITH_DISCLOSURE:
                if "304c" not in record_text or "relayed" not in record_text:
                    errors.add("relayed_evidence_undisclosed")
            else:
                errors.add("acceptance_mandatory_gate_incomplete")
                errors.add("acceptance_mandatory_gate_failed:" + str(key))

    items = _list(acceptance.get("items"))
    if not items:
        errors.add("acceptance_items_missing")
    for item in items:
        if not isinstance(item, dict):
            errors.add("acceptance_items_invalid")
            continue
        item_status = str(item.get("status", ""))
        if any(word in item_status.upper() for word in (
                "FAIL", "PARTIAL", "SKIP", "PENDING", "BLOCKED", "MISSING",
                "NOT_RUN", "ERROR")):
            errors.add("acceptance_item_partial_or_failed")
        if str(item.get("id", "")).startswith("P0_") and not item_status.startswith("PASS_ACTUAL"):
            errors.add("acceptance_p0_item_not_actual_pass")

    counts = _dict(receipt.get("counts"))
    acc_counts = _dict(acceptance.get("counts")) or _dict(_get(acceptance, "checklist", "counts"))
    expected_counts = {}
    for key in ("page_pins", "figure_pins"):
        raw_value = counts.get(key)
        if key in acc_counts:
            acc_value = acc_counts.get(key)
            if acc_value != raw_value:
                errors.add("acceptance_counts_mismatch:" + key)
            expected_counts[key] = acc_value
        else:
            expected_counts[key] = raw_value
        if type(expected_counts[key]) is not int or expected_counts[key] < 0:
            errors.add("raw_counts_missing:" + key)
    for key, acc_value in acc_counts.items():
        if key in ("page_pins", "figure_pins"):
            continue
        if type(acc_value) is not int or acc_value < 0:
            errors.add("acceptance_counts_invalid:" + str(key))
        elif key in counts and acc_value != counts[key]:
            errors.add("acceptance_counts_mismatch:" + str(key))
    page_total = expected_counts["page_pins"]
    figure_total = expected_counts["figure_pins"]
    deploy = _dict(receipt.get("deploy"))
    author_checks = _dict(receipt.get("author_checks"))
    required_origins = {APEX, WWW, deploy.get("deployment_url")}
    if not required_origins.issubset(set(author_checks.keys())):
        errors.add("acceptance_author_origins_missing")
    if not author_checks:
        errors.add("acceptance_author_checks_missing")
    for origin, check in author_checks.items():
        check = _dict(check)
        if check.get("ok") is not True:
            errors.add("acceptance_author_pins_partial")
            continue
        if check.get("pages_failed") != [] or check.get("figures_failed") != []:
            errors.add("acceptance_author_pins_partial")
            continue
        if (
            check.get("pages_total") != page_total
            or check.get("pages_passed") != page_total
            or check.get("figures_total") != figure_total
            or check.get("figures_passed") != figure_total
        ):
            errors.add("acceptance_author_pins_partial")

    w = _dict(_get(record, "components", "website_release", default={}))
    rec_pins = _dict(_get(w, "public_pages_and_assets", "author_page_figure_pins", "canonical_and_both_public_domains"))
    vs_pins = _dict(_get(record, "verification_summary", "author_pins", "canonical_and_both_public_domains"))
    for pins in (rec_pins, vs_pins):
        if (
            pins.get("pages_passed") != page_total
            or pins.get("pages_total") != page_total
            or pins.get("figures_passed") != figure_total
            or pins.get("figures_total") != figure_total
            or pins.get("ok") is not True
        ):
            errors.add("record_author_pins_mismatch_or_partial")
    vs = _dict(record.get("verification_summary"))
    result = vs.get("result")
    if not isinstance(result, str) or not result.startswith("PASS_IN_SCOPE") or "PARTIAL" in result.upper():
        errors.add("record_acceptance_result_not_in_scope_pass")
    if vs.get("author_production_receipt_sha256") != receipt_sha:
        errors.add("record_receipt_sha_mismatch")
    disclosure_required = _get(acceptance, "mandatoryGateSummary", "disclosedNationalFetchObservation") is True
    if disclosure_required and _get(vs, "disclosed_national_fetch_observation", "occurred") is not True:
        errors.add("record_national_fetch_disclosure_missing")

    e9 = _dict(acceptance.get("e9FormalProductionBrowser"))
    target = _dict(receipt.get("target"))
    if e9.get("checks_all_true") is not True:
        errors.add("acceptance_browser_checks_not_all_true")
    e9_target = _dict(e9.get("target"))
    if (
        e9_target.get("commit") != target.get("commit")
        or e9_target.get("tree") != target.get("tree")
        or e9_target.get("deployment_id") != deploy.get("deployment_id")
    ):
        errors.add("acceptance_browser_target_mismatch")
    production = _dict(w.get("production"))
    e9_bindings = (
        (_get(e9, "raw", "sha256"), production.get("e9_production_browser_raw_sha256"),
         vs.get("e9_production_browser_raw_sha256"), "record_browser_raw_sha_mismatch"),
        (_get(e9, "signal", "sha256"), production.get("e9_production_browser_signal_sha256"),
         vs.get("e9_production_browser_signal_sha256"), "record_browser_signal_sha_mismatch"),
        (_get(e9, "supplement", "raw", "sha256"), production.get("e9_production_browser_supplement_raw_sha256"),
         vs.get("e9_production_browser_supplement_raw_sha256"), "record_browser_supplement_mismatch"),
        (_get(e9, "supplement", "signal", "sha256"), production.get("e9_supplement_signal_sha256"),
         vs.get("e9_supplement_signal_sha256"), "record_supplement_signal_mismatch"),
    )
    for evidence_value, prod_value, summary_value, code in e9_bindings:
        if evidence_value is None and prod_value is None and summary_value is None:
            continue
        if evidence_value != prod_value or evidence_value != summary_value:
            errors.add(code)
    if _get(e9, "supplement", "ok") is False:
        errors.add("acceptance_supplement_not_ok")

    _validate_data_scope(receipt, contract, record, acceptance, errors)


def _validate_data_scope(receipt, contract, record, acceptance, errors):
    if not isinstance(contract, dict):
        errors.add("contract_not_object")
        return
    contract_schema = contract.get("schema")
    if not isinstance(contract_schema, str) or not contract_schema:
        errors.add("contract_schema_missing")
    elif contract_schema != EXPECTED_CONTRACT_SCHEMA:
        errors.add("contract_schema_unsupported")
    years = _list(_get(contract, "map", "years"))
    files = _dict(contract.get("files"))
    valid_years = years == list(FULL_MAP_YEARS)
    if not valid_years:
        errors.add("contract_maps_years_invalid")
    available = files.get("availableYears")
    downloads_enabled = files.get("downloadsEnabled")
    available_shape_valid = (
        isinstance(available, list)
        and all(type(year) is int for year in available)
        and len(set(available)) == len(available)
    )
    empty_download = isinstance(available, list) and len(available) == 0
    missing_required_download = not (
        isinstance(available, list)
        and all(type(year) is int for year in available)
        and REQUIRED_DOWNLOAD_YEAR in available
    )
    out_of_range_download = not (
        isinstance(available, list)
        and all(type(year) is int and year in FULL_MAP_YEARS for year in available)
    )
    if not available_shape_valid or empty_download or missing_required_download or out_of_range_download:
        errors.add("contract_files_scope_invalid")
        if empty_download:
            errors.add("contract_downloads_empty")
        elif not missing_required_download:
            errors.add("contract_downloads_missing_1999")
        elif out_of_range_download:
            errors.add("contract_downloads_out_of_map_range")
        available = None
    if downloads_enabled is not True:
        errors.add("contract_files_scope_invalid")
        errors.add("contract_downloads_disabled_or_inconsistent")
        downloads_enabled = None
    if available is not None and downloads_enabled is None:
        errors.add("contract_downloads_disabled_or_inconsistent")
    counts = _dict(receipt.get("counts"))
    if valid_years and counts.get("map_years") != len(years):
        errors.add("raw_counts_map_years_mismatch")
    contract_detail = (
        _list(_get(contract, "map", "detailYears"))
        or _list(_get(contract, "map", "detail_years"))
        or _list(contract.get("detailYears"))
    )
    if contract_detail:
        if (
            all(type(year) is int for year in contract_detail)
            and len(set(contract_detail)) == len(contract_detail)
            and valid_years
            and all(years[0] <= year <= years[-1] for year in contract_detail)
        ):
            for source_label, source_counts in (
                ("raw", counts),
                ("acceptance", _dict(acceptance.get("counts")) or _dict(_get(acceptance, "checklist", "counts"))),
            ):
                if "detail_years" in source_counts and source_counts.get("detail_years") != len(contract_detail):
                    code = "raw_counts_detail_years_mismatch" if source_label == "raw" else "acceptance_counts_detail_years_mismatch"
                    errors.add(code)
        else:
            errors.add("contract_detail_years_invalid")
    w = _dict(_get(record, "components", "website_release", default={}))
    av = _dict(w.get("availability_scope"))
    ndb = _dict(_get(record, "verification_summary", "national_data_binding"))
    base_version = av.get("baseVersion")
    if not _is_sha256(base_version) or av.get("national_data_base_version") != base_version:
        errors.add("record_base_version_invalid")
    if ndb.get("baseVersion") != base_version:
        errors.add("record_national_data_binding_mismatch")
    for container in (contract, _dict(contract.get("map")), _dict(acceptance), _dict(_get(acceptance, "nationalDataBinding"))):
        contract_base = container.get("baseVersion") if isinstance(container, dict) else None
        if contract_base is not None and contract_base != base_version:
            errors.add("record_base_version_mismatch_contract")
            break
    expected_scope = {}
    if valid_years:
        expected_scope.update({
            "maps_continuous_year_range": [years[0], years[-1]],
            "maps_continuous": years == list(range(years[0], years[-1] + 1)),
            "maps_year_count": len(years),
        })
    if available is not None:
        expected_scope["files_available_years"] = available
    if downloads_enabled is not None:
        expected_scope["downloads_enabled"] = downloads_enabled
    email_verified = any([
        acceptance.get("emailOtpDeliveryVerified") is True,
        acceptance.get("approvalEmailDeliveryVerified") is True,
        acceptance.get("productionEmailOtpVerified") is True,
        acceptance.get("email_otp_delivery_verified") is True,
        acceptance.get("approval_email_delivery_verified") is True,
        _get(acceptance, "mandatoryGateSummary", "approvalEmailDeliveryVerified") is True,
    ])
    if "approval_email_delivery_claimed" in av or "approval_email_delivery_claimed" in ndb:
        expected_scope["approval_email_delivery_claimed"] = email_verified
    for key, expected in expected_scope.items():
        if av.get(key) != expected:
            errors.add("availability_scope_mismatch:" + key)
        if ndb.get(key) != expected:
            errors.add("national_data_binding_mismatch:" + key)
    if available is not None:
        expected_1960 = 1960 in available
        if "year_1960_download_available" in av and av.get("year_1960_download_available") is not expected_1960:
            errors.add("availability_scope_mismatch:year_1960_download_available")
        if "year_1960_download_available" in ndb and ndb.get("year_1960_download_available") is not expected_1960:
            errors.add("national_data_binding_mismatch:year_1960_download_available")
    # Claims exceeding the actual contract are a partial/overclaim failure.
    if available is not None:
        claimed_files = av.get("files_available_years")
        if isinstance(claimed_files, list):
            if any(year not in available for year in claimed_files):
                errors.add("availability_claim_exceeds_contract")
    if valid_years:
        claimed_range = av.get("maps_continuous_year_range")
        if isinstance(claimed_range, list) and len(claimed_range) == 2:
            if claimed_range[0] < years[0] or claimed_range[1] > years[-1] or claimed_range[0] > claimed_range[1]:
                errors.add("availability_claim_exceeds_contract")
        if av.get("maps_year_count") != len(years) or av.get("maps_continuous") is not (years == list(range(years[0], years[-1] + 1))):
            errors.add("availability_claim_exceeds_contract")


def _validate_public_safe(record, pin_bytes_text, errors):
    for obj in (record, pin_bytes_text):
        text = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False)
        for name, pattern in FORBIDDEN_TEXT:
            if pattern.search(text):
                errors.add("record_not_public_safe:" + name)
    if record.get("contains_local_absolute_paths") is not False:
        errors.add("record_local_path_flag_not_false")
    if record.get("contains_personal_data_or_credentials") is not False:
        errors.add("record_credentials_flag_not_false")


def validate_record(record, receipt, acceptance, contract, *, receipt_sha,
                    expected_generated_at=None, now=None, record_mtime=None):
    """Return sorted fail-closed error codes for record vs originals."""
    errors = set()
    if not isinstance(record, dict):
        return ["record_not_object"]
    if record.get("schema") != RECORD_SCHEMA:
        errors.add("record_schema_invalid")
    if not isinstance(record.get("record_id"), str) or not record["record_id"]:
        errors.add("record_id_invalid")
    if not isinstance(record.get("record_version"), str) or not record["record_version"]:
        errors.add("record_version_invalid")
    if type(record.get("revision")) is not int or record["revision"] < 1:
        errors.add("record_revision_invalid")
    if record.get("draft_status") != FINAL_STATUS:
        errors.add("record_draft_status_not_final_registered")
    if record.get("website_activation_status") != "production_deployed_verified":
        errors.add("record_activation_status_invalid")
    if record.get("deployment_status") != "production_live":
        errors.add("record_deployment_status_invalid")
    if not isinstance(record.get("limitations"), dict) or not _dict(record.get("limitations")):
        errors.add("record_limitations_missing")

    _validate_receipt_and_deployment(receipt, acceptance, record, errors)
    if isinstance(receipt, dict):
        production = _dict(_get(record, "components", "website_release", "production"))
        if production.get("promotion_receipt_sha256") != receipt_sha:
            errors.add("record_promotion_receipt_sha_mismatch")
    _validate_rollback(receipt, record, errors)
    _validate_times(receipt, acceptance, record, errors,
                    expected_generated_at=expected_generated_at, now=now,
                    record_mtime=record_mtime)
    _validate_acceptance(receipt, acceptance, contract, record, receipt_sha, errors)
    _validate_public_safe(record, "", errors)
    return sorted(errors)


def build_pin(record, record_bytes, record_file_name):
    return {
        "schema": PIN_SCHEMA,
        "record_file": record_file_name,
        "record_version": record["record_version"],
        "record_sha256": _sha256_bytes(record_bytes),
        "generated_at": record["generated_at"],
        "draft_status": record["draft_status"],
        "note": (
            f"Public-safe production release record {record['record_version']} for deployment "
            f"{_get(record, 'components', 'website_release', 'production', 'short_id')} / "
            f"{_get(record, 'components', 'website_release', 'version')} with two-level retained rollback "
            f"(direct {_get(record, 'components', 'website_release', 'direct_rollback', 'short_id')}; "
            f"predecessor {_get(record, 'components', 'website_release', 'predecessor_rollback', 'short_id')}); "
            "contains no local paths, internal deployment URLs, config values, or credentials."
        ),
        "contains_local_absolute_paths": False,
        "contains_personal_data_or_credentials": False,
    }


def validate_pin(pin, record, record_bytes):
    errors = set()
    if pin.get("schema") != PIN_SCHEMA:
        errors.add("pin_schema_invalid")
    if pin.get("record_version") != record.get("record_version"):
        errors.add("pin_record_version_mismatch")
    if pin.get("record_sha256") != _sha256_bytes(record_bytes):
        errors.add("pin_record_sha_mismatch")
    if pin.get("generated_at") != record.get("generated_at"):
        errors.add("pin_generated_at_mismatch")
    if pin.get("draft_status") != record.get("draft_status"):
        errors.add("pin_status_mismatch")
    if pin.get("contains_local_absolute_paths") is not False or pin.get("contains_personal_data_or_credentials") is not False:
        errors.add("pin_public_safety_flag_invalid")
    _validate_public_safe(record, json.dumps(pin, ensure_ascii=False), errors)
    return sorted(errors)


def emit(draft_path, receipt_path, acceptance_path, contract_path, out_dir,
         *, record_version=None, revision=None, record_name=None, now=None):
    """Validate all originals then write record/pin create-only."""
    receipt_bytes = Path(receipt_path).read_bytes()
    receipt_sha = _sha256_bytes(receipt_bytes)
    receipt = json.loads(receipt_bytes.decode("utf-8"))
    acceptance = _json_load(acceptance_path)
    contract = _json_load(contract_path)
    draft = _json_load(draft_path)
    if not isinstance(draft, dict):
        raise ReleaseRecordError(["draft_not_object"])
    record = copy.deepcopy(draft)
    if record_version is not None:
        record["record_version"] = record_version
    if revision is not None:
        record["revision"] = revision
    issuance = now if now is not None else datetime.now().astimezone()
    if issuance.tzinfo is None:
        raise ReleaseRecordError(["now_timezone_required"])
    issued_text = issuance.astimezone().isoformat(timespec="seconds")
    record["generated_at"] = issued_text

    errors = validate_record(
        record, receipt, acceptance, contract,
        receipt_sha=receipt_sha,
        expected_generated_at=issued_text,
        now=issuance,
    )
    if errors:
        raise ReleaseRecordError(errors)

    record_bytes = (json.dumps(record, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    record_file = record_name or f"public-release-record.r{record['revision']}.json"
    if Path(record_file).name != record_file or not record_file.endswith(".json"):
        raise ReleaseRecordError(["record_name_invalid"])
    pin_file = record_file[:-5] + ".pin.json"
    pin = build_pin(record, record_bytes, record_file)
    pin_errors = validate_pin(pin, record, record_bytes)
    if pin_errors:
        raise ReleaseRecordError(pin_errors)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    record_path = out / record_file
    pin_path = out / pin_file
    pin_bytes = (json.dumps(pin, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    if record_path.exists() or pin_path.exists():
        raise ReleaseRecordError(["output_already_exists_create_only"])
    wrote_record = False
    try:
        with open(record_path, "xb") as stream:
            stream.write(record_bytes)
            wrote_record = True
        with open(pin_path, "xb") as stream:
            stream.write(pin_bytes)
    except FileExistsError:
        if wrote_record:
            record_path.unlink(missing_ok=True)
        raise ReleaseRecordError(["output_already_exists_create_only"])
    except Exception:
        if wrote_record:
            record_path.unlink(missing_ok=True)
        raise
    return {
        "ok": True,
        "record_file": record_file,
        "pin_file": pin_file,
        "record_sha256": pin["record_sha256"],
        "pin_sha256": _sha256_bytes(pin_bytes),
        "generated_at": record["generated_at"],
        "record_version": record["record_version"],
        "revision": record["revision"],
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--draft", required=True)
    parser.add_argument("--receipt", required=True)
    parser.add_argument("--acceptance", required=True)
    parser.add_argument("--contract", required=True)
    parser.add_argument("--out-dir", required=True)
    parser.add_argument("--record-version")
    parser.add_argument("--revision", type=int)
    parser.add_argument("--record-name")
    args = parser.parse_args(argv)
    try:
        result = emit(
            args.draft, args.receipt, args.acceptance, args.contract, args.out_dir,
            record_version=args.record_version, revision=args.revision,
            record_name=args.record_name,
        )
    except ReleaseRecordError as exc:
        print(json.dumps({"ok": False, "errors": exc.errors}, ensure_ascii=False, sort_keys=True))
        return 2
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
