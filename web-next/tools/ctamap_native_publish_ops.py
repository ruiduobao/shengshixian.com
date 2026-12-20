#!/usr/bin/env python3
"""Controlled operations candidate for CTAmap per-feature update activation.

Baseline contract: F:/SHENGSHIXIAN.COM/repo commit 13d7848 and the existing
Python producer / JS consumer artifact schemas.  This tool only orchestrates
an operator-side authenticated AWS CLI (R2 S3 API) against explicit local
verified artifacts; it never reads, prints, stores or generates credentials and
never creates a public HTTP endpoint.

Subcommands:
  dry-run  validate local package + verified list and print auditable plan
  publish  requires --apply --plan-sha256 <dry-run digest>; create-only
           immutable uploads, true read-back, then one ETag-CAS current switch
  rollback requires --apply; only an already activated version, verified by
           read-back, with generation+1 and ETag-CAS current switch

No third-party Python packages are required.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

SCHEMA_CLI = "ctamap-native-feature-publish-ops-cli-v1"
SCHEMA_PLAN = "ctamap-native-feature-publish-plan-v1"
SCHEMA_RESULT = "ctamap-native-feature-publish-result-v1"
SCHEMA_ERROR = "ctamap-native-feature-publish-error-v1"
BASELINE_COMMIT = "13d7848ec9e1a4a64c2007f64ff57142748f860b"

UPDATE_SCHEMA = "ctamap-native-feature-updates-v1"
MANIFEST_SCHEMA = "ctamap-native-feature-update-manifest-v1"
PATCH_SCHEMA = "ctamap-native-feature-patch-v1"
SUMMARY_SCHEMA = "ctamap-native-feature-patch-build-summary-v1"
PLAN_REPORT_SCHEMA = "ctamap-native-feature-update-plan-v1"
PUBLICATION_BINDING_SCHEMA = "ctamap-native-feature-plan-publication-binding-v1"

CURRENT_KEY = "native-features/updates/current.json"
UPDATE_PREFIX = "native-features/updates/"
PATCH_PREFIX = "native-features/patches/"
HISTORY_KEY_PREFIX = "search-history/v1/"
OVERLAY_SCHEMA = "ctamap.search-history-overlay.v1"
OVERLAY_META_SCHEMA = "ctamap.search-history-overlay-meta.v1"
OVERLAY_MAX_BYTES = 16 * 1024 * 1024
OVERLAY_META_MAX_BYTES = 4 * 1024 * 1024
BASE_ROOT_INDEX_KEY = "native-features/index.json"
BASE_MANIFEST_KEY = ".native-features-manifest.json"
BASE_ROOT_INDEX_LIMIT = 512 * 1024
BASE_MANIFEST_LIMIT = 16 * 1024 * 1024

SHA_RE = re.compile(r"^[0-9a-f]{64}$")
SCOPE_RE = re.compile(r"^([0-9]{4})/(province|prefecture|county)$")
PATCH_KEY_RE = re.compile(
    r"^native-features/patches/([0-9]{4})/(province|prefecture|county)/([0-9a-f]{64})\.json$"
)
MANIFEST_KEY_RE = re.compile(
    r"^native-features/updates/manifests/([0-9]{4})/(province|prefecture|county)/([0-9a-f]{64})\.json$"
)
VERSION_KEY_RE = re.compile(r"^native-features/updates/versions/([0-9a-f]{64})\.json$")
BUCKET_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,61}[a-z0-9]$")
R2_ENDPOINT_RE = re.compile(r"^https://[A-Za-z0-9-]+\.r2\.cloudflarestorage\.com$")

KIND_LIMITS = {
    "version": 512 * 1024,
    "manifest": 4 * 1024 * 1024,
    "patch": 8 * 1024 * 1024,
}
CURRENT_LIMIT = 512 * 1024
SUMMARY_LIMIT = 16 * 1024 * 1024
MAX_ACTIVATED_VERSIONS = 256


class CliError(Exception):
    def __init__(self, code, message, exit_code=3, context=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.exit_code = int(exit_code)
        self.context = context or {}


class AwsPutError(Exception):
    def __init__(self, kind, aws_code=None):
        super().__init__(kind)
        self.kind = kind
        self.aws_code = aws_code


class AwsPutAmbiguous(Exception):
    def __init__(self, kind, aws_code=None):
        super().__init__(kind)
        self.kind = kind
        self.aws_code = aws_code


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical_bytes(value) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def derive_base_version(root_index_sha256: str, base_manifest_sha256):
    """Match native-features.mjs baseline rootVersion derivation."""
    require_sha(root_index_sha256, "rootIndexSha256", 2)
    if base_manifest_sha256 is not None:
        require_sha(base_manifest_sha256, "manifestSha256", 2)
        text = f"manifest:{base_manifest_sha256}:root:{root_index_sha256}"
    else:
        text = f"root:{root_index_sha256}"
    return sha256_hex(text.encode("utf-8"))


def parse_json_bytes(data: bytes, label: str):
    try:
        text = data.decode("utf-8", "strict")
        value = json.loads(
            text,
            parse_constant=lambda constant: (_ for _ in ()).throw(
                ValueError(f"invalid constant {constant}")
            ),
        )
    except Exception as exc:
        raise CliError("invalid_json", f"{label} is not strict UTF-8 JSON", 2) from exc
    if not isinstance(value, dict):
        raise CliError("invalid_json", f"{label} must be a JSON object", 2)
    return value


def is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def require_sha(value, label, exit_code=2):
    if not isinstance(value, str) or not SHA_RE.fullmatch(value):
        raise CliError("invalid_digest", f"{label} must be 64 lowercase hex chars", exit_code)
    return value


def require_relative_key(value, label):
    if not isinstance(value, str) or not value or value.startswith("/") or "\\" in value:
        raise CliError("invalid_key", f"{label} is not a safe relative key", 2)
    parts = value.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise CliError("invalid_key", f"{label} contains unsafe path segment", 2)
    return value


def validate_endpoint(raw, exit_code=2):
    if not isinstance(raw, str) or not raw.strip():
        raise CliError("config_missing_endpoint", "--endpoint-url is required", exit_code)
    endpoint = raw.strip().rstrip("/")
    if not R2_ENDPOINT_RE.fullmatch(endpoint):
        raise CliError(
            "config_invalid_endpoint",
            "--endpoint-url must be https://<account_id>.r2.cloudflarestorage.com",
            exit_code,
        )
    return endpoint


def validate_bucket(raw, exit_code=2):
    if not isinstance(raw, str) or not raw.strip():
        raise CliError("config_missing_bucket", "--bucket is required", exit_code)
    bucket = raw.strip()
    if not BUCKET_RE.fullmatch(bucket):
        raise CliError("config_invalid_bucket", "--bucket is not a valid R2 bucket name", exit_code)
    return bucket


def parse_aws_cli(raw):
    if not isinstance(raw, str) or not raw.strip():
        raise CliError("config_missing_aws_cli", "--aws-cli is required", 2)
    text = raw.strip()
    if text.startswith("["):
        try:
            command = json.loads(text)
        except Exception as exc:
            raise CliError("config_invalid_aws_cli", "--aws-cli JSON list is invalid", 2) from exc
        if not isinstance(command, list) or not command or not all(
            isinstance(part, str) and part for part in command
        ):
            raise CliError("config_invalid_aws_cli", "--aws-cli JSON list must be non-empty strings", 2)
    else:
        try:
            command = shlex.split(text, posix=True)
        except ValueError as exc:
            raise CliError("config_invalid_aws_cli", "--aws-cli cannot be parsed", 2) from exc
        if not command:
            raise CliError("config_missing_aws_cli", "--aws-cli is empty", 2)
    executable = command[0]
    if os.path.sep in executable or (os.path.altsep and os.path.altsep in executable):
        if not Path(executable).is_file():
            raise CliError("config_aws_cli_missing", "aws CLI executable does not exist", 2)
    else:
        resolved = shutil.which(executable)
        if not resolved:
            raise CliError("config_aws_cli_missing", "aws CLI executable not found on PATH", 2)
        command[0] = resolved
    return command


def read_local_bytes(package_dir: Path, key: str, limit: int):
    require_relative_key(key, "object key")
    root = package_dir.resolve()
    candidate = (package_dir / key).resolve()
    if candidate != root and root not in candidate.parents:
        raise CliError("path_escape", f"object path escapes package dir: {key}", 2)
    if not candidate.is_file():
        return None
    size = candidate.stat().st_size
    if size > limit:
        raise CliError("local_object_too_large", f"object exceeds size limit: {key}", 2, {"bytes": size})
    return candidate.read_bytes()


def validate_summary_objects(summary):
    raw_objects = summary.get("objects")
    if not isinstance(raw_objects, list) or not raw_objects:
        raise CliError("invalid_verified_list", "objects must be a non-empty list", 2)
    objects = {}
    for index, raw in enumerate(raw_objects):
        if not isinstance(raw, dict):
            raise CliError("invalid_verified_list", f"objects[{index}] must be an object", 2)
        key = require_relative_key(raw.get("key"), f"objects[{index}].key")
        kind = raw.get("kind")
        if kind not in KIND_LIMITS:
            raise CliError("invalid_verified_list", f"objects[{index}].kind is invalid", 2)
        bytes_len = raw.get("bytes")
        if not is_int(bytes_len) or bytes_len <= 0 or bytes_len > KIND_LIMITS[kind]:
            raise CliError("invalid_verified_list", f"objects[{index}].bytes is invalid", 2)
        sha = require_sha(raw.get("sha256"), f"objects[{index}].sha256", 2)
        reused = raw.get("reused")
        if not isinstance(reused, bool):
            raise CliError("invalid_verified_list", f"objects[{index}].reused must be boolean", 2)
        if kind == "patch":
            match = PATCH_KEY_RE.fullmatch(key)
            if not match or match.group(3) != sha:
                raise CliError("invalid_verified_list", f"patch key/sha mismatch: {key}", 2)
        elif kind == "manifest":
            match = MANIFEST_KEY_RE.fullmatch(key)
            if not match or match.group(3) != sha:
                raise CliError("invalid_verified_list", f"manifest key/sha mismatch: {key}", 2)
        else:
            match = VERSION_KEY_RE.fullmatch(key)
            if not match or match.group(1) != sha:
                raise CliError("invalid_verified_list", f"version key/sha mismatch: {key}", 2)
        if key in objects:
            raise CliError("invalid_verified_list", f"duplicate object key: {key}", 2)
        objects[key] = {
            "key": key,
            "kind": kind,
            "bytes": bytes_len,
            "sha256": sha,
            "reused": reused,
        }
    return objects


def validate_version_contract(version):
    if version.get("schema") != UPDATE_SCHEMA:
        raise CliError("version_contract_invalid", "version schema mismatch", 2)
    if "version" in version:
        raise CliError("version_contract_invalid", "version object must not contain self version", 2)
    base_version = require_sha(version.get("baseVersion"), "version.baseVersion", 2)
    parent = version.get("parentVersion")
    if parent is not None:
        parent = require_sha(parent, "version.parentVersion", 2)
    scopes = version.get("scopes")
    if not isinstance(scopes, dict):
        raise CliError("version_contract_invalid", "version.scopes must be an object", 2)
    refs = []
    for scope_key, ref in scopes.items():
        if not isinstance(scope_key, str) or not SCOPE_RE.fullmatch(scope_key):
            raise CliError("version_contract_invalid", f"invalid scope key: {scope_key}", 2)
        year_text, level = scope_key.split("/")
        if not isinstance(ref, dict) or set(ref.keys()) != {"key", "bytes", "sha256"}:
            raise CliError("version_contract_invalid", f"invalid scope ref: {scope_key}", 2)
        key = require_relative_key(ref["key"], f"scope {scope_key} key")
        match = MANIFEST_KEY_RE.fullmatch(key)
        if not match:
            raise CliError("version_contract_invalid", f"invalid manifest key: {scope_key}", 2)
        if match.group(1) != year_text or match.group(2) != level:
            raise CliError("version_contract_invalid", f"manifest key year/level mismatch: {scope_key}", 2)
        bytes_len = ref["bytes"]
        if not is_int(bytes_len) or bytes_len <= 0 or bytes_len > KIND_LIMITS["manifest"]:
            raise CliError("version_contract_invalid", f"invalid manifest bytes: {scope_key}", 2)
        sha = require_sha(ref["sha256"], f"scope {scope_key} sha256", 2)
        if match.group(3) != sha:
            raise CliError("version_contract_invalid", f"manifest key/sha mismatch: {scope_key}", 2)
        refs.append((scope_key, year_text, level, {
            "key": key, "bytes": bytes_len, "sha256": sha,
        }))
    return base_version, parent, refs


def validate_manifest_contract(manifest_bytes, scope_key, version):
    manifest = parse_json_bytes(manifest_bytes, f"manifest {scope_key}")
    if manifest.get("schema") != MANIFEST_SCHEMA:
        raise CliError("manifest_contract_invalid", f"manifest schema mismatch: {scope_key}", 2)
    year_text, level = scope_key.split("/")
    year_int = int(year_text)
    if manifest.get("year") != year_int or not is_int(manifest.get("year")):
        raise CliError("manifest_contract_invalid", f"manifest year mismatch: {scope_key}", 2)
    if manifest.get("level") != level:
        raise CliError("manifest_contract_invalid", f"manifest level mismatch: {scope_key}", 2)
    base = manifest.get("base")
    if not isinstance(base, dict) or set(base.keys()) != {
        "baseVersion", "rootIndexSha256", "manifestSha256",
    }:
        raise CliError("manifest_contract_invalid", f"manifest base missing/invalid: {scope_key}", 2)
    if base.get("baseVersion") != version.get("baseVersion"):
        raise CliError("manifest_contract_invalid", f"manifest baseVersion mismatch: {scope_key}", 2)
    root_index_sha = require_sha(base.get("rootIndexSha256"), "manifest.base.rootIndexSha256", 2)
    base_manifest_sha = require_sha(base.get("manifestSha256"), "manifest.base.manifestSha256", 2)
    if base["baseVersion"] != derive_base_version(root_index_sha, base_manifest_sha):
        raise CliError(
            "manifest_contract_invalid",
            f"manifest baseVersion is not derived from root/manifest pins: {scope_key}",
            2,
        )
    patches = manifest.get("patches")
    if not isinstance(patches, list) or len(patches) > 20000:
        raise CliError("manifest_contract_invalid", f"manifest patches invalid: {scope_key}", 2)
    seen = set()
    items = []
    for index, item in enumerate(patches):
        if not isinstance(item, dict):
            raise CliError("manifest_contract_invalid", f"manifest patch[{index}] invalid", 2)
        key = require_relative_key(item.get("key"), f"manifest patch[{index}].key")
        match = PATCH_KEY_RE.fullmatch(key)
        if not match:
            raise CliError("manifest_contract_invalid", f"invalid patch key: {key}", 2)
        if match.group(1) != year_text or match.group(2) != level:
            raise CliError("manifest_contract_invalid", f"patch key year/level mismatch: {key}", 2)
        patch_id = require_sha(item.get("patchId"), "manifest.patchId", 2)
        sha = require_sha(item.get("sha256"), "manifest.patch.sha256", 2)
        if patch_id != sha or match.group(3) != sha:
            raise CliError("manifest_contract_invalid", f"patch key/id/sha mismatch: {key}", 2)
        bytes_len = item.get("bytes")
        if not is_int(bytes_len) or bytes_len <= 0 or bytes_len > KIND_LIMITS["patch"]:
            raise CliError("manifest_contract_invalid", f"invalid patch bytes: {key}", 2)
        feature_id = item.get("featureId")
        if not isinstance(feature_id, str) or not feature_id:
            raise CliError("manifest_contract_invalid", f"invalid patch featureId: {key}", 2)
        if feature_id in seen:
            raise CliError("manifest_contract_invalid", f"duplicate featureId in manifest: {feature_id}", 2)
        seen.add(feature_id)
        source_table = item.get("sourceTable")
        if source_table != f"T{year_text}_{level}":
            raise CliError("manifest_contract_invalid", f"patch sourceTable mismatch: {feature_id}", 2)
        items.append({
            "key": key,
            "bytes": bytes_len,
            "sha256": sha,
            "patchId": patch_id,
            "featureId": feature_id,
            "sourceTable": source_table,
        })
    base_info = {
        "baseVersion": base["baseVersion"],
        "rootIndexSha256": root_index_sha,
        "manifestSha256": base_manifest_sha,
    }
    return base_info, items


def validate_patch_contract(patch_bytes, item, scope_key):
    year_text, level = scope_key.split("/")
    patch = parse_json_bytes(patch_bytes, f"patch {item['key']}")
    if patch.get("schema") != PATCH_SCHEMA:
        raise CliError("patch_contract_invalid", f"patch schema mismatch: {item['key']}", 2)
    if patch.get("featureId") != item["featureId"]:
        raise CliError("patch_contract_invalid", f"patch featureId mismatch: {item['key']}", 2)
    if patch.get("sourceTable") != f"T{year_text}_{level}":
        raise CliError("patch_contract_invalid", f"patch sourceTable mismatch: {item['key']}", 2)
    if patch.get("year") != int(year_text) or patch.get("level") != level:
        raise CliError("patch_contract_invalid", f"patch year/level mismatch: {item['key']}", 2)


def unwrap_verified_list_input(raw_bytes):
    """Accept producer summary or topology plan report with publicationBinding."""
    doc = parse_json_bytes(raw_bytes, "verified list")
    schema = doc.get("schema")
    if schema == SUMMARY_SCHEMA:
        return doc, {
            "input_kind": "producer_summary",
            "binding": None,
            "validation_report_sha256": None,
            "baseline_root": None,
        }
    if schema != PLAN_REPORT_SCHEMA:
        raise CliError(
            "invalid_verified_list",
            "verified list must be producer summary or topology plan report",
            2,
        )
    if doc.get("command") != "plan":
        raise CliError("invalid_verified_list", "plan report command must be plan", 2)
    validation = doc.get("validation")
    if not isinstance(validation, dict) or validation.get("ok") is not True or validation.get("conclusion") != "accepted":
        raise CliError(
            "plan_report_rejected",
            "plan report validation is not accepted",
            2,
            {"conclusion": validation.get("conclusion") if isinstance(validation, dict) else None},
        )
    producer = doc.get("producer")
    binding = doc.get("publicationBinding")
    if not isinstance(producer, dict) or producer.get("schema") != SUMMARY_SCHEMA:
        raise CliError("invalid_verified_list", "plan report producer summary is missing/invalid", 2)
    if not isinstance(binding, dict) or binding.get("schema") != PUBLICATION_BINDING_SCHEMA:
        raise CliError("publication_binding_invalid", "plan report publicationBinding is missing/invalid", 2)

    producer_version = producer.get("version")
    if not isinstance(producer_version, dict):
        raise CliError("invalid_verified_list", "producer.version is missing", 2)
    producer_scopes = producer.get("scopes")
    if not isinstance(producer_scopes, dict):
        raise CliError("invalid_verified_list", "producer.scopes is missing", 2)
    manifest_by_scope = {
        scope_key: ref.get("sha256") if isinstance(ref, dict) else None
        for scope_key, ref in producer_scopes.items()
    }
    checks = [
        ("baseVersion", binding.get("baseVersion"), producer.get("baseVersion")),
        ("parentVersion", binding.get("parentVersion"), producer.get("parentVersion")),
        ("version", binding.get("version"), producer_version),
        ("versionSha256", binding.get("versionSha256"), producer_version.get("sha256")),
        ("manifestSha256ByScope", binding.get("manifestSha256ByScope"), manifest_by_scope),
        ("objects", binding.get("objects"), producer.get("objects")),
    ]
    for field, actual, expected in checks:
        if actual != expected:
            raise CliError(
                "publication_binding_mismatch",
                f"plan publicationBinding.{field} does not match producer summary",
                2,
                {"field": field},
            )
    require_sha(binding.get("versionSha256"), "publicationBinding.versionSha256", 2)
    validation_view = {
        key: doc.get(key)
        for key in ("codeVersion", "baselineRoot", "affected", "transaction", "validation")
    }
    validation_sha = sha256_hex(canonical_bytes(validation_view))
    if binding.get("validationReportSha256") != validation_sha:
        raise CliError(
            "publication_binding_mismatch",
            "plan validationReportSha256 does not match report validation content",
            2,
            {"expected": binding.get("validationReportSha256"), "actual": validation_sha},
        )
    baseline_root = doc.get("baselineRoot")
    if not isinstance(baseline_root, dict):
        raise CliError("publication_binding_invalid", "plan baselineRoot is missing", 2)
    if baseline_root.get("baseVersion") != producer.get("baseVersion"):
        raise CliError(
            "publication_binding_mismatch",
            "plan baselineRoot.baseVersion does not match producer summary",
            2,
        )
    root_pin = require_sha(baseline_root.get("rootIndexSha256"), "plan.baselineRoot.rootIndexSha256", 2)
    manifest_pin = require_sha(baseline_root.get("manifestSha256"), "plan.baselineRoot.manifestSha256", 2)
    return producer, {
        "input_kind": "topology_plan_report",
        "binding": binding,
        "validation_report_sha256": binding.get("validationReportSha256"),
        "baseline_root": {
            "baseVersion": baseline_root.get("baseVersion"),
            "rootIndexSha256": root_pin,
            "manifestSha256": manifest_pin,
        },
    }


def load_local_package(package_dir_raw, summary_path_raw, expected_version_sha):
    expected_version_sha = require_sha(expected_version_sha, "--version-sha", 2)
    package_dir = Path(package_dir_raw)
    if not package_dir.is_dir():
        raise CliError("package_dir_missing", "--package-dir is not a directory", 2)
    summary_path = Path(summary_path_raw)
    if not summary_path.is_file():
        raise CliError("verified_list_missing", "--verified-list file is missing", 2)
    summary_bytes = summary_path.read_bytes()
    if len(summary_bytes) > SUMMARY_LIMIT:
        raise CliError("verified_list_too_large", "verified list exceeds size limit", 2)
    summary, input_meta = unwrap_verified_list_input(summary_bytes)
    objects = validate_summary_objects(summary)

    version_summary = summary.get("version")
    if not isinstance(version_summary, dict):
        raise CliError("invalid_verified_list", "verified list version is missing", 2)
    version_key = require_relative_key(version_summary.get("key"), "summary.version.key")
    version_sha = require_sha(version_summary.get("sha256"), "summary.version.sha256", 2)
    version_bytes_len = version_summary.get("bytes")
    if not is_int(version_bytes_len) or version_bytes_len <= 0 or version_bytes_len > KIND_LIMITS["version"]:
        raise CliError("invalid_verified_list", "summary.version.bytes is invalid", 2)
    if version_sha != expected_version_sha:
        raise CliError(
            "unknown_version",
            "--version-sha does not match verified list version digest",
            2,
            {"expected": expected_version_sha, "listed": version_sha},
        )
    expected_version_key = f"{UPDATE_PREFIX}versions/{expected_version_sha}.json"
    if version_key != expected_version_key or version_key not in objects:
        raise CliError("invalid_verified_list", "version key is not listed or not canonical", 2)
    version_entry = objects[version_key]
    if (
        version_entry["kind"] != "version"
        or version_entry["bytes"] != version_bytes_len
        or version_entry["sha256"] != version_sha
    ):
        raise CliError("invalid_verified_list", "version object entry mismatch", 2)
    if version_entry["reused"]:
        raise CliError("invalid_verified_list", "target version object must not be marked reused", 2)

    local_bytes = {}
    for key, entry in objects.items():
        data = read_local_bytes(package_dir, key, KIND_LIMITS[entry["kind"]])
        if data is None:
            if not entry["reused"]:
                raise CliError("local_object_missing", f"local object missing: {key}", 2, {"key": key})
            local_bytes[key] = None
            continue
        if len(data) != entry["bytes"] or sha256_hex(data) != entry["sha256"]:
            raise CliError("local_object_mismatch", f"local object digest mismatch: {key}", 2, {"key": key})
        local_bytes[key] = data

    version_bytes = local_bytes[version_key]
    if version_bytes is None:
        raise CliError("local_object_missing", "target version object must be local", 2)
    version = parse_json_bytes(version_bytes, "version object")
    base_version, parent_version, refs = validate_version_contract(version)
    if summary.get("baseVersion") != base_version:
        raise CliError("invalid_verified_list", "verified list baseVersion mismatch", 2)
    if summary.get("parentVersion") != parent_version:
        raise CliError("invalid_verified_list", "verified list parentVersion mismatch", 2)
    if "scopes" in summary and summary.get("scopes") != version.get("scopes"):
        raise CliError("invalid_verified_list", "verified list scopes mismatch", 2)

    referenced = {version_key}
    all_manifests_local = True
    base_pins = None
    for scope_key, _year, _level, ref in refs:
        key = ref["key"]
        entry = objects.get(key)
        if entry is None:
            raise CliError("local_list_incomplete", f"manifest missing from verified list: {key}", 2)
        if entry["kind"] != "manifest" or entry["bytes"] != ref["bytes"] or entry["sha256"] != ref["sha256"]:
            raise CliError("local_list_incomplete", f"manifest entry mismatch: {key}", 2)
        referenced.add(key)
        manifest_bytes = local_bytes.get(key)
        if manifest_bytes is None:
            all_manifests_local = False
            continue
        if len(manifest_bytes) != ref["bytes"] or sha256_hex(manifest_bytes) != ref["sha256"]:
            raise CliError("local_object_mismatch", f"manifest local digest mismatch: {key}", 2)
        base_info, items = validate_manifest_contract(manifest_bytes, scope_key, version)
        if base_pins is None:
            base_pins = base_info
        elif base_pins != base_info:
            raise CliError("manifest_contract_invalid", "manifests disagree on base pins", 2)
        for item in items:
            pkey = item["key"]
            pentry = objects.get(pkey)
            if pentry is None:
                raise CliError("local_list_incomplete", f"patch missing from verified list: {pkey}", 2)
            if (
                pentry["kind"] != "patch"
                or pentry["bytes"] != item["bytes"]
                or pentry["sha256"] != item["sha256"]
            ):
                raise CliError("local_list_incomplete", f"patch entry mismatch: {pkey}", 2)
            referenced.add(pkey)
            patch_bytes = local_bytes.get(pkey)
            if patch_bytes is None:
                continue
            if len(patch_bytes) != item["bytes"] or sha256_hex(patch_bytes) != item["sha256"]:
                raise CliError("local_object_mismatch", f"patch local digest mismatch: {pkey}", 2)
            validate_patch_contract(patch_bytes, item, scope_key)

    if all_manifests_local and set(objects) != referenced:
        extra = sorted(set(objects) - referenced)
        raise CliError(
            "invalid_verified_list",
            "verified list contains unreferenced objects",
            2,
            {"unreferenced": extra[:8]},
        )

    baseline_root = input_meta.get("baseline_root")
    if baseline_root is not None:
        if base_pins is None:
            raise CliError(
                "publication_binding_mismatch",
                "plan baseline pins cannot be matched without local manifest base pins",
                2,
            )
        if (
            baseline_root["baseVersion"] != base_pins["baseVersion"]
            or baseline_root["rootIndexSha256"] != base_pins["rootIndexSha256"]
            or baseline_root["manifestSha256"] != base_pins["manifestSha256"]
        ):
            raise CliError(
                "publication_binding_mismatch",
                "plan baselineRoot pins do not match artifact manifest base pins",
                2,
            )

    return {
        "package_dir": package_dir,
        "summary_raw": summary_bytes,
        "summary_sha256": sha256_hex(summary_bytes),
        "summary": summary,
        "objects": objects,
        "local_bytes": local_bytes,
        "version": version,
        "version_sha": expected_version_sha,
        "version_key": version_key,
        "base_version": base_version,
        "parent_version": parent_version,
        "base_pins": base_pins,
        "input_kind": input_meta["input_kind"],
        "publication_binding": input_meta["binding"],
        "validation_report_sha256": input_meta["validation_report_sha256"],
        "binding_baseline_root": baseline_root,
    }


def build_plan(package, bucket, endpoint, history_overlay=None):
    plan_objects = []
    for key in sorted(package["objects"]):
        obj = package["objects"][key]
        plan_objects.append({
            "key": key,
            "kind": obj["kind"],
            "bytes": obj["bytes"],
            "sha256": obj["sha256"],
            "reused": obj["reused"],
            "action": "verify-existing-readback" if obj["reused"] else "put-if-none-match:*",
        })
    plan = {
        "schema": SCHEMA_PLAN,
        "baseline_commit": BASELINE_COMMIT,
        "bucket": bucket,
        "endpoint_url": endpoint,
        "version_sha256": package["version_sha"],
        "version_key": package["version_key"],
        "base_version": package["base_version"],
        "parent_version": package["parent_version"],
        "verified_list_sha256": package["summary_sha256"],
        "input_kind": package["input_kind"],
        "publication_binding": (
            {
                "present": True,
                "schema": package["publication_binding"].get("schema"),
                "version_sha256": package["publication_binding"].get("versionSha256"),
                "manifest_sha256_by_scope": package["publication_binding"].get("manifestSha256ByScope"),
                "validation_report_sha256": package["validation_report_sha256"],
            }
            if package["publication_binding"] is not None
            else {"present": False}
        ),
        "objects": plan_objects,
        "current": {
            "key": CURRENT_KEY,
            "action": "cas-generation+1",
            "initial_precondition": "If-None-Match:*",
            "existing_precondition": "If-Match:<live-current-etag>",
            "write_metadata": "write-id=<generated-at-apply>",
        },
    }
    if history_overlay is not None:
        plan["history_overlay"] = {
            "version": history_overlay.get("version"),
            "source_manifest_sha256": history_overlay.get("sourceManifestSha256"),
            "root_index_sha256": history_overlay.get("rootIndexSha256"),
            "base_version": history_overlay.get("baseVersion"),
            "parent_version": history_overlay.get("parentVersion"),
            "active_version": history_overlay.get("activeVersion"),
            "overlay": history_overlay.get("overlay"),
            "meta": history_overlay.get("meta"),
            "overlay_content_sha256": history_overlay.get("overlayContentSha256"),
            "changes_sha256": history_overlay.get("changesSha256"),
            "counts": history_overlay.get("counts"),
            "parent_meta_mode": history_overlay.get("parentMetaMode"),
        }
    digest = sha256_hex(canonical_bytes(plan))
    plan["plan_sha256"] = digest
    return plan, digest


class AwsCliTransport:
    def __init__(self, aws_command, bucket, endpoint, work_dir, timeout):
        self.aws_command = list(aws_command)
        self.bucket = bucket
        self.endpoint = endpoint
        self.work_dir = Path(work_dir)
        self.timeout = float(timeout)

    def _run(self, operation, args, positional=None, timeout=None):
        command = [
            *self.aws_command,
            "s3api",
            operation,
            *args,
            "--bucket",
            self.bucket,
            "--endpoint-url",
            self.endpoint,
            "--region",
            "auto",
            "--output",
            "json",
            *(positional or []),
        ]
        env = dict(os.environ)
        env["AWS_PAGER"] = ""
        # The wrapper performs read-back reconciliation itself; do not let the
        # AWS CLI silently retry a conditional write after a timeout.
        env["AWS_MAX_ATTEMPTS"] = "1"
        try:
            proc = subprocess.run(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                timeout=timeout if timeout is not None else self.timeout,
                check=False,
            )
            return proc.returncode, proc.stdout, proc.stderr, False
        except subprocess.TimeoutExpired:
            return None, b"", b"timeout", True

    @staticmethod
    def _classify(stderr, timed_out):
        if timed_out:
            return "timeout", None
        text = stderr.decode("utf-8", "replace")
        match = re.search(r"An error occurred \(([^)]+)\) when calling the \w+ operation", text)
        aws_code = match.group(1) if match else None
        lowered = text.lower()
        if "preconditionfailed" in lowered or aws_code in ("PreconditionFailed", "412"):
            return "precondition_failed", aws_code
        if (
            "conditionalrequestconflict" in lowered
            or "objectlockedbybucketpolicy" in lowered
            or aws_code in ("ConditionalRequestConflict", "ObjectLockedByBucketPolicy", "409")
        ):
            return "conditional_conflict", aws_code
        if (
            "accessdenied" in lowered
            or "invalidaccesskeyid" in lowered
            or "signaturedoesnotmatch" in lowered
            or "nocredentials" in lowered
            or "expiredtoken" in lowered
            or "authfailure" in lowered
            or "unauthorized" in lowered
            or aws_code in ("403", "AccessDenied", "Forbidden")
        ):
            return "auth_error", aws_code
        if (
            "nosuchkey" in lowered
            or "notfound" in lowered
            or "not found" in lowered
            or aws_code in ("404", "NoSuchKey", "NotFound")
        ):
            return "not_found", aws_code
        if (
            "timed out" in lowered
            or "timeout" in lowered
            or "readtimeout" in lowered
            or "connecttimeout" in lowered
            or "could not connect" in lowered
            or "connection reset" in lowered
            or "endpointconnectionerror" in lowered
        ):
            return "timeout", aws_code
        return "unknown", aws_code

    def get_object(self, key, max_bytes=KIND_LIMITS["patch"]):
        fd, tmp_name = tempfile.mkstemp(prefix="ctamap-get-", dir=str(self.work_dir))
        os.close(fd)
        tmp_path = Path(tmp_name)
        try:
            rc, stdout, stderr, timed_out = self._run(
                "get-object", ["--key", key], positional=[str(tmp_path)], timeout=self.timeout
            )
            if timed_out or rc != 0:
                kind, aws_code = self._classify(stderr, timed_out)
                if kind == "not_found":
                    return None
                if kind == "auth_error":
                    raise CliError(
                        "aws_auth_error", "AWS CLI authentication/authorization failed", 3,
                        {"key": key, "aws_code": aws_code},
                    )
                if kind == "timeout":
                    raise CliError("aws_read_timeout", f"GET timed out for {key}", 3, {"key": key})
                raise CliError(
                    "aws_get_failed", f"GET failed for {key}", 3,
                    {"key": key, "kind": kind, "aws_code": aws_code},
                )
            data = tmp_path.read_bytes() if tmp_path.is_file() else b""
            if len(data) > max_bytes:
                raise CliError("object_too_large", f"object exceeds limit: {key}", 3, {"key": key})
            meta = {}
            if stdout.strip():
                try:
                    meta = json.loads(stdout.decode("utf-8", "strict"))
                except Exception:
                    meta = {}
            if not isinstance(meta, dict):
                meta = {}
            content_length = meta.get("ContentLength")
            if is_int(content_length) and content_length != len(data):
                raise CliError(
                    "aws_read_length_mismatch", f"GET length mismatch for {key}", 3,
                    {"key": key, "expected": content_length, "actual": len(data)},
                )
            raw_metadata = meta.get("Metadata")
            metadata = {}
            if isinstance(raw_metadata, dict):
                for k, v in raw_metadata.items():
                    if isinstance(k, str) and isinstance(v, str):
                        metadata[k.lower()] = v
            etag = meta.get("ETag") if isinstance(meta.get("ETag"), str) else None
            return {
                "key": key,
                "bytes": data,
                "etag": etag,
                "metadata": metadata,
                "content_length": len(data),
            }
        finally:
            tmp_path.unlink(missing_ok=True)

    def put_object(self, key, data, if_match=None, if_none_match=None, write_id=None):
        fd, tmp_name = tempfile.mkstemp(prefix="ctamap-put-", dir=str(self.work_dir))
        os.close(fd)
        tmp_path = Path(tmp_name)
        try:
            tmp_path.write_bytes(data)
            args = ["--key", key, "--body", str(tmp_path), "--content-type", "application/json"]
            if if_match is not None:
                args += ["--if-match", if_match]
            if if_none_match is not None:
                args += ["--if-none-match", if_none_match]
            if write_id is not None:
                args += ["--metadata", f"write-id={write_id}"]
            rc, stdout, stderr, timed_out = self._run("put-object", args, timeout=self.timeout)
            if timed_out:
                raise AwsPutAmbiguous("timeout", None)
            if rc != 0:
                kind, aws_code = self._classify(stderr, timed_out)
                if kind in ("precondition_failed", "conditional_conflict", "auth_error", "not_found"):
                    raise AwsPutError(kind, aws_code)
                raise AwsPutAmbiguous(kind, aws_code)
            meta = {}
            if stdout.strip():
                try:
                    meta = json.loads(stdout.decode("utf-8", "strict"))
                except Exception:
                    meta = {}
            return {"key": key, "etag": meta.get("ETag") if isinstance(meta, dict) else None}
        finally:
            tmp_path.unlink(missing_ok=True)


def parse_current_object(obj):
    if obj is None:
        return None
    data = obj["bytes"]
    if len(data) > CURRENT_LIMIT:
        raise CliError("current_corrupt", "current.json exceeds size limit", 3)
    current = parse_json_bytes(data, "current.json")
    if current.get("schema") != UPDATE_SCHEMA:
        raise CliError("current_corrupt", "current schema invalid", 3)
    generation = current.get("generation")
    if not is_int(generation) or generation < 0:
        raise CliError("current_corrupt", "current generation invalid", 3)
    version = require_sha(current.get("version"), "current.version", 3)
    activated = current.get("activatedVersions", [])
    if not isinstance(activated, list) or len(activated) > MAX_ACTIVATED_VERSIONS:
        raise CliError("current_corrupt", "current activatedVersions invalid", 3)
    seen = set()
    for item in activated:
        require_sha(item, "current.activatedVersions item", 3)
        if item in seen:
            raise CliError("current_corrupt", "current activatedVersions duplicate", 3)
        seen.add(item)
    normalized = {
        "schema": UPDATE_SCHEMA,
        "generation": generation,
        "version": version,
        "activatedVersions": list(activated),
    }
    # Optional rich-pointer metadata is kept for exact snapshot validation; it
    # must never be silently ignored or silently stripped when contradictory.
    if "baseVersion" in current:
        normalized["baseVersion"] = require_sha(current["baseVersion"], "current.baseVersion", 3)
    if "parentVersion" in current:
        parent_value = current["parentVersion"]
        if parent_value is not None:
            parent_value = require_sha(parent_value, "current.parentVersion", 3)
        normalized["parentVersion"] = parent_value
    if "scopes" in current:
        if not isinstance(current["scopes"], dict):
            raise CliError("current_corrupt", "current scopes invalid", 3)
        normalized["scopes"] = current["scopes"]
    etag = obj.get("etag")
    if not isinstance(etag, str) or not etag.startswith('"') or not etag.endswith('"'):
        raise CliError("current_corrupt", "current ETag missing or not a strong quoted ETag", 3)
    return {
        "bytes": data,
        "etag": etag,
        "metadata": obj.get("metadata") or {},
        "current": normalized,
    }


def read_current(transport):
    return parse_current_object(transport.get_object(CURRENT_KEY, max_bytes=CURRENT_LIMIT))


def read_trusted_bucket_base(transport):
    """Read target bucket base root index + manifest and derive baseVersion."""
    root_obj = transport.get_object(BASE_ROOT_INDEX_KEY, max_bytes=BASE_ROOT_INDEX_LIMIT)
    if root_obj is None:
        raise CliError("base_root_missing", f"target bucket base root missing: {BASE_ROOT_INDEX_KEY}", 3)
    root_bytes = root_obj["bytes"]
    root_sha = sha256_hex(root_bytes)
    root_doc = parse_json_bytes(root_bytes, "base root index")
    if (
        root_doc.get("format") != "ctamap-native-features"
        or root_doc.get("precision") != "native"
        or not isinstance(root_doc.get("years"), dict)
        or not root_doc.get("years")
    ):
        raise CliError("base_root_invalid", "target bucket base root index invalid", 3)

    manifest_obj = transport.get_object(BASE_MANIFEST_KEY, max_bytes=BASE_MANIFEST_LIMIT)
    if manifest_obj is None:
        raise CliError("base_manifest_missing", f"target bucket base manifest missing: {BASE_MANIFEST_KEY}", 3)
    manifest_bytes = manifest_obj["bytes"]
    manifest_sha = sha256_hex(manifest_bytes)
    manifest_doc = parse_json_bytes(manifest_bytes, "base manifest")
    if (
        manifest_doc.get("format") != "ctamap-native-features"
        or manifest_doc.get("precision") != "native"
    ):
        raise CliError("base_manifest_invalid", "target bucket base manifest invalid", 3)
    entry = manifest_doc.get("entryIndex")
    if (
        not isinstance(entry, dict)
        or entry.get("key") != BASE_ROOT_INDEX_KEY
        or entry.get("bytes") != len(root_bytes)
        or entry.get("sha256") != root_sha
    ):
        raise CliError(
            "base_manifest_mismatch",
            "target bucket base manifest entryIndex does not match root index",
            3,
            {"root_index_sha256": root_sha, "manifest_sha256": manifest_sha},
        )
    derived = derive_base_version(root_sha, manifest_sha)
    root_cov = root_doc.get("coverage") if isinstance(root_doc.get("coverage"), dict) else {}
    manifest_cov = manifest_doc.get("coverage") if isinstance(manifest_doc.get("coverage"), dict) else {}
    root_full = (root_doc.get("fullCoverage") is True
                 or root_doc.get("scope") == "full-national"
                 or root_cov.get("fullCoverage") is True
                 or root_cov.get("complete") is True)
    manifest_full = (manifest_doc.get("fullCoverage") is True
                     or manifest_doc.get("scope") == "full-national"
                     or manifest_cov.get("fullCoverage") is True
                     or manifest_cov.get("complete") is True)
    explicit_legacy_overlay = (
        root_doc.get("fullCoverage") is False
        and (isinstance(root_doc.get("overlay"), dict)
             or root_doc.get("scope") == "five-prefecture-layer-overlay"
             or manifest_doc.get("scope") == "five-prefecture-layer-overlay")
    )
    phase_runtime_config = any(
        isinstance(os.environ.get(name), str) and os.environ.get(name).strip()
        for name in ("NATIVE_FEATURES_PHASE_ROOT_SHA256", "NATIVE_FEATURES_PHASE_ROOT_KEY")
    )
    if phase_runtime_config:
        history_required = False
        history_mode = "phase_compat"
        history_reason = "runtime_phase_config"
    elif explicit_legacy_overlay and not (root_full or manifest_full):
        history_required = False
        history_mode = "legacy_overlay_compat"
        history_reason = "trusted_root_explicit_legacy_overlay"
    else:
        history_required = True
        history_mode = "full_required"
        history_reason = "trusted_root_full_or_unclassified"
    return {
        "root_index_sha256": root_sha,
        "base_manifest_sha256": manifest_sha,
        "base_version": derived,
        "root_index_bytes": len(root_bytes),
        "manifest_bytes": len(manifest_bytes),
        "root_scope": root_doc.get("scope"),
        "root_full_coverage": root_full,
        "manifest_full_coverage": manifest_full,
        "history_required": history_required,
        "history_mode": history_mode,
        "history_reason": history_reason,
    }


def verify_base_pins(expected, trusted_base, prefix="base"):
    """Compare package/version manifest base pins with target bucket evidence."""
    if expected is None:
        raise CliError(f"{prefix}_pins_missing", "base pins are missing", 3)
    if expected.get("rootIndexSha256") != trusted_base["root_index_sha256"]:
        raise CliError(
            f"{prefix}_root_mismatch",
            "target bucket rootIndexSha256 does not match verified artifact base",
            3,
            {"expected": expected.get("rootIndexSha256"), "actual": trusted_base["root_index_sha256"]},
        )
    if expected.get("manifestSha256") != trusted_base["base_manifest_sha256"]:
        raise CliError(
            f"{prefix}_manifest_mismatch",
            "target bucket base manifest sha256 does not match verified artifact base",
            3,
            {"expected": expected.get("manifestSha256"), "actual": trusted_base["base_manifest_sha256"]},
        )
    if expected.get("baseVersion") != trusted_base["base_version"]:
        raise CliError(
            f"{prefix}_version_mismatch",
            "derived baseVersion does not match verified artifact base",
            3,
            {"expected": expected.get("baseVersion"), "actual": trusted_base["base_version"]},
        )


def verify_package_against_trusted_base(package, trusted_base):
    verify_base_pins(package.get("base_pins"), trusted_base, "base")
    if package["base_version"] != trusted_base["base_version"]:
        raise CliError(
            "base_version_mismatch",
            "verified package baseVersion does not match target bucket base root",
            3,
            {"expected": package["base_version"], "actual": trusted_base["base_version"]},
        )


def validate_current_snapshot(transport, current_obj, trusted_base):
    """Validate existing current pointer + transitive immutable chain + pins."""
    if current_obj is None:
        return None
    current_version = current_obj["current"]["version"]
    try:
        info = readback_bucket_version(transport, current_version)
    except CliError as exc:
        raise CliError(
            "current_snapshot_invalid",
            "current.json points to an invalid or missing version chain in target bucket",
            3,
            {"current_version": current_version, "cause": exc.code},
        ) from exc
    if info["base_version"] != trusted_base["base_version"]:
        raise CliError(
            "current_base_mismatch",
            "current snapshot baseVersion does not match target bucket base",
            3,
            {"current_version": current_version, "expected": info["base_version"], "actual": trusted_base["base_version"]},
        )
    if info.get("base_pins") is not None:
        verify_base_pins(info["base_pins"], trusted_base, "current_base")
    snapshot = info["version"]
    cur = current_obj["current"]
    if "baseVersion" in cur and cur["baseVersion"] != snapshot.get("baseVersion"):
        raise CliError(
            "current_metadata_mismatch",
            "current.json optional baseVersion contradicts its version snapshot",
            3,
            {"current_version": current_version},
        )
    if "parentVersion" in cur and cur["parentVersion"] != snapshot.get("parentVersion"):
        raise CliError(
            "current_metadata_mismatch",
            "current.json optional parentVersion contradicts its version snapshot",
            3,
            {"current_version": current_version},
        )
    if "scopes" in cur and cur["scopes"] != snapshot.get("scopes"):
        raise CliError(
            "current_metadata_mismatch",
            "current.json optional scopes contradict its version snapshot",
            3,
            {"current_version": current_version},
        )
    return info


def build_minimal_current(old, new_version_sha):
    activated = []
    seen = set()

    def push(value):
        if not isinstance(value, str) or not SHA_RE.fullmatch(value):
            return
        if value == new_version_sha or value in seen:
            return
        seen.add(value)
        activated.append(value)

    for value in old["current"].get("activatedVersions", []):
        push(value)
    push(old["current"]["version"])
    if len(activated) > MAX_ACTIVATED_VERSIONS:
        raise CliError("activated_versions_limit", "activatedVersions exceeds consumer limit", 3)
    next_current = {
        "schema": UPDATE_SCHEMA,
        "generation": old["current"]["generation"] + 1,
        "version": new_version_sha,
    }
    if activated:
        next_current["activatedVersions"] = activated
    return next_current


def verify_bucket_graph(package, readback_bytes):
    version_key = package["version_key"]
    version_bytes = readback_bytes.get(version_key)
    if version_bytes is None:
        raise CliError("readback_missing", f"version missing during graph verify: {version_key}", 3)
    if sha256_hex(version_bytes) != package["version_sha"]:
        raise CliError("readback_mismatch", "version digest mismatch during graph verify", 3)
    version = parse_json_bytes(version_bytes, "version object")
    base_version, parent_version, refs = validate_version_contract(version)
    if base_version != package["base_version"] or parent_version != package["parent_version"]:
        raise CliError("contract_violation", "bucket version base/parent mismatch", 3)
    for scope_key, _year, _level, ref in refs:
        key = ref["key"]
        manifest_bytes = readback_bytes.get(key)
        if manifest_bytes is None:
            raise CliError("readback_missing", f"manifest missing from readback: {key}", 3)
        if len(manifest_bytes) != ref["bytes"] or sha256_hex(manifest_bytes) != ref["sha256"]:
            raise CliError("readback_mismatch", f"manifest digest mismatch: {key}", 3)
        _base_info, items = validate_manifest_contract(manifest_bytes, scope_key, version)
        for item in items:
            pkey = item["key"]
            patch_bytes = readback_bytes.get(pkey)
            if patch_bytes is None:
                raise CliError("readback_missing", f"patch missing from readback: {pkey}", 3)
            if len(patch_bytes) != item["bytes"] or sha256_hex(patch_bytes) != item["sha256"]:
                raise CliError("readback_mismatch", f"patch digest mismatch: {pkey}", 3)
            validate_patch_contract(patch_bytes, item, scope_key)


def readback_package_objects(transport, package):
    readback = {}
    for key in sorted(package["objects"]):
        entry = package["objects"][key]
        obj = transport.get_object(key, max_bytes=KIND_LIMITS[entry["kind"]])
        if obj is None:
            raise CliError("readback_missing", f"object missing on readback: {key}", 3, {"key": key})
        data = obj["bytes"]
        if len(data) != entry["bytes"] or sha256_hex(data) != entry["sha256"]:
            raise CliError(
                "readback_mismatch",
                f"object digest mismatch on readback: {key}",
                3,
                {"key": key, "expected_sha256": entry["sha256"], "actual_sha256": sha256_hex(data)},
            )
        readback[key] = data
    verify_bucket_graph(package, readback)
    return readback


def readback_bucket_version(transport, target_sha):
    version_key = f"{UPDATE_PREFIX}versions/{target_sha}.json"
    obj = transport.get_object(version_key, max_bytes=KIND_LIMITS["version"])
    if obj is None:
        raise CliError("rollback_target_missing", f"target version missing in bucket: {version_key}", 3)
    version_bytes = obj["bytes"]
    if len(version_bytes) > KIND_LIMITS["version"] or sha256_hex(version_bytes) != target_sha:
        raise CliError("rollback_target_mismatch", "target version digest mismatch", 3)
    version = parse_json_bytes(version_bytes, "target version object")
    base_version, parent_version, refs = validate_version_contract(version)
    count = 1
    base_pins = None
    for scope_key, _year, _level, ref in refs:
        key = ref["key"]
        mobj = transport.get_object(key, max_bytes=KIND_LIMITS["manifest"])
        if mobj is None:
            raise CliError("rollback_readback_missing", f"target manifest missing: {key}", 3, {"key": key})
        manifest_bytes = mobj["bytes"]
        if len(manifest_bytes) != ref["bytes"] or sha256_hex(manifest_bytes) != ref["sha256"]:
            raise CliError("rollback_readback_mismatch", f"target manifest digest mismatch: {key}", 3, {"key": key})
        count += 1
        base_info, items = validate_manifest_contract(manifest_bytes, scope_key, version)
        if base_pins is None:
            base_pins = base_info
        elif base_pins != base_info:
            raise CliError("contract_violation", "target manifests disagree on base pins", 3)
        for item in items:
            pkey = item["key"]
            pobj = transport.get_object(pkey, max_bytes=KIND_LIMITS["patch"])
            if pobj is None:
                raise CliError("rollback_readback_missing", f"target patch missing: {pkey}", 3, {"key": pkey})
            patch_bytes = pobj["bytes"]
            if len(patch_bytes) != item["bytes"] or sha256_hex(patch_bytes) != item["sha256"]:
                raise CliError("rollback_readback_mismatch", f"target patch digest mismatch: {pkey}", 3, {"key": pkey})
            count += 1
            validate_patch_contract(patch_bytes, item, scope_key)
    return {
        "version": version,
        "base_version": base_version,
        "parent_version": parent_version,
        "base_pins": base_pins,
        "readback_count": count,
    }


def reconcile_current_after_ambiguous(transport, old, next_bytes, write_id, ambiguous_kind, context):
    try:
        after = read_current(transport)
    except CliError as exc:
        raise CliError(
            "ambiguous_write_unreadable",
            "current put was ambiguous and read-back failed; refusing blind retry",
            3,
            {**context, "ambiguous": ambiguous_kind, "readback_error": exc.code},
        ) from exc
    if after is not None and after["bytes"] == next_bytes:
        return after, {
            "recovered_from_ambiguous": True,
            "ambiguous_kind": ambiguous_kind,
            "write_id_matched": after["metadata"].get("write-id") == write_id,
        }
    if old is not None and after is not None and after["etag"] == old["etag"] and after["bytes"] == old["bytes"]:
        raise CliError(
            "ambiguous_write_not_committed",
            "current put was ambiguous; read-back still shows the old current; refusing blind retry",
            3,
            {**context, "ambiguous": ambiguous_kind, "write_id": write_id},
        )
    if old is None and after is None:
        raise CliError(
            "ambiguous_write_not_committed",
            "current put was ambiguous; current is still absent; refusing blind retry",
            3,
            {**context, "ambiguous": ambiguous_kind, "write_id": write_id},
        )
    raise CliError(
        "ambiguous_write_unresolved",
        "current put was ambiguous and read-back shows a different current state",
        3,
        {
            **context,
            "ambiguous": ambiguous_kind,
            "write_id": write_id,
            "current_etag": after["etag"] if after else None,
        },
    )


def _validate_common_args(args):
    bucket = validate_bucket(args.bucket)
    endpoint = validate_endpoint(args.endpoint_url)
    aws_command = parse_aws_cli(args.aws_cli)
    work_dir = Path(args.work_dir)
    if not work_dir.exists() or not work_dir.is_dir():
        raise CliError("work_dir_missing", "--work-dir must be an existing directory", 2)
    try:
        timeout = float(args.command_timeout)
    except (TypeError, ValueError) as exc:
        raise CliError("invalid_timeout", "--command-timeout must be numeric", 2) from exc
    if timeout <= 0:
        raise CliError("invalid_timeout", "--command-timeout must be positive", 2)
    return {
        "bucket": bucket,
        "endpoint": endpoint,
        "aws_command": aws_command,
        "work_dir": work_dir,
        "timeout": timeout,
    }


def _print_json(payload, stream=sys.stdout):
    stream.write(json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2) + "\n")
    stream.flush()


def _write_receipt(path_raw, payload):
    if not path_raw:
        return
    path = Path(path_raw)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(canonical_bytes(payload) + b"\n")


def load_overlay_projector():
    path = Path(__file__).resolve().with_name("reproject_overlay.py")
    if not path.is_file():
        raise CliError("history_overlay_tool_missing", "reproject_overlay.py is missing beside ops CLI", 2)
    spec = importlib.util.spec_from_file_location("ctamap_reproject_overlay_ops", str(path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def parse_history_overlay_args(args):
    names = (
        "history_source_root",
        "history_source_manifest",
        "history_source_manifest_sha256",
        "history_version",
        "history_parent_meta",
        "history_overlay_out",
    )
    values = {name: getattr(args, name, None) for name in names}
    if not any(values.values()):
        return None
    for required in ("history_source_root", "history_source_manifest",
                     "history_source_manifest_sha256", "history_version"):
        if not values[required] or not str(values[required]).strip():
            raise CliError(
                "history_overlay_args_incomplete",
                f"--{required.replace('_', '-')} is required when history overlay options are used",
                2,
            )
    source_root = Path(values["history_source_root"]).expanduser().resolve()
    source_manifest = Path(values["history_source_manifest"]).expanduser().resolve()
    if not source_root.is_dir():
        raise CliError("history_source_root_missing", "--history-source-root is not a directory", 2)
    if not source_manifest.is_file():
        raise CliError("history_source_manifest_missing", "--history-source-manifest file is missing", 2)
    require_sha(values["history_source_manifest_sha256"], "--history-source-manifest-sha256", 2)
    version = values["history_version"]
    if not isinstance(version, str) or not version.strip() or len(version) > 128:
        raise CliError("history_version_invalid", "--history-version is invalid", 2)
    parent_meta = None
    if values["history_parent_meta"]:
        parent_meta = Path(values["history_parent_meta"]).expanduser().resolve()
        if not parent_meta.is_file():
            raise CliError("history_parent_meta_missing", "--history-parent-meta file is missing", 2)
    out_dir = Path(values["history_overlay_out"]).expanduser().resolve() if values["history_overlay_out"] else None
    return {
        "source_root": source_root,
        "source_manifest": source_manifest,
        "source_manifest_sha256": values["history_source_manifest_sha256"],
        "version": version,
        "parent_meta": parent_meta,
        "out_dir": out_dir,
    }


def build_package_history_overlay(package, opts):
    parent_meta_doc = None
    parent_meta_raw = None
    if opts.get("parent_meta") is not None:
        parent_meta_raw = opts["parent_meta"].read_bytes()
        try:
            parent_meta_doc = parse_json_bytes(parent_meta_raw, "parent overlay meta")
        except CliError as exc:
            raise CliError("history_parent_meta_invalid", exc.message, 2) from exc
    projector = load_overlay_projector()
    base_pins = package.get("base_pins") or {}
    root_pin = require_sha(base_pins.get("rootIndexSha256"), "package.base.rootIndexSha256", 2)
    manifest_pin = require_sha(base_pins.get("manifestSha256"), "package.base.manifestSha256", 2)
    try:
        built = projector.build_overlay_for_package(
            Path(package["package_dir"]), package["version_sha"],
            opts["source_root"], opts["source_manifest"], opts["source_manifest_sha256"],
            root_pin, opts["version"], package["base_version"], manifest_pin,
            parent_meta_doc,
        )
    except Exception as exc:
        code = getattr(exc, "code", type(exc).__name__)
        message = getattr(exc, "message", str(exc))
        raise CliError("history_overlay_build_failed", f"overlay build failed: {message}", 2,
                       {"cause": code}) from exc
    doc = built["doc"]
    meta = built["metaDoc"]
    pins = built["pins"]
    if doc.get("schema") != OVERLAY_SCHEMA:
        raise CliError("history_overlay_invalid", "overlay schema invalid", 2)
    if doc.get("baseRootIndexSha256") != root_pin or doc.get("baseVersion") != package["base_version"]:
        raise CliError("history_overlay_binding_mismatch", "overlay base pins mismatch package", 2)
    if doc.get("sourceManifestSha256") != opts["source_manifest_sha256"]:
        raise CliError("history_overlay_binding_mismatch", "overlay sourceManifestSha256 mismatch", 2)
    if doc.get("version") != opts["version"]:
        raise CliError("history_overlay_binding_mismatch", "overlay version mismatch", 2)
    if doc.get("activeVersion") != package["version_sha"] or pins.get("parentVersion") != package["parent_version"]:
        raise CliError("history_overlay_binding_mismatch", "overlay active/parent version mismatch", 2)
    if meta.get("schema") != OVERLAY_META_SCHEMA:
        raise CliError("history_overlay_meta_invalid", "overlay meta schema invalid", 2)
    if meta.get("overlayRawSha256") != built["overlaySha256"] or meta.get("overlayBytes") != len(built["overlayBytes"]):
        raise CliError("history_overlay_meta_invalid", "overlay meta raw digest/size mismatch", 2)
    if meta.get("overlayContentSha256") != projector.overlay_content_sha256(doc):
        raise CliError("history_overlay_meta_invalid", "overlay meta content digest mismatch", 2)
    parent_mode = "absent_parent_null"
    if package["parent_version"] is not None:
        parent_mode = "explicit" if parent_meta_doc is not None else "absent_parent_nonnull_assumed_empty"
    if parent_meta_doc is None and package["parent_version"] is None and built.get("parentMetaUsed"):
        raise CliError("history_parent_meta_unexpected", "parent meta supplied for first version", 2)
    overlay_key = f"{HISTORY_KEY_PREFIX}{root_pin}/overlays/{package['version_sha']}.json"
    meta_key = f"{HISTORY_KEY_PREFIX}{root_pin}/overlays/{package['version_sha']}.meta.json"
    if meta.get("overlayKey") != overlay_key or meta.get("metaKey") != meta_key:
        raise CliError("history_overlay_meta_invalid", "overlay meta key mismatch", 2)
    descriptor = {
        "schema": "ctamap.search-history-overlay-package.v1",
        "enabled": True,
        "version": opts["version"],
        "sourceManifestSha256": opts["source_manifest_sha256"],
        "rootIndexSha256": root_pin,
        "baseVersion": package["base_version"],
        "parentVersion": package["parent_version"],
        "activeVersion": package["version_sha"],
        "parentMetaMode": parent_mode,
        "parentMetaProvided": parent_meta_doc is not None,
        "parentMetaRawSha256": sha256_hex(parent_meta_raw) if parent_meta_raw is not None else None,
        "overlay": {"key": overlay_key, "bytes": len(built["overlayBytes"]), "sha256": built["overlaySha256"]},
        "meta": {"key": meta_key, "bytes": len(built["metaBytes"]), "sha256": built["metaSha256"]},
        "overlayContentSha256": built["overlayContentSha256"],
        "changesSha256": meta.get("changesSha256"),
        "counts": built["counts"],
        "cumulativeChanges": len(built.get("cumulativeChanges") or []),
        "parentMetaUsed": bool(built.get("parentMetaUsed")),
    }
    artifacts = {
        "overlay_bytes": built["overlayBytes"],
        "overlay_sha256": built["overlaySha256"],
        "meta_bytes": built["metaBytes"],
        "meta_sha256": built["metaSha256"],
        "overlay_manifest_bytes": built["overlayManifestBytes"],
        "build_receipt_bytes": built["buildReceiptBytes"],
        "overlay_doc": doc,
        "meta_doc": meta,
        "parent_meta_raw": parent_meta_raw,
    }
    return descriptor, artifacts


def write_history_overlay_out(out_dir, descriptor, artifacts):
    files = {
        "overlay.json": artifacts["overlay_bytes"],
        "overlay-manifest.json": artifacts["overlay_manifest_bytes"],
        "overlay-meta.json": artifacts["meta_bytes"],
        "build-receipt.json": artifacts["build_receipt_bytes"],
        f"objects/{artifacts['overlay_sha256']}.json": artifacts["overlay_bytes"],
    }
    out_dir = Path(out_dir)
    for rel, data in files.items():
        target = out_dir / rel
        if target.exists():
            if target.read_bytes() != data:
                raise CliError("history_overlay_out_conflict", f"existing history overlay output differs: {rel}", 2)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    (out_dir / "overlay-meta.json").write_bytes(artifacts["meta_bytes"])


def validate_history_overlay_document(doc, *, root, base, active, source=None, version=None):
    if not isinstance(doc, dict) or doc.get("schema") != OVERLAY_SCHEMA:
        raise CliError("history_overlay_invalid", "overlay schema invalid", 3)
    if doc.get("baseRootIndexSha256") != root or doc.get("baseVersion") != base:
        raise CliError("history_overlay_binding_mismatch", "overlay base/root pins mismatch", 3)
    if doc.get("activeVersion") != active:
        raise CliError("history_overlay_active_mismatch", "overlay activeVersion mismatch", 3)
    if source is not None and doc.get("sourceManifestSha256") != source:
        raise CliError("history_overlay_binding_mismatch", "overlay sourceManifestSha256 mismatch", 3)
    if version is not None and doc.get("version") != version:
        raise CliError("history_overlay_binding_mismatch", "overlay history version mismatch", 3)
    if not isinstance(doc.get("version"), str) or not doc.get("version"):
        raise CliError("history_overlay_invalid", "overlay version missing", 3)
    if not isinstance(doc.get("sourceManifestSha256"), str) or not SHA_RE.fullmatch(doc.get("sourceManifestSha256")):
        raise CliError("history_overlay_invalid", "overlay sourceManifestSha256 invalid", 3)
    if not isinstance(doc.get("suppressIdentities"), list) or not isinstance(doc.get("rows"), list):
        raise CliError("history_overlay_invalid", "overlay suppress/rows invalid", 3)
    for ident in doc["suppressIdentities"]:
        if not isinstance(ident, list) or len(ident) != 6 or not all(isinstance(x, str) for x in ident):
            raise CliError("history_overlay_invalid", "overlay suppressIdentities item invalid", 3)
    expected_keys = {"featureId", "code", "name", "level", "provinceCode", "provinceName", "year", "kind"}
    for row in doc["rows"]:
        if not isinstance(row, dict) or set(row.keys()) != expected_keys:
            raise CliError("history_overlay_invalid", "overlay row fields invalid", 3)
        if type(row.get("year")) is not int or row["year"] < 1949 or row["year"] > 2026:
            raise CliError("history_overlay_invalid", "overlay row year invalid", 3)
        if not all(isinstance(row.get(k), str) for k in expected_keys - {"year"}):
            raise CliError("history_overlay_invalid", "overlay row field type invalid", 3)
    return True


def validate_overlay_meta_document(meta, overlay_doc, overlay_bytes, *, key, meta_key,
                                   root, base, active, source, version, parent=None):
    if not isinstance(meta, dict) or meta.get("schema") != OVERLAY_META_SCHEMA:
        raise CliError("history_overlay_meta_invalid", "overlay meta schema invalid", 3)
    if meta.get("baseRootIndexSha256") != root or meta.get("baseVersion") != base:
        raise CliError("history_overlay_meta_invalid", "overlay meta base pins mismatch", 3)
    if meta.get("activeVersion") != active:
        raise CliError("history_overlay_meta_invalid", "overlay meta activeVersion mismatch", 3)
    if meta.get("sourceManifestSha256") != source or meta.get("version") != version:
        raise CliError("history_overlay_meta_invalid", "overlay meta source/version mismatch", 3)
    if parent is not None and meta.get("parentVersion") != parent:
        raise CliError("history_overlay_meta_invalid", "overlay meta parentVersion mismatch", 3)
    if meta.get("overlayKey") != key or meta.get("metaKey") != meta_key:
        raise CliError("history_overlay_meta_invalid", "overlay meta keys mismatch", 3)
    if meta.get("overlayBytes") != len(overlay_bytes) or meta.get("overlayRawSha256") != sha256_hex(overlay_bytes):
        raise CliError("history_overlay_meta_invalid", "overlay meta raw digest/bytes mismatch", 3)
    projector = load_overlay_projector()
    if meta.get("overlayContentSha256") != projector.overlay_content_sha256(overlay_doc):
        raise CliError("history_overlay_meta_invalid", "overlay meta content digest mismatch", 3)
    if not isinstance(meta.get("cumulativeChanges"), list):
        raise CliError("history_overlay_meta_invalid", "overlay meta cumulativeChanges invalid", 3)
    return True


def validate_publish_history_parent(transport, descriptor, artifacts, old_info, parent_version):
    mode = descriptor.get("parentMetaMode")
    if parent_version is None:
        if mode != "absent_parent_null":
            raise CliError("history_parent_meta_invalid", "first publish must use absent-parent mode", 3)
        return {"required": False, "reason": "first_publish_parent_null"}
    parent_scopes = None
    if old_info is not None:
        parent_scopes = old_info["version"].get("scopes")
    if not isinstance(parent_scopes, dict):
        raise CliError("parent_version_invalid", "parent version scopes unavailable", 3)
    if mode == "explicit":
        local_raw = artifacts.get("parent_meta_raw")
        if local_raw is None:
            raise CliError("history_parent_meta_missing", "local parent overlay meta missing", 3)
        parent_meta_key = f"{HISTORY_KEY_PREFIX}{descriptor['rootIndexSha256']}/overlays/{parent_version}.meta.json"
        parent_meta_obj = transport.get_object(parent_meta_key, max_bytes=OVERLAY_META_MAX_BYTES)
        if parent_meta_obj is None:
            raise CliError("parent_overlay_meta_missing", "parent overlay meta object missing in bucket", 3)
        if parent_meta_obj["bytes"] != local_raw:
            raise CliError("parent_overlay_meta_mismatch", "bucket parent overlay meta differs from local retained meta", 3)
        parent_meta = parse_json_bytes(parent_meta_obj["bytes"], "parent overlay meta")
        if parent_meta.get("schema") != OVERLAY_META_SCHEMA:
            raise CliError("parent_overlay_meta_invalid", "parent overlay meta schema invalid", 3)
        for field, expected in (
            ("baseRootIndexSha256", descriptor["rootIndexSha256"]),
            ("sourceManifestSha256", descriptor["sourceManifestSha256"]),
            ("version", descriptor["version"]),
            ("baseVersion", descriptor["baseVersion"]),
            ("activeVersion", parent_version),
        ):
            if parent_meta.get(field) != expected:
                raise CliError("parent_overlay_meta_invalid", f"parent overlay meta {field} mismatch", 3)
        overlay_key = f"{HISTORY_KEY_PREFIX}{descriptor['rootIndexSha256']}/overlays/{parent_version}.json"
        if parent_meta.get("overlayKey") != overlay_key:
            raise CliError("parent_overlay_meta_invalid", "parent overlay meta key mismatch", 3)
        overlay_obj = transport.get_object(overlay_key, max_bytes=OVERLAY_MAX_BYTES)
        if overlay_obj is None:
            raise CliError("parent_overlay_missing", "parent overlay object missing in bucket", 3)
        if (len(overlay_obj["bytes"]) != parent_meta.get("overlayBytes")
                or sha256_hex(overlay_obj["bytes"]) != parent_meta.get("overlayRawSha256")):
            raise CliError("parent_overlay_mismatch", "parent overlay object digest differs from parent meta", 3)
        parent_doc = parse_json_bytes(overlay_obj["bytes"], "parent overlay")
        validate_history_overlay_document(
            parent_doc, root=descriptor["rootIndexSha256"], base=descriptor["baseVersion"],
            active=parent_version, source=descriptor["sourceManifestSha256"], version=descriptor["version"])
        return {
            "required": True, "parentVersion": parent_version, "overlayKey": overlay_key,
            "overlayRawSha256": parent_meta.get("overlayRawSha256"),
            "metaKey": parent_meta_key, "metaSha256": sha256_hex(parent_meta_obj["bytes"]),
            "strong_binding": True,
        }
    if mode == "absent_parent_nonnull_assumed_empty":
        if parent_scopes:
            raise CliError(
                "parent_overlay_meta_required",
                "parent version has non-empty scopes; retained parent overlay meta input is required to build cumulative overlay",
                3, {"parent_version": parent_version, "scope_count": len(parent_scopes)},
            )
        return {"required": False, "reason": "parent_empty_scopes_no_overlay", "parentVersion": parent_version}
    raise CliError("history_parent_meta_invalid", "unsupported parent meta mode", 3)


def upload_and_verify_history_overlay(transport, descriptor, artifacts, write_id):
    uploaded = 0
    already_present = 0
    recovered = 0
    items = [
        ("overlay", descriptor["overlay"], artifacts["overlay_bytes"], artifacts["overlay_sha256"]),
        ("meta", descriptor["meta"], artifacts["meta_bytes"], artifacts["meta_sha256"]),
    ]
    for label, ref, data, digest in items:
        key = ref["key"]
        try:
            transport.put_object(key, data, if_none_match="*", write_id=write_id)
            uploaded += 1
        except AwsPutError as exc:
            if exc.kind == "precondition_failed":
                existing = transport.get_object(key, max_bytes=OVERLAY_MAX_BYTES if label == "overlay" else OVERLAY_META_MAX_BYTES)
                if existing is not None and existing["bytes"] == data and sha256_hex(existing["bytes"]) == digest:
                    already_present += 1
                else:
                    raise CliError("history_overlay_immutable_conflict",
                                   f"history overlay immutable key exists with different content: {key}", 3,
                                   {"key": key, "aws_code": exc.aws_code}) from exc
            else:
                raise CliError("history_overlay_put_failed", f"history overlay put failed: {key}", 3,
                               {"key": key, "kind": exc.kind, "aws_code": exc.aws_code}) from exc
        except AwsPutAmbiguous as exc:
            existing = transport.get_object(key, max_bytes=OVERLAY_MAX_BYTES if label == "overlay" else OVERLAY_META_MAX_BYTES)
            if existing is not None and existing["bytes"] == data and sha256_hex(existing["bytes"]) == digest:
                recovered += 1
            else:
                raise CliError("history_overlay_ambiguous_write",
                               f"history overlay put ambiguous and readback did not confirm: {key}", 3,
                               {"key": key, "ambiguous": exc.kind, "aws_code": exc.aws_code}) from exc
    # Exact GET read-back of both companion objects and cross-bindings before current CAS.
    overlay_obj = transport.get_object(descriptor["overlay"]["key"], max_bytes=OVERLAY_MAX_BYTES)
    if overlay_obj is None:
        raise CliError("history_overlay_readback_missing", "overlay object missing after upload", 3)
    if overlay_obj["bytes"] != artifacts["overlay_bytes"] or sha256_hex(overlay_obj["bytes"]) != descriptor["overlay"]["sha256"]:
        raise CliError("history_overlay_readback_mismatch", "overlay readback bytes/sha mismatch", 3)
    meta_obj = transport.get_object(descriptor["meta"]["key"], max_bytes=OVERLAY_META_MAX_BYTES)
    if meta_obj is None:
        raise CliError("history_overlay_readback_missing", "overlay meta missing after upload", 3)
    if meta_obj["bytes"] != artifacts["meta_bytes"] or sha256_hex(meta_obj["bytes"]) != descriptor["meta"]["sha256"]:
        raise CliError("history_overlay_readback_mismatch", "overlay meta readback bytes/sha mismatch", 3)
    overlay_doc = parse_json_bytes(overlay_obj["bytes"], "history overlay")
    validate_history_overlay_document(
        overlay_doc, root=descriptor["rootIndexSha256"], base=descriptor["baseVersion"],
        active=descriptor["activeVersion"], source=descriptor["sourceManifestSha256"], version=descriptor["version"])
    meta_doc = parse_json_bytes(meta_obj["bytes"], "history overlay meta")
    validate_overlay_meta_document(
        meta_doc, overlay_doc, overlay_obj["bytes"], key=descriptor["overlay"]["key"],
        meta_key=descriptor["meta"]["key"], root=descriptor["rootIndexSha256"],
        base=descriptor["baseVersion"], active=descriptor["activeVersion"],
        source=descriptor["sourceManifestSha256"], version=descriptor["version"],
        parent=descriptor["parentVersion"])
    return {
        "uploaded": uploaded, "already_present": already_present, "recovered": recovered,
        "readback_count": 2, "overlay_sha256": descriptor["overlay"]["sha256"],
        "meta_sha256": descriptor["meta"]["sha256"],
    }


def verify_rollback_history_overlay(transport, target_sha, target_info, trusted_base, current_version=None):
    version = target_info["version"]
    scopes = version.get("scopes")
    if not isinstance(scopes, dict):
        raise CliError("rollback_target_invalid", "rollback target scopes invalid", 3)
    if not scopes:
        return {"required": False, "reason": "empty_scopes_base_snapshot", "targetVersion": target_sha}
    root = trusted_base["root_index_sha256"]
    base = trusted_base["base_version"]
    key = f"{HISTORY_KEY_PREFIX}{root}/overlays/{target_sha}.json"
    meta_key = f"{HISTORY_KEY_PREFIX}{root}/overlays/{target_sha}.meta.json"
    overlay_obj = transport.get_object(key, max_bytes=OVERLAY_MAX_BYTES)
    if overlay_obj is None:
        target_meta_present = transport.get_object(meta_key, max_bytes=OVERLAY_META_MAX_BYTES) is not None
        current_new_chain = False
        if current_version is not None:
            current_meta_key = f"{HISTORY_KEY_PREFIX}{root}/overlays/{current_version}.meta.json"
            current_new_chain = transport.get_object(current_meta_key, max_bytes=OVERLAY_META_MAX_BYTES) is not None
        if target_meta_present or current_new_chain or trusted_base.get("history_required") is True:
            raise CliError("rollback_overlay_missing", "rollback target non-empty version overlay missing", 3,
                           {"target": target_sha, "key": key,
                            "history_mode": trusted_base.get("history_mode")})
        # Legacy/phase-compatible pre-overlay active chain: missing companion meta and non-full root
        # preserve old rollback behavior.
        return {
            "required": False, "reason": "legacy_chain_without_overlay", "targetVersion": target_sha,
            "legacyWithoutOverlay": True, "overlayKey": key, "metaKey": meta_key,
        }
    overlay_doc = parse_json_bytes(overlay_obj["bytes"], "rollback overlay")
    validate_history_overlay_document(overlay_doc, root=root, base=base, active=target_sha)
    result = {
        "required": True, "targetVersion": target_sha, "overlayKey": key,
        "overlayBytes": len(overlay_obj["bytes"]), "overlayRawSha256": sha256_hex(overlay_obj["bytes"]),
        "overlayContentSha256": load_overlay_projector().overlay_content_sha256(overlay_doc),
        "metaKey": meta_key, "metaPresent": False, "legacyWithoutMeta": False, "strongBinding": False,
    }
    meta_obj = transport.get_object(meta_key, max_bytes=OVERLAY_META_MAX_BYTES)
    if meta_obj is not None:
        meta_doc = parse_json_bytes(meta_obj["bytes"], "rollback overlay meta")
        validate_overlay_meta_document(
            meta_doc, overlay_doc, overlay_obj["bytes"], key=key, meta_key=meta_key,
            root=root, base=base, active=target_sha,
            source=meta_doc.get("sourceManifestSha256"), version=meta_doc.get("version"),
            parent=version.get("parentVersion"))
        result.update({
            "metaPresent": True, "strongBinding": True,
            "metaSha256": sha256_hex(meta_obj["bytes"]),
        })
    else:
        # Old legal overlays created before companion meta remain rollback-readable.
        result["legacyWithoutMeta"] = True
    return result


def cmd_dry_run(args):
    cfg = _validate_common_args(args)
    package = load_local_package(args.package_dir, args.verified_list, args.version_sha)
    if getattr(args, "require_publication_binding", False) and package["publication_binding"] is None:
        raise CliError(
            "publication_binding_required",
            "topology plan report with publicationBinding is required",
            2,
        )
    history_opts = parse_history_overlay_args(args)
    summary_fixture = (isinstance(package.get("summary"), dict)
                       and package["summary"].get("fixture") is True)
    if history_opts is None and not summary_fixture:
        # Classify the actual trusted base root/phase runtime config first; do
        # not reject legitimate legacy phase packages based on fixture=false.
        transport = AwsCliTransport(
            cfg["aws_command"], cfg["bucket"], cfg["endpoint"], cfg["work_dir"], cfg["timeout"]
        )
        trusted_base = read_trusted_bucket_base(transport)
        if trusted_base.get("history_required") is True:
            raise CliError(
                "history_overlay_args_required",
                "trusted full/unclassified root requires --history-source-root/manifest/manifest-sha256/version; omitting flags is not allowed",
                2,
                {"history_mode": trusted_base.get("history_mode"),
                 "history_reason": trusted_base.get("history_reason"),
                 "root_scope": trusted_base.get("root_scope")},
            )
    history_descriptor = None
    history_artifacts = None
    if history_opts is not None:
        history_descriptor, history_artifacts = build_package_history_overlay(package, history_opts)
        if history_opts.get("out_dir") is not None:
            write_history_overlay_out(history_opts["out_dir"], history_descriptor, history_artifacts)
    plan, digest = build_plan(package, cfg["bucket"], cfg["endpoint"], history_descriptor)
    result = {
        "schema": "ctamap-native-feature-publish-dry-run-v1",
        "ok": True,
        "rc": 0,
        "baseline_commit": BASELINE_COMMIT,
        "input_kind": package["input_kind"],
        "publication_binding_verified": package["publication_binding"] is not None,
        "validation_report_sha256": package["validation_report_sha256"],
        "plan": plan,
        "plan_sha256": digest,
    }
    if history_descriptor is not None:
        result["history_overlay"] = {
            k: history_descriptor[k] for k in (
                "schema", "version", "sourceManifestSha256", "rootIndexSha256", "baseVersion",
                "parentVersion", "activeVersion", "parentMetaMode", "parentMetaProvided",
                "parentMetaRawSha256", "overlay", "meta", "overlayContentSha256", "changesSha256",
                "counts", "cumulativeChanges",
            )
        }
    _write_receipt(args.receipt_out, result)
    _print_json(result)
    return 0


def cmd_publish(args):
    if not args.apply:
        raise CliError("apply_required", "publish requires --apply after reviewing dry-run", 2)
    cfg = _validate_common_args(args)
    package = load_local_package(args.package_dir, args.verified_list, args.version_sha)
    if getattr(args, "require_publication_binding", False) and package["publication_binding"] is None:
        raise CliError(
            "publication_binding_required",
            "topology plan report with publicationBinding is required",
            2,
        )
    history_opts = parse_history_overlay_args(args)
    summary_fixture = (isinstance(package.get("summary"), dict)
                       and package["summary"].get("fixture") is True)
    history_descriptor = None
    history_artifacts = None
    if history_opts is not None:
        history_descriptor, history_artifacts = build_package_history_overlay(package, history_opts)
        if history_opts.get("out_dir") is not None:
            write_history_overlay_out(history_opts["out_dir"], history_descriptor, history_artifacts)
    plan, digest = build_plan(package, cfg["bucket"], cfg["endpoint"], history_descriptor)
    trusted_base_pre = None
    transport = AwsCliTransport(
        cfg["aws_command"], cfg["bucket"], cfg["endpoint"], cfg["work_dir"], cfg["timeout"]
    )
    if history_opts is None and not summary_fixture:
        # Classify trusted root/phase config before plan digest rejection so
        # genuine phase compatibility is never misclassified as missing history.
        trusted_base_pre = read_trusted_bucket_base(transport)
        if trusted_base_pre.get("history_required") is True:
            raise CliError(
                "history_overlay_args_required",
                "trusted full/unclassified root requires --history-source-root/manifest/manifest-sha256/version; omitting flags is not allowed",
                3,
                {"history_mode": trusted_base_pre.get("history_mode"),
                 "history_reason": trusted_base_pre.get("history_reason"),
                 "root_scope": trusted_base_pre.get("root_scope")},
            )
    if not args.plan_sha256:
        raise CliError("plan_digest_required", "--plan-sha256 from dry-run is required", 2)
    require_sha(args.plan_sha256, "--plan-sha256", 2)
    if args.plan_sha256 != digest:
        raise CliError(
            "plan_digest_mismatch",
            "local inputs/config no longer match reviewed dry-run plan digest",
            2,
            {"expected": args.plan_sha256, "actual": digest},
        )

    # Before any immutable upload or current CAS: verify target-bucket trusted
    # root/base-manifest pins, the existing current snapshot chain, optional
    # metadata exactness, and parentVersion continuity.
    trusted_base = trusted_base_pre if trusted_base_pre is not None else read_trusted_bucket_base(transport)
    verify_package_against_trusted_base(package, trusted_base)
    if history_opts is None and trusted_base.get("history_required") is True:
        code = "history_overlay_required" if summary_fixture else "history_overlay_args_required"
        raise CliError(
            code,
            "trusted root requires history overlay; caller omitted history arguments (bypass rejected)",
            3,
            {"history_mode": trusted_base.get("history_mode"),
             "history_reason": trusted_base.get("history_reason"),
             "root_scope": trusted_base.get("root_scope")},
        )
    old = read_current(transport)
    old_info = None
    if old is not None:
        if old["current"]["version"] == package["version_sha"]:
            raise CliError("version_already_active", "target version is already current", 3)
        old_info = validate_current_snapshot(transport, old, trusted_base)
        if package["parent_version"] != old["current"]["version"]:
            raise CliError(
                "parent_version_mismatch",
                "new package parentVersion must equal current.version",
                3,
                {"parent_version": package["parent_version"], "current_version": old["current"]["version"]},
            )
    else:
        if package["parent_version"] is not None:
            raise CliError(
                "parent_version_mismatch",
                "first publish requires absent current and parentVersion null",
                3,
                {"parent_version": package["parent_version"]},
            )
    history_parent_info = None
    if history_descriptor is not None:
        if (history_descriptor["rootIndexSha256"] != trusted_base["root_index_sha256"]
                or history_descriptor["baseVersion"] != trusted_base["base_version"]
                or history_descriptor["parentVersion"] != package["parent_version"]
                or history_descriptor["activeVersion"] != package["version_sha"]):
            raise CliError("history_overlay_binding_mismatch",
                           "history overlay descriptor does not match trusted base/package", 3)
        history_parent_info = validate_publish_history_parent(
            transport, history_descriptor, history_artifacts, old_info, package["parent_version"])

    write_id = uuid.uuid4().hex
    uploaded = 0
    already_present = 0
    recovered_immutable = 0

    for key in sorted(package["objects"]):
        entry = package["objects"][key]
        if entry["reused"]:
            continue
        local_bytes = package["local_bytes"].get(key)
        if local_bytes is None:
            raise CliError("local_object_missing", f"local object missing before upload: {key}", 2)
        try:
            transport.put_object(key, local_bytes, if_none_match="*", write_id=write_id)
            uploaded += 1
        except AwsPutError as exc:
            if exc.kind == "precondition_failed":
                existing = transport.get_object(key, max_bytes=KIND_LIMITS[entry["kind"]])
                if (
                    existing is not None
                    and len(existing["bytes"]) == entry["bytes"]
                    and sha256_hex(existing["bytes"]) == entry["sha256"]
                ):
                    already_present += 1
                else:
                    raise CliError(
                        "immutable_conflict",
                        f"immutable object key already exists with different content: {key}",
                        3,
                        {"key": key, "aws_code": exc.aws_code},
                    ) from exc
            else:
                raise CliError(
                    "immutable_put_failed",
                    f"immutable put failed: {key}",
                    3,
                    {"key": key, "kind": exc.kind, "aws_code": exc.aws_code},
                ) from exc
        except AwsPutAmbiguous as exc:
            existing = transport.get_object(key, max_bytes=KIND_LIMITS[entry["kind"]])
            if (
                existing is not None
                and len(existing["bytes"]) == entry["bytes"]
                and sha256_hex(existing["bytes"]) == entry["sha256"]
            ):
                recovered_immutable += 1
            else:
                raise CliError(
                    "immutable_ambiguous_write",
                    f"immutable put was ambiguous and read-back did not confirm content: {key}",
                    3,
                    {"key": key, "ambiguous": exc.kind, "aws_code": exc.aws_code, "write_id": write_id},
                ) from exc

    # True read-back of every immutable object + transitive graph before current.
    readback_package_objects(transport, package)
    readback_count = len(package["objects"])
    history_readback = None
    if history_descriptor is not None:
        history_readback = upload_and_verify_history_overlay(
            transport, history_descriptor, history_artifacts, write_id)

    # Re-check old current after immutable read-back; any change fails closed.
    old_after_readback = read_current(transport)
    if old is None:
        if old_after_readback is not None:
            raise CliError(
                "current_created_by_competitor",
                "current.json appeared during immutable upload/read-back",
                3,
                {"actual_etag": old_after_readback["etag"]},
            )
        next_current = {"schema": UPDATE_SCHEMA, "generation": 1, "version": package["version_sha"]}
        cas_if_match = None
        cas_if_none_match = "*"
    else:
        if old_after_readback is None:
            raise CliError("current_disappeared", "current.json disappeared during immutable read-back", 3)
        if old_after_readback["etag"] != old["etag"] or old_after_readback["bytes"] != old["bytes"]:
            raise CliError(
                "stale_current",
                "current.json changed during immutable upload/read-back",
                3,
                {"expected_etag": old["etag"], "actual_etag": old_after_readback["etag"]},
            )
        next_current = build_minimal_current(old, package["version_sha"])
        cas_if_match = old["etag"]
        cas_if_none_match = None

    next_bytes = canonical_bytes(next_current)
    context = {"stage": "current_cas", "target_generation": next_current["generation"]}
    ambiguous_info = {}
    try:
        transport.put_object(
            CURRENT_KEY,
            next_bytes,
            if_match=cas_if_match,
            if_none_match=cas_if_none_match,
            write_id=write_id,
        )
    except AwsPutError as exc:
        if exc.kind == "precondition_failed":
            raise CliError(
                "competitor_conflict",
                "current CAS lost precondition; refusing overwrite or automatic retry",
                3,
                {"expected_etag": cas_if_match, "aws_code": exc.aws_code},
            ) from exc
        if exc.kind == "conditional_conflict":
            raise CliError(
                "current_conflict_409",
                "current CAS returned conditional conflict; re-read required",
                3,
                {"expected_etag": cas_if_match, "aws_code": exc.aws_code},
            ) from exc
        raise CliError(
            "current_put_failed",
            "current CAS failed explicitly",
            3,
            {"kind": exc.kind, "aws_code": exc.aws_code},
        ) from exc
    except AwsPutAmbiguous as exc:
        after, ambiguous_info = reconcile_current_after_ambiguous(
            transport, old, next_bytes, write_id, exc.kind, context
        )
        if after is None:
            raise CliError("current_readback_mismatch", "current.json missing after ambiguous put", 3)
    else:
        after = read_current(transport)
        if after is None:
            raise CliError("current_readback_mismatch", "current.json missing after CAS", 3)
        if after["bytes"] != next_bytes:
            raise CliError(
                "current_readback_mismatch",
                "current.json read-back does not equal committed bytes",
                3,
                {"expected_generation": next_current["generation"], "actual_generation": after["current"]["generation"]},
            )
        if after["metadata"].get("write-id") not in (None, write_id):
            raise CliError(
                "current_readback_write_id_mismatch",
                "current.json write-id metadata mismatch",
                3,
                {"write_id": write_id},
            )

    result = {
        "schema": SCHEMA_RESULT,
        "ok": True,
        "rc": 0,
        "baseline_commit": BASELINE_COMMIT,
        "command": "publish",
        "status": "published",
        "bucket": cfg["bucket"],
        "endpoint_url": cfg["endpoint"],
        "version_sha256": package["version_sha"],
        "version_key": package["version_key"],
        "base_version": package["base_version"],
        "parent_version": package["parent_version"],
        "verified_list_sha256": package["summary_sha256"],
        "input_kind": package["input_kind"],
        "publication_binding_verified": package["publication_binding"] is not None,
        "validation_report_sha256": package["validation_report_sha256"],
        "plan_sha256": digest,
        "current_key": CURRENT_KEY,
        "generation": next_current["generation"],
        "current_etag_before": old["etag"] if old else None,
        "current_etag_after": after["etag"],
        "write_id": write_id,
        "uploaded_count": uploaded,
        "already_present_count": already_present,
        "recovered_immutable_count": recovered_immutable,
        "reused_object_count": sum(1 for obj in package["objects"].values() if obj["reused"]),
        "readback_count": readback_count,
        "activated_versions": next_current.get("activatedVersions", []),
        **ambiguous_info,
    }
    if history_descriptor is not None:
        result["history_overlay"] = {
            "version": history_descriptor["version"],
            "sourceManifestSha256": history_descriptor["sourceManifestSha256"],
            "rootIndexSha256": history_descriptor["rootIndexSha256"],
            "baseVersion": history_descriptor["baseVersion"],
            "parentVersion": history_descriptor["parentVersion"],
            "activeVersion": history_descriptor["activeVersion"],
            "overlay": history_descriptor["overlay"],
            "meta": history_descriptor["meta"],
            "overlayContentSha256": history_descriptor["overlayContentSha256"],
            "changesSha256": history_descriptor["changesSha256"],
            "counts": history_descriptor["counts"],
            "parent_binding": history_parent_info,
            "readback": history_readback,
        }
    result["result_sha256"] = sha256_hex(canonical_bytes({k: v for k, v in result.items() if k != "result_sha256"}))
    _write_receipt(args.receipt_out, result)
    _print_json(result)
    return 0


def cmd_rollback(args):
    if not args.apply:
        raise CliError("apply_required", "rollback requires --apply", 2)
    cfg = _validate_common_args(args)
    target_sha = require_sha(args.version_sha, "--version-sha", 2)
    transport = AwsCliTransport(
        cfg["aws_command"], cfg["bucket"], cfg["endpoint"], cfg["work_dir"], cfg["timeout"]
    )
    trusted_base = read_trusted_bucket_base(transport)
    old = read_current(transport)
    if old is None:
        raise CliError("no_current", "current.json is absent; rollback is unavailable", 3)
    validate_current_snapshot(transport, old, trusted_base)
    activated = set([old["current"]["version"], *old["current"].get("activatedVersions", [])])
    if target_sha not in activated:
        raise CliError(
            "rollback_target_not_activated",
            "rollback target is not current or in activatedVersions",
            3,
            {"target": target_sha},
        )
    if old["current"]["version"] == target_sha:
        raise CliError("rollback_noop", "target version is already current", 3)

    try:
        target_info = readback_bucket_version(transport, target_sha)
    except CliError as exc:
        if exc.exit_code == 2:
            raise CliError(
                "rollback_target_invalid",
                "rollback target artifact contracts are invalid",
                3,
                {"target": target_sha, "cause": exc.code},
            ) from exc
        raise
    if target_info["base_version"] != trusted_base["base_version"]:
        raise CliError(
            "rollback_target_base_mismatch",
            "rollback target baseVersion does not match target bucket base",
            3,
            {"target": target_sha, "expected": target_info["base_version"], "actual": trusted_base["base_version"]},
        )
    if target_info.get("base_pins") is not None:
        verify_base_pins(target_info["base_pins"], trusted_base, "rollback_target")
    rollback_history = verify_rollback_history_overlay(
        transport, target_sha, target_info, trusted_base, current_version=old["current"]["version"])

    # Re-check current after target read-back; any change fails closed.
    old_after_readback = read_current(transport)
    if (
        old_after_readback is None
        or old_after_readback["etag"] != old["etag"]
        or old_after_readback["bytes"] != old["bytes"]
    ):
        raise CliError(
            "stale_current",
            "current.json changed during rollback target read-back",
            3,
            {
                "expected_etag": old["etag"],
                "actual_etag": old_after_readback["etag"] if old_after_readback else None,
            },
        )

    next_current = build_minimal_current(old, target_sha)
    next_bytes = canonical_bytes(next_current)
    write_id = uuid.uuid4().hex
    context = {"stage": "rollback_current_cas", "target_generation": next_current["generation"]}
    ambiguous_info = {}
    try:
        transport.put_object(
            CURRENT_KEY,
            next_bytes,
            if_match=old["etag"],
            write_id=write_id,
        )
    except AwsPutError as exc:
        if exc.kind == "precondition_failed":
            raise CliError(
                "competitor_conflict",
                "rollback CAS lost precondition; refusing overwrite or automatic retry",
                3,
                {"expected_etag": old["etag"], "aws_code": exc.aws_code},
            ) from exc
        if exc.kind == "conditional_conflict":
            raise CliError(
                "current_conflict_409",
                "rollback CAS returned conditional conflict; re-read required",
                3,
                {"expected_etag": old["etag"], "aws_code": exc.aws_code},
            ) from exc
        raise CliError(
            "current_put_failed",
            "rollback CAS failed explicitly",
            3,
            {"kind": exc.kind, "aws_code": exc.aws_code},
        ) from exc
    except AwsPutAmbiguous as exc:
        after, ambiguous_info = reconcile_current_after_ambiguous(
            transport, old, next_bytes, write_id, exc.kind, context
        )
        if after is None:
            raise CliError("current_readback_mismatch", "current.json missing after rollback put", 3)
    else:
        after = read_current(transport)
        if after is None:
            raise CliError("current_readback_mismatch", "current.json missing after rollback CAS", 3)
        if after["bytes"] != next_bytes:
            raise CliError(
                "current_readback_mismatch",
                "rollback current read-back does not equal committed bytes",
                3,
                {"expected_generation": next_current["generation"], "actual_generation": after["current"]["generation"]},
           )

    result = {
        "schema": SCHEMA_RESULT,
        "ok": True,
        "rc": 0,
        "baseline_commit": BASELINE_COMMIT,
        "command": "rollback",
        "status": "rolled_back",
        "bucket": cfg["bucket"],
        "endpoint_url": cfg["endpoint"],
        "from_version_sha256": old["current"]["version"],
        "to_version_sha256": target_sha,
        "from_generation": old["current"]["generation"],
        "generation": next_current["generation"],
        "current_etag_before": old["etag"],
        "current_etag_after": after["etag"],
        "write_id": write_id,
        "readback_count": target_info["readback_count"],
        "activated_versions": next_current.get("activatedVersions", []),
        **ambiguous_info,
    }
    result["history_overlay"] = rollback_history
    result["result_sha256"] = sha256_hex(canonical_bytes({k: v for k, v in result.items() if k != "result_sha256"}))
    _write_receipt(args.receipt_out, result)
    _print_json(result)
    return 0


def _base_snapshot_artifact(trusted_base):
    version = {
        "schema": UPDATE_SCHEMA,
        "baseVersion": trusted_base["base_version"],
        "parentVersion": None,
        "scopes": {},
    }
    data = canonical_bytes(version)
    sha = sha256_hex(data)
    key = f"{UPDATE_PREFIX}versions/{sha}.json"
    return version, data, sha, key


def _write_parent_version_out(path_raw, data):
    if not path_raw:
        return
    path = Path(path_raw)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        if path.read_bytes() != data:
            raise CliError("parent_version_out_conflict", "existing parent version file differs", 2)
        return
    path.write_bytes(data)


def cmd_init_base(args):
    cfg = _validate_common_args(args)
    transport = AwsCliTransport(
        cfg["aws_command"], cfg["bucket"], cfg["endpoint"], cfg["work_dir"], cfg["timeout"]
    )
    trusted_base = read_trusted_bucket_base(transport)
    _version, version_bytes, version_sha, version_key = _base_snapshot_artifact(trusted_base)
    old = read_current(transport)
    if old is not None:
        if old["current"]["version"] != version_sha:
            raise CliError(
                "current_exists",
                "current.json already exists; init-base is non-overwriting",
                3,
                {"current_version": old["current"]["version"], "base_snapshot_version": version_sha},
            )
        validate_current_snapshot(transport, old, trusted_base)

    plan = {
        "schema": "ctamap-native-feature-init-base-plan-v1",
        "baseline_commit": BASELINE_COMMIT,
        "bucket": cfg["bucket"],
        "endpoint_url": cfg["endpoint"],
        "base_version": trusted_base["base_version"],
        "base_root_index_sha256": trusted_base["root_index_sha256"],
        "base_manifest_sha256": trusted_base["base_manifest_sha256"],
        "base_snapshot_version_sha256": version_sha,
        "base_snapshot_version_key": version_key,
        "current_key": CURRENT_KEY,
        "current_before": (
            {"generation": old["current"]["generation"], "version": old["current"]["version"]}
            if old is not None else None
        ),
        "current_action": (
            "already-initialized" if old is not None else "put-if-none-match:*"
        ),
    }
    digest = sha256_hex(canonical_bytes(plan))
    plan["plan_sha256"] = digest
    if not args.apply:
        result = {
            "schema": "ctamap-native-feature-init-base-plan-result-v1",
            "ok": True,
            "rc": 0,
            "baseline_commit": BASELINE_COMMIT,
            "plan": plan,
            "plan_sha256": digest,
        }
        _print_json(result)
        return 0
    if not args.plan_sha256:
        raise CliError("plan_digest_required", "--plan-sha256 from init-base plan is required", 2)
    require_sha(args.plan_sha256, "--plan-sha256", 2)
    if args.plan_sha256 != digest:
        raise CliError(
            "plan_digest_mismatch",
            "target bucket base/current no longer match reviewed init-base plan",
            2,
            {"expected": args.plan_sha256, "actual": digest},
        )
    if old is not None:
        _write_parent_version_out(args.parent_version_out, version_bytes)
        result = {
            "schema": SCHEMA_RESULT,
            "ok": True,
            "rc": 0,
            "baseline_commit": BASELINE_COMMIT,
            "command": "init-base",
            "status": "already_initialized",
            "bucket": cfg["bucket"],
            "endpoint_url": cfg["endpoint"],
            "base_version": trusted_base["base_version"],
            "base_root_index_sha256": trusted_base["root_index_sha256"],
            "base_manifest_sha256": trusted_base["base_manifest_sha256"],
            "version_sha256": version_sha,
            "version_key": version_key,
            "generation": old["current"]["generation"],
            "current_etag_before": old["etag"],
            "current_etag_after": old["etag"],
            "write_id": None,
        }
        result["result_sha256"] = sha256_hex(canonical_bytes({k: v for k, v in result.items() if k != "result_sha256"}))
        _write_receipt(args.receipt_out, result)
        _print_json(result)
        return 0

    write_id = uuid.uuid4().hex
    try:
        transport.put_object(version_key, version_bytes, if_none_match="*", write_id=write_id)
    except AwsPutError as exc:
        if exc.kind == "precondition_failed":
            existing = transport.get_object(version_key, max_bytes=KIND_LIMITS["version"])
            if existing is None or existing["bytes"] != version_bytes:
                raise CliError("immutable_conflict", "base snapshot version key conflict", 3, {"key": version_key}) from exc
        else:
            raise CliError(
                "immutable_put_failed",
                "base snapshot version put failed",
                3,
                {"key": version_key, "kind": exc.kind, "aws_code": exc.aws_code},
            ) from exc
    except AwsPutAmbiguous as exc:
        existing = transport.get_object(version_key, max_bytes=KIND_LIMITS["version"])
        if existing is None or existing["bytes"] != version_bytes:
            raise CliError(
                "immutable_ambiguous_write",
                "base snapshot version put was ambiguous and read-back did not confirm content",
                3,
                {"key": version_key, "ambiguous": exc.kind, "aws_code": exc.aws_code, "write_id": write_id},
            ) from exc

    readback = transport.get_object(version_key, max_bytes=KIND_LIMITS["version"])
    if readback is None or sha256_hex(readback["bytes"]) != version_sha:
        raise CliError("readback_mismatch", "base snapshot version read-back digest mismatch", 3, {"key": version_key})

    old_after_readback = read_current(transport)
    if old_after_readback is not None:
        raise CliError(
            "current_created_by_competitor",
            "current.json appeared during init-base read-back",
            3,
            {"actual_etag": old_after_readback["etag"]},
        )
    next_current = {"schema": UPDATE_SCHEMA, "generation": 1, "version": version_sha}
    next_bytes = canonical_bytes(next_current)
    context = {"stage": "init_base_current_cas", "target_generation": 1}
    ambiguous_info = {}
    try:
        transport.put_object(
            CURRENT_KEY,
            next_bytes,
            if_none_match="*",
            write_id=write_id,
        )
    except AwsPutError as exc:
        if exc.kind == "precondition_failed":
            raise CliError(
                "competitor_conflict",
                "init-base current CAS lost precondition; refusing overwrite",
                3,
                {"expected_etag": None, "aws_code": exc.aws_code},
            ) from exc
        if exc.kind == "conditional_conflict":
            raise CliError(
                "current_conflict_409",
                "init-base current CAS returned conditional conflict",
                3,
                {"aws_code": exc.aws_code},
            ) from exc
        raise CliError(
            "current_put_failed",
            "init-base current CAS failed explicitly",
            3,
            {"kind": exc.kind, "aws_code": exc.aws_code},
        ) from exc
    except AwsPutAmbiguous as exc:
        after, ambiguous_info = reconcile_current_after_ambiguous(
            transport, None, next_bytes, write_id, exc.kind, context
        )
        if after is None:
            raise CliError("current_readback_mismatch", "current.json missing after init-base put", 3)
    else:
        after = read_current(transport)
        if after is None or after["bytes"] != next_bytes:
            raise CliError("current_readback_mismatch", "init-base current read-back mismatch", 3)

    _write_parent_version_out(args.parent_version_out, version_bytes)
    result = {
        "schema": SCHEMA_RESULT,
        "ok": True,
        "rc": 0,
        "baseline_commit": BASELINE_COMMIT,
        "command": "init-base",
        "status": "initialized",
        "bucket": cfg["bucket"],
        "endpoint_url": cfg["endpoint"],
        "base_version": trusted_base["base_version"],
        "base_root_index_sha256": trusted_base["root_index_sha256"],
        "base_manifest_sha256": trusted_base["base_manifest_sha256"],
        "version_sha256": version_sha,
        "version_key": version_key,
        "generation": 1,
        "current_etag_before": None,
        "current_etag_after": after["etag"],
        "write_id": write_id,
        "activated_versions": [],
        **ambiguous_info,
    }
    result["result_sha256"] = sha256_hex(canonical_bytes({k: v for k, v in result.items() if k != "result_sha256"}))
    _write_receipt(args.receipt_out, result)
    _print_json(result)
    return 0


def build_parser():
    parser = argparse.ArgumentParser(
        description="CTAmap controlled per-feature publish/rollback ops candidate (13d7848 baseline)"
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    def add_common(sub):
        sub.add_argument("--bucket", help="R2 bucket name (required)")
        sub.add_argument("--endpoint-url", help="https://<account_id>.r2.cloudflarestorage.com (required)")
        sub.add_argument("--aws-cli", default="aws", help="trusted aws CLI command (default: aws; may be JSON argv list)")
        sub.add_argument("--work-dir", default="D:/ctamap-work", help="existing temp directory for CLI scratch files")
        sub.add_argument("--command-timeout", type=float, default=60.0, help="per aws CLI call timeout seconds")
        sub.add_argument("--receipt-out", help="optional path to write JSON receipt")

    dry = subparsers.add_parser("dry-run", help="offline auditable upload plan")
    add_common(dry)
    dry.add_argument("--package-dir", required=True, help="local immutable package directory")
    dry.add_argument("--verified-list", required=True, help="producer build summary JSON (local verification list)")
    dry.add_argument("--version-sha", required=True, help="explicit target version sha256")
    dry.add_argument("--require-publication-binding", action="store_true", help="require topology plan publicationBinding")
    dry.add_argument("--history-source-root", help="local pinned 78-year thin search packages root for overlay projection")
    dry.add_argument("--history-source-manifest", help="local pinned 78-year thin search index manifest JSON")
    dry.add_argument("--history-source-manifest-sha256", help="expected source search manifest raw sha256")
    dry.add_argument("--history-version", help="history index data version string (e.g. full-1949-2026-macau-composed-v1)")
    dry.add_argument("--history-parent-meta", help="retained parent overlay-meta.json for cumulative projection")
    dry.add_argument("--history-overlay-out", help="optional local directory to write generated overlay artifacts/meta")
    dry.set_defaults(func=cmd_dry_run)

    pub = subparsers.add_parser("publish", help="apply reviewed plan: immutable upload/readback then CAS current")
    add_common(pub)
    pub.add_argument("--package-dir", required=True)
    pub.add_argument("--verified-list", required=True)
    pub.add_argument("--version-sha", required=True)
    pub.add_argument("--apply", action="store_true", help="explicitly authorize remote writes")
    pub.add_argument("--plan-sha256", help="plan digest printed by dry-run")
    pub.add_argument("--require-publication-binding", action="store_true", help="require topology plan publicationBinding")
    pub.add_argument("--history-source-root", help="local pinned 78-year thin search packages root for overlay projection")
    pub.add_argument("--history-source-manifest", help="local pinned 78-year thin search index manifest JSON")
    pub.add_argument("--history-source-manifest-sha256", help="expected source search manifest raw sha256")
    pub.add_argument("--history-version", help="history index data version string (e.g. full-1949-2026-macau-composed-v1)")
    pub.add_argument("--history-parent-meta", help="retained parent overlay-meta.json for cumulative projection")
    pub.add_argument("--history-overlay-out", help="optional local directory to write generated overlay artifacts/meta")
    pub.set_defaults(func=cmd_publish)

    rb = subparsers.add_parser("rollback", help="rollback only to an already activated version")
    add_common(rb)
    rb.add_argument("--version-sha", required=True, help="explicit already-activated target version sha256")
    rb.add_argument("--apply", action="store_true", help="explicitly authorize remote writes")
    rb.set_defaults(func=cmd_rollback)

    ib = subparsers.add_parser("init-base", help="non-overwriting initial empty-scopes base snapshot activation")
    add_common(ib)
    ib.add_argument("--apply", action="store_true", help="explicitly authorize remote writes")
    ib.add_argument("--plan-sha256", help="plan digest printed by init-base plan")
    ib.add_argument("--parent-version-out", help="optional local path to write base snapshot version JSON for producer")
    ib.set_defaults(func=cmd_init_base)

    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except CliError as exc:
        payload = {
            "schema": SCHEMA_ERROR,
            "ok": False,
            "baseline_commit": BASELINE_COMMIT,
            "error": {"code": exc.code, "message": exc.message, "context": exc.context},
        }
        _print_json(payload, sys.stderr)
        return exc.exit_code
    except Exception as exc:  # fail closed without traceback/secret leakage
        payload = {
            "schema": SCHEMA_ERROR,
            "ok": False,
            "baseline_commit": BASELINE_COMMIT,
            "error": {"code": "internal_error", "message": type(exc).__name__, "context": {}},
        }
        _print_json(payload, sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
