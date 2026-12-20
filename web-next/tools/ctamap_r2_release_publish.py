#!/usr/bin/env python3
"""CTAmap resumable private-R2 release uploader (Cloudflare REST, stdlib only).

Safety model:
- Uses the existing protected Cloudflare API token/account from env (values are
  never printed, logged, hashed into receipts, or written into plans).
- Locks the real compose plan + selected version + release manifest digests.
- Single writer via an exclusive OS lock in the local state directory.
- Before any write, lists all existing objects and streams/hashes every
  existing object that collides with the release manifest. Missing keys are
  uploaded; identical existing keys are skipped; any digest/size/unexpected-key
  conflict aborts without overwriting anything.
- Root/index objects are uploaded only after every data object has been
  uploaded and read back (size + SHA-256) and a fresh before-root remote check
  guarantees no concurrent root/conflict object appeared.
- The Cloudflare REST object API is not claimed to provide CAS. This tool is a
  sole-writer + full-digest-compare + before-root-check protocol.
- Progress is a resumable atomic JSON state plus append-only JSONL journal.

Subcommands:
  plan    validate compose plan/manifest/local files and write a locked plan
  upload  execute the locked plan (requires --apply --plan-sha256)
  verify  read-only verification of the remote bucket against a locked plan
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timezone
from pathlib import Path

SCHEMA_PLAN = "ctamap-native-map-r2-release-plan-v1"
SCHEMA_PROGRESS = "ctamap-native-map-r2-progress-v1"
SCHEMA_RECEIPT = "ctamap-native-map-r2-upload-receipt-v1"
SCHEMA_VERIFY = "ctamap-native-map-r2-verify-receipt-v1"
SCHEMA_ALLOWLIST = "ctamap.national-transfer-allowlist-v1"
SCHEMA_SEARCH_SUPPLEMENT = "ctamap.thin-search-supplement-v1"
SCHEMA_PREFILL_RECEIPT = "ctamap.native-prefill-receipt-v1"
SCHEMA_ACTIVATE_RECEIPT = "ctamap.native-activate-receipt-v1"
SCHEMA_COMPLETION = "ctamap.transfer-completion-marker-v1"
PREFILL_STARTUP_FAILURE_TERMINAL_CODES = (
    "unexpected_remote_objects",
    "activation_root_present_during_prefill",
    "existing_remote_size_conflict",
    "existing_remote_read_failed",
    "existing_remote_digest_conflict",
    "prefill_unverified_entries",
)
SHA_RE = re.compile(r"^[0-9a-f]{64}$")
SAFE_KEY_RE = re.compile(r"^[A-Za-z0-9_.-][A-Za-z0-9_./-]*$")
SEARCH_KEY_RE = re.compile(r"^packages/((?:19|20)[0-9]{2})/search\.json$")
SEARCH_FIELDS = ("featureId", "code", "name", "level", "provinceCode", "provinceName", "year", "kind")
SEARCH_LEVELS = ("province", "prefecture", "county")
PHASE_ROOT_KEY_RE = re.compile(r"^native-features/(?:phase\.json|phases/[A-Za-z0-9._-]{1,64}\.json)$")
NATIONAL_FIRST_YEAR = 1949
NATIONAL_LAST_YEAR = 2026
WRITE_REPLACE_ATTEMPTS = 20
WRITE_REPLACE_BASE_DELAY = 0.02

REAL_SELECTED_VERSION = "full-1949-2026-macau-composed-v1"
DEFAULT_API_BASE = "https://api.cloudflare.com/client/v4"
DEFAULT_BUCKET = "ctamap-native-map-prod"

REST_MAX_OBJECT_BYTES = 300_000_000
REAL_PLAN_MAX_OBJECT_OBSERVED = 6_941_610

ROOT_ACTIVATION_KEYS = {
    "manifest.json",
    ".native-features-manifest.json",
    ".native-features-full-scope-registry.json",
    "native-features/index.json",
    "native-annual/index.json",
    "downloads/index.json",
    "annual-formats/sizes.json",
}
ACTIVATION_PRIORITY = {
    ".native-features-full-scope-registry.json": 10,
    ".native-features-manifest.json": 20,
    "downloads/index.json": 100,
    "annual-formats/sizes.json": 110,
    "native-annual/index.json": 120,
    "manifest.json": 900,
    "native-features/index.json": 1000,
}
FULL_SCOPE_REGISTRY_SCHEMA = "ctamap-native-full-scope-registry-v1"
FULL_SCOPE_REGISTRY_KEY = ".native-features-full-scope-registry.json"
NATIVE_MANIFEST_KEY = ".native-features-manifest.json"
ROOT_INDEX_KEY = "native-features/index.json"


class PublishError(Exception):
    def __init__(self, code, message, exit_code=3, details=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.exit_code = int(exit_code)
        self.details = details or {}


def now_utc():
    return datetime.now(timezone.utc).isoformat()


def canonical_bytes(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def sha256_file(path):
    h = hashlib.sha256()
    total = 0
    with Path(path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
            total += len(chunk)
    return h.hexdigest(), total


def strict_json_file(path, label):
    try:
        raw = Path(path).read_bytes()
        value = json.loads(raw.decode("utf-8", "strict"))
    except Exception as exc:
        raise PublishError("invalid_json", f"{label} is not strict UTF-8 JSON: {exc}", 2)
    return value, raw


def load_env_file(path):
    p = Path(path)
    if not p.is_file():
        raise PublishError("env_file_missing", f"protected env file not found: {p}", 2)
    vals = {}
    for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            vals[k.strip()] = "".join(
                ch for ch in v.strip().strip('"\'')
                if ch not in "\u200b\u200c\u200d\ufeff" and not ch.isspace()
            )
    return vals


def resolve_credentials(env_file):
    """Resolve R2 credentials from an explicit env file or the public process env."""
    if env_file:
        vals = load_env_file(env_file)
        acct = vals.get("CLOUDFLARE_ACCOUNT_ID", "")
        token = vals.get("CLOUDFLARE_API_TOKEN", "")
    else:
        acct = os.environ.get("CLOUDFLARE_ACCOUNT_ID", "")
        token = os.environ.get("CLOUDFLARE_API_TOKEN", "")
    if not acct or not token:
        raise PublishError(
            "env_credentials_missing",
            "CLOUDFLARE_ACCOUNT_ID/CLOUDFLARE_API_TOKEN missing from --env-file or environment", 2)
    return acct, token


def safe_relative(value, label):
    if not isinstance(value, str) or not value or value.startswith("/") or "\\" in value or ":" in value:
        raise PublishError("invalid_key", f"{label} is not a safe relative path/key", 2)
    parts = value.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise PublishError("invalid_key", f"{label} contains an unsafe segment", 2)
    return value


def reject_staging_path(path, label):
    parts = Path(path).parts
    for part in parts:
        low = str(part).lower()
        if low in ("staging",) or low.endswith(".staging"):
            raise PublishError("staging_path_rejected", f"{label} points at a staging path", 2,
                               {"label": label, "part": str(part)})


def validate_entry_rel_path(rel, label):
    rel = safe_relative(rel, label)
    reject_staging_path(Path(rel), label)
    parts = rel.split("/")
    base = parts[-1]
    for part in parts:
        low = part.lower()
        if ".r3tmp." in low or ".r3write." in low or low.endswith(".part"):
            raise PublishError("internal_state_rejected", f"{label} references an internal temporary file", 2,
                               {"label": label})
        if low.startswith(".native-features-") and part not in (
            ".native-features-manifest.json", ".native-features-full-scope-registry.json"
        ):
            raise PublishError("internal_state_rejected", f"{label} references internal compose state/journal metadata", 2,
                               {"label": label})
    if any(tok in rel.lower() for tok in (
        ".native-features-build-", ".native-features-overlay-", ".native-features-compose-",
        "build-state.json", "build-journal.ndjson",
    )):
        raise PublishError("internal_state_rejected", f"{label} references internal compose state/journal metadata", 2,
                           {"label": label})
    return rel


def normalize_source_roots(raw_roots):
    if isinstance(raw_roots, (str, Path, dict)):
        raw_items = [raw_roots]
    elif isinstance(raw_roots, (list, tuple)):
        raw_items = list(raw_roots)
    else:
        raise PublishError("source_root_invalid", "source roots must be a path or list of paths", 2)
    if not raw_items:
        raise PublishError("source_root_missing", "at least one source root is required", 2)
    roots = []
    seen_names = set()
    for idx, item in enumerate(raw_items):
        if isinstance(item, dict):
            name = item.get("name")
            path_raw = item.get("path")
        else:
            s = str(item)
            name = None
            path_raw = s
            if "=" in s and not re.match(r"^[A-Za-z]:[\\/]", s):
                cand_name, cand_path = s.split("=", 1)
                if cand_name and cand_path:
                    name = cand_name
                    path_raw = cand_path
        if not name:
            name = f"root{idx}"
        if not isinstance(name, str) or not name or "/" in name or "\\" in name or ":" in name:
            raise PublishError("source_root_name_invalid", "source root name is invalid", 2)
        if name in seen_names:
            raise PublishError("source_root_duplicate_name", f"duplicate source root name: {name}", 2)
        seen_names.add(name)
        p = Path(str(path_raw))
        reject_staging_path(p, f"source root {name}")
        if not p.is_absolute():
            p = p.resolve()
        if not p.is_dir():
            raise PublishError("source_root_missing", f"source root not found: {p}", 2,
                               {"root_name": name})
        roots.append({"name": name, "path": str(p)})
    return roots


def resolve_entry_source(entry, roots):
    rel = validate_entry_rel_path(entry["source_rel"], f"source path for {entry['key']}")
    wanted = entry.get("source_root") or entry.get("root_hint")
    candidates = roots
    if wanted:
        matches = [r for r in roots if r["name"] == wanted]
        if len(matches) != 1:
            raise PublishError("source_root_name_unknown", "manifest source root name is not in allowed roots", 2,
                               {"root_name": wanted, "key": entry["key"]})
        candidates = matches
    found = {}
    for root in candidates:
        root_path = Path(root["path"]).resolve()
        p = root_path / rel
        if p.is_symlink():
            raise PublishError("source_symlink_rejected", f"source file is a symlink: {rel}", 2,
                               {"key": entry["key"], "source_rel": rel})
        if p.exists():
            if not p.is_file():
                raise PublishError("source_not_file", f"source path is not a file: {rel}", 2,
                                   {"key": entry["key"], "source_rel": rel})
            resolved = p.resolve()
            try:
                resolved.relative_to(root_path)
            except ValueError as exc:
                raise PublishError("source_escape", f"source path escapes source root: {rel}", 2) from exc
            reject_staging_path(resolved, f"source {rel}")
            found.setdefault(str(resolved), (root, resolved))
    if not found:
        raise PublishError("source_missing", f"source file missing under allowed roots: {rel}", 2,
                           {"key": entry["key"], "source_rel": rel, "root_count": len(roots)})
    if len(found) > 1:
        raise PublishError("ambiguous_source_path", f"source path found in multiple allowed roots: {rel}", 2,
                           {"key": entry["key"], "source_rel": rel})
    root, resolved = next(iter(found.values()))
    entry["source_root"] = root["name"]
    return root, resolved


def read_local_entry_bytes(entry, roots):
    _, path = resolve_entry_source(entry, roots)
    data = path.read_bytes()
    if len(data) != entry["bytes"]:
        raise PublishError("local_size_mismatch", f"local size mismatch for {entry['key']}", 3,
                           {"key": entry["key"], "expected": entry["bytes"], "actual": len(data)})
    digest = sha256_bytes(data)
    if digest != entry["sha256"]:
        raise PublishError("local_sha_mismatch", f"local SHA-256 mismatch for {entry['key']}", 3,
                           {"key": entry["key"], "expected": entry["sha256"], "actual": digest})
    return data


def find_source_file(rel, roots, preferred_path=None):
    rel = validate_entry_rel_path(rel, f"source {rel}")
    found = {}
    for root in roots:
        root_path = Path(root["path"]).resolve()
        p = root_path / rel
        if p.is_symlink():
            raise PublishError("source_symlink_rejected", f"source file is a symlink: {rel}", 2)
        if p.exists():
            if not p.is_file():
                raise PublishError("source_not_file", f"source path is not a file: {rel}", 2)
            resolved = p.resolve()
            try:
                resolved.relative_to(root_path)
            except ValueError as exc:
                raise PublishError("source_escape", f"source path escapes source root: {rel}", 2) from exc
            reject_staging_path(resolved, f"source {rel}")
            found[str(resolved)] = (root, resolved)
    if not found:
        raise PublishError("source_missing", f"source file missing under allowed roots: {rel}", 2,
                           {"source_rel": rel, "root_count": len(roots)})
    if len(found) > 1 and preferred_path is not None:
        pref = str(Path(preferred_path).resolve())
        if pref in found:
            r, p = found[pref]
            return r, p
    if len(found) > 1:
        raise PublishError("ambiguous_source_path", f"source path found in multiple allowed roots: {rel}", 2,
                           {"source_rel": rel})
    root, resolved = next(iter(found.values()))
    return root, resolved


def default_content_type(key):
    if key.endswith(".json"):
        return "application/json; charset=utf-8"
    if key.endswith(".html"):
        return "text/html; charset=utf-8"
    if key.endswith(".zip"):
        return "application/zip"
    if key.endswith(".gpkg"):
        return "application/geopackage+sqlite3"
    return "application/octet-stream"


def _replace_with_retry(src, dst, attempts=WRITE_REPLACE_ATTEMPTS, base_delay=WRITE_REPLACE_BASE_DELAY):
    """Same-volume replace with short retry for Windows sharing/antivirus races.

    The temporary file is created in dst's directory so os.replace is same-volume.
    Retries only transient Windows sharing/permission failures; never masks other
    errors, and never leaves a successful-looking target without the new bytes.
    """
    src = Path(src)
    dst = Path(dst)
    last = None
    for attempt in range(max(1, int(attempts))):
        try:
            os.replace(src, dst)
            return
        except OSError as exc:
            last = exc
            winerr = getattr(exc, "winerror", None)
            transient = isinstance(exc, PermissionError) or winerr in (5, 32, 33)
            if not transient or attempt + 1 >= attempts:
                break
            time.sleep(min(0.25, max(0.0, float(base_delay)) * (2 ** min(attempt, 4))))
    try:
        if src.exists():
            src.unlink()
    except OSError:
        pass
    raise last


def _bounded_io_error_details(exc, operation):
    """Bounded error classification for state/journal writes. No path/key/credential fields."""
    return {
        "operation": operation,
        "error_type": type(exc).__name__,
        "errno": getattr(exc, "errno", None),
        "winerror": getattr(exc, "winerror", None),
    }


def _cleanup_tmp_file(tmp):
    try:
        t = Path(tmp)
        if t.exists():
            t.unlink()
    except OSError:
        pass


def atomic_write_json(path, obj):
    path = Path(path)
    data = json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8")
    tmp = path.with_name(path.name + f".tmp.{os.getpid()}.{time.time_ns()}")
    operation = "mkdir"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        operation = "open"
        with tmp.open("wb") as fh:
            operation = "write"
            fh.write(data)
            operation = "flush"
            fh.flush()
            operation = "fsync"
            os.fsync(fh.fileno())
        operation = "replace"
        _replace_with_retry(tmp, path)
    except PublishError:
        _cleanup_tmp_file(tmp)
        raise
    except Exception as exc:
        _cleanup_tmp_file(tmp)
        raise PublishError(
            "atomic_write_failed",
            f"state write failed during {operation}",
            3,
            _bounded_io_error_details(exc, operation),
        ) from exc


def append_jsonl(path, obj):
    path = Path(path)
    rec = dict(obj)
    rec.setdefault("at", now_utc())
    line = json.dumps(rec, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
    operation = "mkdir"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        operation = "open"
        with path.open("a", encoding="utf-8", newline="\n") as fh:
            operation = "write"
            fh.write(line)
            operation = "flush"
            fh.flush()
    except PublishError:
        raise
    except Exception as exc:
        raise PublishError(
            "journal_write_failed",
            f"journal write failed during {operation}",
            3,
            _bounded_io_error_details(exc, operation),
        ) from exc


class FileLock:
    """Exclusive non-blocking OS lock backed by a local file."""

    def __init__(self, path):
        self.path = Path(path)
        self.handle = None

    def acquire(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = self.path.open("a+b")
        try:
            if os.name == "nt":
                import msvcrt
                fh.seek(0, os.SEEK_END)
                if fh.tell() == 0:
                    fh.write(b"0")
                    fh.flush()
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.handle = fh
            return self
        except OSError as exc:
            try:
                fh.close()
            except Exception:
                pass
            raise PublishError(
                "writer_lock_held",
                f"another writer holds {self.path}",
                3,
                {"lock_path": str(self.path)},
            ) from exc

    def release(self):
        if self.handle is not None:
            try:
                if os.name == "nt":
                    import msvcrt
                    self.handle.seek(0)
                    try:
                        msvcrt.locking(self.handle.fileno(), msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass
                else:
                    import fcntl
                    fcntl.flock(self.handle, fcntl.LOCK_UN)
            finally:
                try:
                    self.handle.close()
                except Exception:
                    pass
                self.handle = None

    def __enter__(self):
        return self.acquire()

    def __exit__(self, *args):
        self.release()
        return False


def verify_compose_plan(plan_path, expected_sha, selected_version, expected_digest=None):
    path = Path(plan_path)
    if not path.is_file():
        raise PublishError("compose_plan_missing", f"compose plan not found: {path}", 2)
    actual_sha = sha256_file(path)[0]
    if not expected_sha or actual_sha != expected_sha:
        raise PublishError(
            "compose_plan_sha_mismatch",
            "compose plan SHA does not match the locked value",
            2,
            {"compose_plan": str(path), "actual_sha256": actual_sha, "expected_sha256": expected_sha},
        )
    data, _ = strict_json_file(path, "compose plan")
    if not isinstance(data, dict):
        raise PublishError("compose_plan_invalid", "compose plan must be an object", 2)
    plan_digest = data.get("planDigest")
    if expected_digest is not None and plan_digest != expected_digest:
        raise PublishError("compose_plan_digest_mismatch", "compose planDigest mismatch", 2,
                           {"actual": plan_digest, "expected": expected_digest})
    version_root = Path(str(data.get("versionRoot", "")))
    staging_root = Path(str(data.get("stagingRoot", "")))
    if version_root.name != selected_version:
        raise PublishError(
            "compose_plan_version_mismatch",
            "selected version does not match compose plan versionRoot basename",
            2,
            {"selected_version": selected_version, "version_root_name": version_root.name},
        )
    if staging_root.name != selected_version + ".staging":
        raise PublishError(
            "compose_plan_staging_mismatch",
            "compose plan stagingRoot does not match selected version",
            2,
            {"selected_version": selected_version, "staging_root_name": staging_root.name},
        )
    return {
        "path": str(path),
        "sha256": actual_sha,
        "planDigest": plan_digest,
        "selected_version": selected_version,
        "versionRoot": str(version_root),
        "stagingRoot": str(staging_root),
        "fixture_only": bool(data.get("fixture_only")),
        "status": data.get("status"),
        "affectedYears": data.get("affectedYears"),
        "schema": data.get("schema"),
    }


def _parse_manifest_entries(manifest, roots):
    files = manifest.get("files")
    if not isinstance(files, list):
        files = manifest.get("objects")
    if not isinstance(files, list):
        files = manifest.get("entries")
    if not isinstance(files, list):
        raise PublishError(
            "manifest_invalid",
            "manifest must contain a files/objects/entries list",
            2,
        )
    entries = []
    seen = set()
    for idx, item in enumerate(files):
        if not isinstance(item, dict):
            raise PublishError("manifest_invalid", f"manifest entry[{idx}] must be an object", 2)
        key = item.get("key")
        if not isinstance(key, str) or not key:
            key = item.get("path")
        if not isinstance(key, str) or not key:
            key = item.get("objectKey")
        key = validate_entry_rel_path(key, f"manifest entry[{idx}] key")
        if not SAFE_KEY_RE.fullmatch(key):
            raise PublishError("invalid_key", f"manifest entry[{idx}] key has invalid characters", 2)
        if key in seen:
            raise PublishError("manifest_duplicate_key", f"duplicate manifest key: {key}", 2)
        seen.add(key)
        size = item.get("bytes")
        if size is None:
            size = item.get("size")
        if not isinstance(size, int) or isinstance(size, bool) or size < 0:
            raise PublishError("manifest_invalid", f"manifest entry[{idx}] has invalid bytes", 2)
        sha = item.get("sha256")
        if not isinstance(sha, str):
            sha = item.get("sha")
        if not isinstance(sha, str) or not SHA_RE.fullmatch(sha):
            raise PublishError(
                "manifest_missing_digest",
                f"manifest entry[{idx}] key={key} lacks a lowercase 64-hex sha256",
                2,
            )
        if "source_path" in item:
            source_rel = item.get("source_path")
        elif "source" in item:
            source_rel = item.get("source")
        elif "local_path" in item:
            source_rel = item.get("local_path")
        elif "key" in item and "path" in item and isinstance(item.get("path"), str) and item.get("path") != key:
            source_rel = item.get("path")
        else:
            source_rel = key
        source_rel = validate_entry_rel_path(source_rel, f"manifest entry[{idx}] source path")
        root_hint = item.get("root_name") or item.get("source_root")
        if root_hint is None and isinstance(item.get("root"), str):
            root_hint = item.get("root")
        if root_hint is not None:
            if not isinstance(root_hint, str) or not root_hint or "/" in root_hint or "\\" in root_hint or ":" in root_hint:
                raise PublishError("manifest_invalid", f"manifest entry[{idx}] root hint is invalid", 2)
        phase = item.get("phase") if isinstance(item.get("phase"), str) else None
        flag = None
        if phase is not None:
            flag = phase != "data"
        if flag is None:
            for fname in ("activation", "is_root", "root_index", "root"):
                if fname in item and isinstance(item.get(fname), bool):
                    flag = item.get(fname)
                    break
        if flag is None:
            flag = key in ROOT_ACTIVATION_KEYS
        ctype = item.get("content_type") or item.get("contentType") or default_content_type(key)
        if not isinstance(ctype, str) or not ctype:
            raise PublishError("manifest_invalid", f"manifest entry[{idx}] content_type invalid", 2)
        entry = {
            "key": key,
            "bytes": size,
            "sha256": sha,
            "source_rel": source_rel,
            "activation": bool(flag),
            "content_type": ctype,
            "manifest_order": idx,
        }
        if root_hint:
            entry["root_hint"] = root_hint
        if phase:
            entry["phase"] = phase
        entries.append(entry)
    return entries


def apply_manifest_activation_order(manifest, entries):
    order = manifest.get("activationOrder")
    if order is None:
        return
    if not isinstance(order, list) or not order or not all(isinstance(k, str) and k for k in order):
        raise PublishError("activation_order_invalid", "activationOrder must be a non-empty string list", 2)
    act_entries = [e for e in entries if e["activation"]]
    act_keys = {e["key"] for e in act_entries}
    if set(order) != act_keys or len(order) != len(set(order)):
        raise PublishError("activation_order_mismatch", "activationOrder does not exactly cover activation entries", 2)
    rank = {key: idx for idx, key in enumerate(order)}
    for ent in act_entries:
        ent["activation_rank"] = rank[ent["key"]]


def validate_combined_two_root_pre(manifest, roots, bucket):
    root_names = {r["name"] for r in roots}
    if not {"native", "catalog"}.issubset(root_names) or not root_names.issubset({"native", "catalog", "search"}):
        raise PublishError("two_source_roots_required",
                           "combined upload manifest requires named roots native and catalog (optional extra root: search)",
                           2, {"root_names": [r["name"] for r in roots]})
    mroots = manifest.get("roots")
    if not isinstance(mroots, dict) or set(mroots.keys()) != {"native", "catalog"}:
        raise PublishError("combined_roots_invalid", "combined manifest roots must be native and catalog", 2)
    for name in ("native", "catalog"):
        info = mroots.get(name)
        if not isinstance(info, dict) or not isinstance(info.get("root"), str):
            raise PublishError("combined_roots_invalid", f"combined manifest missing roots.{name}.root", 2)
        expected = Path(info["root"]).resolve()
        actual = Path(next(r["path"] for r in roots if r["name"] == name)).resolve()
        if expected != actual:
            raise PublishError("source_root_path_mismatch",
                               f"CLI root path for {name} differs from combined manifest root path", 2,
                               {"root_name": name})
    if not isinstance(manifest.get("r2Bucket"), str) or manifest.get("r2Bucket") != bucket:
        raise PublishError("combined_bucket_mismatch", "bucket differs from combined manifest r2Bucket", 2)


def validate_combined_two_root_post(manifest, entries, contract, bucket):
    roots_meta = manifest.get("roots") or {}
    for ent in entries:
        hint = ent.get("root_hint")
        if hint not in ("native", "catalog"):
            raise PublishError("combined_entry_root_invalid",
                               f"combined manifest entry lacks native/catalog root: {ent['key']}", 2)
    catalog_entries = [e for e in entries if e.get("root_hint") == "catalog"]
    expected_catalog = {"manifest.json"} | {f"packages/{y}/catalog.json" for y in range(1949, 2027)}
    catalog_keys = {e["key"] for e in catalog_entries}
    if catalog_keys != expected_catalog or len(catalog_entries) != len(expected_catalog):
        raise PublishError("catalog_scope_invalid",
                           "catalog root must contain only manifest.json and 78 packages/YYYY/catalog.json", 2,
                           {"catalog_count": len(catalog_entries)})
    native_entries = [e for e in entries if e.get("root_hint") == "native"]
    for ent in native_entries:
        key = ent["key"]
        if not (key.startswith("native-features/") or key in (
            ".native-features-manifest.json", ".native-features-full-scope-registry.json"
        )):
            raise PublishError("native_scope_invalid", f"native root contains non-public key: {key}", 2)
    if manifest.get("fileCount") != len(entries) or manifest.get("totalBytes") != sum(e["bytes"] for e in entries):
        raise PublishError("combined_totals_mismatch", "combined manifest fileCount/totalBytes mismatch entries", 2)
    cat_meta = roots_meta.get("catalog") if isinstance(roots_meta.get("catalog"), dict) else {}
    if isinstance(cat_meta.get("recordCount"), int) and cat_meta["recordCount"] != len(catalog_entries):
        raise PublishError("combined_catalog_count_mismatch", "combined catalog recordCount mismatch", 2)
    native_meta = roots_meta.get("native") if isinstance(roots_meta.get("native"), dict) else {}
    if isinstance(native_meta.get("recordCount"), int) and native_meta["recordCount"] != len(native_entries):
        raise PublishError("combined_native_count_mismatch", "combined native recordCount mismatch", 2)
    prod_binding = manifest.get("productionBinding") if isinstance(manifest.get("productionBinding"), dict) else {}
    env = prod_binding.get("env") if isinstance(prod_binding.get("env"), dict) else {}
    pin = env.get("NATIVE_FULL_SCOPE_REGISTRY_SHA256")
    if pin != contract.get("full_registry_sha256"):
        raise PublishError("combined_registry_pin_mismatch",
                           "combined productionBinding registry SHA differs from validated contract", 3,
                           {"expected": contract.get("full_registry_sha256")})
    if not contract.get("fullCoverage") or contract.get("scope") != "full-national":
        raise PublishError("combined_native_contract_incomplete",
                           "combined native root must be full-national fullCoverage", 3)
    do_not_set = prod_binding.get("doNotSet")
    if not isinstance(do_not_set, list) or "NATIVE_ANNUAL_ENABLED" not in do_not_set:
        raise PublishError("combined_binding_policy_invalid", "combined manifest must forbid NATIVE_ANNUAL_ENABLED", 2)
    if manifest.get("r2Bucket") != bucket:
        raise PublishError("combined_bucket_mismatch", "bucket mismatch", 2)


def _verify_local_entry(entry, roots):
    _, path = resolve_entry_source(entry, roots)
    sha, size = sha256_file(path)
    if size != entry["bytes"]:
        raise PublishError(
            "local_size_mismatch",
            f"local size mismatch for {entry['key']}",
            3,
            {"key": entry["key"], "expected": entry["bytes"], "actual": size},
        )
    if sha != entry["sha256"]:
        raise PublishError(
            "local_sha_mismatch",
            f"local SHA-256 mismatch for {entry['key']}",
            3,
            {"key": entry["key"], "expected": entry["sha256"], "actual": sha},
        )
    return path


def _read_manifest_bytes(entries_by_key, roots, key):
    ent = entries_by_key.get(key)
    if ent is None:
        return None
    path = _verify_local_entry(ent, roots)
    return path.read_bytes()


def _validate_root_contract(manifest, entries_by_key, roots):
    """Validate the real native-features contract when present.

    Full roots carry:
      manifest.fullScopeRegistry -> registry bytes/sha (full_registry_sha256)
      registry.rootIndex          -> native-features/index.json bytes/sha
      manifest.entryIndex         -> native-features/index.json bytes/sha
    The worker additionally requires NATIVE_FULL_SCOPE_REGISTRY_SHA256 to equal
    the registry SHA-256 for full roots.
    """
    contract = {"present": False}
    compose_manifest = None
    if manifest.get("schema") == "ctamap-native-features" or (
        isinstance(manifest.get("entryIndex"), dict) and isinstance(manifest.get("fullScopeRegistry"), dict)
    ):
        compose_manifest = manifest
    elif NATIVE_MANIFEST_KEY in entries_by_key:
        try:
            compose_manifest = json.loads(
                _read_manifest_bytes(entries_by_key, roots, NATIVE_MANIFEST_KEY).decode("utf-8")
            )
        except PublishError:
            raise
        except Exception as exc:
            raise PublishError("root_contract_invalid", f"cannot parse {NATIVE_MANIFEST_KEY}: {exc}", 3)
    if compose_manifest is None:
        return contract
    if not isinstance(compose_manifest, dict):
        raise PublishError("root_contract_invalid", "native-features manifest must be an object", 3)

    entry_index = compose_manifest.get("entryIndex")
    if isinstance(entry_index, dict):
        key = safe_relative(entry_index.get("key"), "manifest.entryIndex.key")
        if key != ROOT_INDEX_KEY:
            raise PublishError("root_contract_invalid", "entryIndex.key must be native-features/index.json", 3)
        ent = entries_by_key.get(key)
        if ent is None:
            raise PublishError("root_contract_missing_object", f"manifest lacks entryIndex object: {key}", 3)
        if ent["bytes"] != entry_index.get("bytes") or ent["sha256"] != entry_index.get("sha256"):
            raise PublishError("root_contract_mismatch", "entryIndex pin differs from manifest entry", 3)

    registry_ref = compose_manifest.get("fullScopeRegistry")
    full_coverage = compose_manifest.get("fullCoverage") is True
    if full_coverage and not isinstance(registry_ref, dict):
        raise PublishError("root_contract_missing_registry", "full native-features manifest lacks fullScopeRegistry", 3)
    full_registry_sha = None
    registry_obj = None
    if isinstance(registry_ref, dict):
        rkey = safe_relative(registry_ref.get("key"), "manifest.fullScopeRegistry.key")
        if rkey != FULL_SCOPE_REGISTRY_KEY:
            raise PublishError("root_contract_invalid", "fullScopeRegistry.key must be .native-features-full-scope-registry.json", 3)
        rent = entries_by_key.get(rkey)
        if rent is None:
            raise PublishError("root_contract_missing_object", f"manifest lacks fullScopeRegistry object: {rkey}", 3)
        if rent["bytes"] != registry_ref.get("bytes") or rent["sha256"] != registry_ref.get("sha256"):
            raise PublishError("root_contract_mismatch", "fullScopeRegistry pin differs from manifest entry", 3)
        raw_registry = _read_manifest_bytes(entries_by_key, roots, rkey)
        if len(raw_registry) != rent["bytes"] or sha256_bytes(raw_registry) != rent["sha256"]:
            raise PublishError("root_contract_mismatch", "fullScopeRegistry bytes differ from manifest pin", 3)
        try:
            registry_obj = json.loads(raw_registry.decode("utf-8"))
        except Exception as exc:
            raise PublishError("root_contract_invalid", f"fullScopeRegistry is not JSON: {exc}", 3)
        if not isinstance(registry_obj, dict) or registry_obj.get("schema") != FULL_SCOPE_REGISTRY_SCHEMA:
            raise PublishError("root_contract_invalid", "fullScopeRegistry schema invalid", 3)
        if isinstance(entry_index, dict):
            if registry_obj.get("rootIndex") != entry_index:
                raise PublishError("root_contract_mismatch", "fullScopeRegistry.rootIndex differs from entryIndex pin", 3)
        full_registry_sha = rent["sha256"]

    contract.update({
        "present": True,
        "scope": compose_manifest.get("scope"),
        "fullCoverage": full_coverage,
        "coverage": compose_manifest.get("coverage"),
        "entryIndex": entry_index if isinstance(entry_index, dict) else None,
        "fullScopeRegistry": registry_ref if isinstance(registry_ref, dict) else None,
        "full_registry_sha256": full_registry_sha,
        "manifest_found": True,
    })
    return contract


def _prepare_entries(manifest, manifest_path, roots, verify_all_local=True):
    entries = _parse_manifest_entries(manifest, roots)
    by_key = {e["key"]: e for e in entries}
    is_compose = manifest.get("schema") == "ctamap-native-features" or (
        isinstance(manifest.get("entryIndex"), dict) and isinstance(manifest.get("fullScopeRegistry"), dict)
    )
    # Compose manifests describe data files but not the separately-written
    # manifest/registry root metadata; add them from the allowed roots so a
    # real contract can be published directly without copying files.
    if is_compose:
        mf_key = NATIVE_MANIFEST_KEY
        if mf_key not in by_key:
            _, mf_path = find_source_file(mf_key, roots, preferred_path=manifest_path)
            b = mf_path.read_bytes()
            entry = {
                "key": mf_key,
                "bytes": len(b),
                "sha256": sha256_bytes(b),
                "source_rel": mf_key,
                "activation": True,
                "content_type": default_content_type(mf_key),
                "manifest_order": len(entries),
            }
            entries.append(entry)
            by_key[mf_key] = entry
        for ref_name in ("entryIndex", "fullScopeRegistry"):
            ref = manifest.get(ref_name)
            if isinstance(ref, dict) and isinstance(ref.get("key"), str):
                rk = validate_entry_rel_path(ref["key"], f"manifest.{ref_name}.key")
                if rk not in by_key:
                    _, rp = find_source_file(rk, roots)
                    b = rp.read_bytes()
                    if len(b) != ref.get("bytes") or sha256_bytes(b) != ref.get("sha256"):
                        raise PublishError("root_contract_mismatch", f"{rk} does not match manifest pin", 3)
                    entry = {
                        "key": rk,
                        "bytes": len(b),
                        "sha256": sha256_bytes(b),
                        "source_rel": rk,
                        "activation": True,
                        "content_type": default_content_type(rk),
                        "manifest_order": len(entries),
                    }
                    entries.append(entry)
                    by_key[rk] = entry
                else:
                    ent = by_key[rk]
                    if ent["bytes"] != ref.get("bytes") or ent["sha256"] != ref.get("sha256"):
                        raise PublishError("root_contract_mismatch", f"{rk} entry differs from manifest pin", 3)

    # Legacy full plans verify every local file exactly once up front. Allowlist
    # batch plans (prefill/activate) skip the full-disk prehash: manifest SHA pins
    # the batch list, and every selected leaf is still locally SHA-verified right
    # before PUT (read_local_entry_bytes) plus remote GET readback SHA after PUT.
    if verify_all_local:
        for ent in entries:
            _verify_local_entry(ent, roots)

    contract = _validate_root_contract(manifest, by_key, roots)
    top_contract = manifest.get("root_contract") if isinstance(manifest.get("root_contract"), dict) else manifest.get("rootContract")
    if isinstance(top_contract, dict) and "full_registry_sha256" in top_contract:
        expected_pin = top_contract.get("full_registry_sha256")
        if contract.get("full_registry_sha256") not in (None, expected_pin):
            raise PublishError("root_contract_mismatch", "manifest root_contract full_registry_sha256 mismatch", 3)
        contract["full_registry_sha256"] = expected_pin or contract.get("full_registry_sha256")
    apply_manifest_activation_order(manifest, entries)
    return entries, contract


def expected_national_years():
    return list(range(NATIONAL_FIRST_YEAR, NATIONAL_LAST_YEAR + 1))


def entry_year_of(key):
    if not isinstance(key, str):
        return None
    m = re.search(r"(?:^|/)((?:19|20)[0-9]{2})(?:/|\.json$)", key)
    if not m:
        return None
    year = int(m.group(1))
    return year if NATIONAL_FIRST_YEAR <= year <= NATIONAL_LAST_YEAR else None


def entry_class_of(entry):
    cls = entry.get("object_class")
    if cls:
        return cls
    hint = entry.get("root_hint")
    if hint == "catalog":
        return "catalog"
    if hint == "search":
        return "search"
    return "native"


def parse_years_spec(raw):
    if raw is None:
        return None
    if isinstance(raw, (list, tuple, set)):
        tokens = [str(x).strip() for x in raw]
    else:
        tokens = [t for t in re.split(r"[,\s]+", str(raw).strip()) if t]
    years = set()
    for token in tokens:
        if not token:
            continue
        if "-" in token:
            parts = token.split("-", 1)
            if not (parts[0].isdigit() and parts[1].isdigit()):
                raise PublishError("invalid_batch_year", f"invalid year range: {token}", 2)
            start, end = int(parts[0]), int(parts[1])
            if start > end:
                raise PublishError("invalid_batch_year", f"descending year range: {token}", 2)
            for y in range(start, end + 1):
                years.add(y)
        else:
            if not token.isdigit():
                raise PublishError("invalid_batch_year", f"invalid year: {token}", 2)
            years.add(int(token))
    allowed = set(expected_national_years())
    bad = sorted(y for y in years if y not in allowed)
    if bad:
        raise PublishError("invalid_batch_year", "batch year outside 1949-2026", 2, {"years": bad})
    return sorted(years)


def parse_classes_spec(raw):
    if raw is None:
        return ["native", "catalog", "search"]
    if isinstance(raw, (list, tuple, set)):
        parts = [str(x).strip() for x in raw]
    else:
        parts = [t for t in re.split(r"[,\s]+", str(raw).strip()) if t]
    classes = []
    for p in parts:
        if p not in ("native", "catalog", "search"):
            raise PublishError("invalid_batch_class", f"unsupported class: {p}", 2)
        if p not in classes:
            classes.append(p)
    if not classes:
        raise PublishError("invalid_batch_class", "at least one class is required", 2)
    return classes


def validate_search_object_content(key, year, data):
    try:
        doc = json.loads(data.decode("utf-8", "strict"))
    except Exception as exc:
        raise PublishError("search_content_invalid", f"search object is not strict UTF-8 JSON: {key}: {exc}", 3,
                           {"key": key}) from exc
    if not isinstance(doc, dict) or set(doc.keys()) != {"results"} or not isinstance(doc.get("results"), list):
        raise PublishError("search_content_invalid", f"search object top-level must be only a results list: {key}", 3,
                           {"key": key})
    seen = set()
    for idx, row in enumerate(doc["results"]):
        if not isinstance(row, dict) or set(row.keys()) != set(SEARCH_FIELDS):
            raise PublishError("search_content_invalid", f"search row {idx} keys invalid: {key}", 3,
                               {"key": key, "row": idx})
        if isinstance(row["year"], bool) or not isinstance(row["year"], int) or row["year"] != year:
            raise PublishError("search_content_invalid", f"search row {idx} year mismatch: {key}", 3,
                               {"key": key, "row": idx, "expected_year": year, "actual_year": row.get("year")})
        if row["level"] not in SEARCH_LEVELS:
            raise PublishError("search_content_invalid", f"search row {idx} level invalid: {key}", 3,
                               {"key": key, "row": idx, "level": row.get("level")})
        for field in SEARCH_FIELDS:
            if field == "year":
                continue
            value = row[field]
            # Real sealed search rows (1980-1989) can carry empty code/kind
            # strings; export_native_search_index.py preserves those original
            # attributes. All other fields keep the original non-empty check.
            if not isinstance(value, str) or (not value and field not in ("code", "kind")) \
                    or len(value) > 256 \
                    or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
                raise PublishError("search_content_invalid", f"search row {idx} field {field} invalid: {key}", 3,
                                   {"key": key, "row": idx, "field": field})
        fid = row["featureId"]
        if fid in seen:
            raise PublishError("search_content_invalid", f"duplicate featureId in search object: {key}", 3,
                               {"key": key, "featureId": fid})
        seen.add(fid)


def _normalize_allowlist_pin(pin, allowed_search_keys, label):
    if not isinstance(pin, dict):
        raise PublishError("allowlist_invalid", f"{label} must be an object", 2)
    key = pin.get("key")
    if not isinstance(key, str) or key not in allowed_search_keys:
        raise PublishError("allowlist_invalid", f"{label} key is not in allowed thin-search keys", 2,
                           {"key": key})
    size = pin.get("bytes")
    if not isinstance(size, int) or isinstance(size, bool) or size < 0:
        raise PublishError("allowlist_invalid", f"{label} bytes invalid", 2, {"key": key})
    sha = pin.get("sha256")
    if not isinstance(sha, str) or not SHA_RE.fullmatch(sha):
        raise PublishError("allowlist_invalid", f"{label} sha256 invalid", 2, {"key": key})
    classification = pin.get("class", "optional-thin-search-data")
    if classification != "optional-thin-search-data":
        raise PublishError("allowlist_invalid", f"{label} class must be optional-thin-search-data", 2, {"key": key})
    if pin.get("activation") not in (None, False) or pin.get("root") not in (None, False):
        raise PublishError("allowlist_invalid", f"{label} may not be a root/activation object", 2, {"key": key})
    if pin.get("catalogRootHashCovers") not in (None, False):
        raise PublishError("allowlist_invalid", f"{label} must not claim catalog root hash coverage", 2, {"key": key})
    required = pin.get("requiredForActivation", True)
    if not isinstance(required, bool):
        raise PublishError("allowlist_invalid", f"{label} requiredForActivation must be boolean", 2, {"key": key})
    return {
        "key": key,
        "bytes": size,
        "sha256": sha,
        "class": classification,
        "activation": False,
        "root": False,
        "catalogRootHashCovers": False,
        "requiredForActivation": required,
    }


def _load_national_allowlist(path, manifest, manifest_sha, entries_by_key, roots, version):
    allow, raw = strict_json_file(path, "national transfer allowlist")
    if not isinstance(allow, dict) or allow.get("schema") != SCHEMA_ALLOWLIST:
        raise PublishError("allowlist_invalid", "allowlist schema invalid", 2)
    if allow.get("version") != version:
        raise PublishError("allowlist_version_mismatch", "allowlist version differs from selected version", 2,
                           {"allowlist_version": allow.get("version"), "expected": version})
    if manifest.get("versionIdentity") and allow.get("versionIdentity") != manifest.get("versionIdentity"):
        raise PublishError("allowlist_version_mismatch", "allowlist versionIdentity differs from combined manifest", 2)
    base_ref = allow.get("baseManifest")
    if not isinstance(base_ref, dict) or base_ref.get("sha256") != manifest_sha:
        raise PublishError("allowlist_base_manifest_mismatch", "allowlist baseManifest.sha256 differs from manifest", 2)
    if base_ref.get("fileCount") is not None and base_ref["fileCount"] != len(entries_by_key):
        raise PublishError("allowlist_base_manifest_mismatch", "allowlist baseManifest.fileCount mismatch", 2)
    if base_ref.get("totalBytes") is not None and base_ref["totalBytes"] != sum(e["bytes"] for e in entries_by_key.values()):
        raise PublishError("allowlist_base_manifest_mismatch", "allowlist baseManifest.totalBytes mismatch", 2)

    cat_ref = allow.get("catalogRoot")
    cat_manifest_meta = manifest.get("roots", {}).get("catalog", {}) if isinstance(manifest.get("roots"), dict) else {}
    cat_entry = entries_by_key.get("manifest.json")
    if not isinstance(cat_ref, dict) or not cat_entry:
        raise PublishError("allowlist_catalog_root_invalid", "allowlist catalogRoot/manifest entry missing", 2)
    if cat_ref.get("key") != "manifest.json" or cat_ref.get("bytes") != cat_entry["bytes"] \
            or cat_ref.get("sha256") != cat_entry["sha256"]:
        raise PublishError("allowlist_catalog_root_invalid", "allowlist catalogRoot pin differs from manifest.json", 2)
    if cat_ref.get("sha256") != cat_manifest_meta.get("manifestSha256"):
        raise PublishError("allowlist_catalog_root_invalid", "catalogRoot hash differs from combined manifest root hash", 2)
    if cat_ref.get("coversSearch") is not False:
        raise PublishError("allowlist_catalog_root_invalid", "catalogRoot must explicitly set coversSearch=false", 2)
    cat_raw = _read_manifest_bytes(entries_by_key, roots, "manifest.json")
    cat_manifest = json.loads(cat_raw.decode("utf-8", "strict"))
    years = expected_national_years()
    if cat_manifest.get("version") != manifest.get("version") \
            or cat_manifest.get("versionIdentity") != manifest.get("versionIdentity"):
        raise PublishError("allowlist_catalog_root_invalid", "catalog manifest version/versionIdentity mismatch", 2)
    if cat_manifest.get("years") != years:
        raise PublishError("allowlist_catalog_root_invalid", "catalog manifest years are not exact 1949-2026", 2)
    cat_files = cat_manifest.get("files")
    if not isinstance(cat_files, list) or len(cat_files) != len(years):
        raise PublishError("allowlist_catalog_root_invalid", "catalog manifest files count invalid", 2)
    expected_cat_keys = [f"packages/{y}/catalog.json" for y in years]
    seen_cat = []
    for item in cat_files:
        if not isinstance(item, dict) or not isinstance(item.get("key"), str):
            raise PublishError("allowlist_catalog_root_invalid", "catalog manifest file pin invalid", 2)
        k = item["key"]
        if k.endswith("/search.json") or k not in entries_by_key:
            raise PublishError("allowlist_catalog_root_invalid", "catalog manifest unexpectedly covers search or unknown key", 2,
                               {"key": k})
        base = entries_by_key[k]
        if base["bytes"] != item.get("bytes") or base["sha256"] != item.get("sha256"):
            raise PublishError("allowlist_catalog_root_invalid", "catalog manifest file pin differs from combined manifest", 2,
                               {"key": k})
        seen_cat.append(k)
    if sorted(seen_cat) != expected_cat_keys:
        raise PublishError("allowlist_catalog_root_invalid", "catalog manifest is not exactly 78 catalog.json files", 2)

    native_ref = allow.get("nativeRoot")
    native_meta = manifest.get("roots", {}).get("native", {}) if isinstance(manifest.get("roots"), dict) else {}
    if not isinstance(native_ref, dict):
        raise PublishError("allowlist_native_root_invalid", "allowlist nativeRoot missing", 2)
    native_meta_fields = {
        "manifestSha256": (NATIVE_MANIFEST_KEY, "manifestSha256"),
        "rootIndexSha256": (ROOT_INDEX_KEY, "rootIndexSha256"),
        "registrySha256": (FULL_SCOPE_REGISTRY_KEY, "fullScopeRegistrySha256"),
    }
    for field, (key, meta_field) in native_meta_fields.items():
        ent = entries_by_key.get(key)
        if not ent or native_ref.get(field) != ent["sha256"] or native_meta.get(meta_field) != ent["sha256"]:
            raise PublishError("allowlist_native_root_invalid", f"nativeRoot.{field} mismatch", 2, {"field": field})
    native_manifest = json.loads(_read_manifest_bytes(entries_by_key, roots, NATIVE_MANIFEST_KEY).decode("utf-8", "strict"))
    if native_manifest.get("years") != years:
        raise PublishError("allowlist_native_root_invalid", "native manifest years are not exact 1949-2026", 2)
    if native_manifest.get("fullCoverage") is not True or native_manifest.get("scope") != "full-national":
        raise PublishError("allowlist_native_root_invalid", "native manifest is not full-national fullCoverage", 2)

    search = allow.get("searchObjects")
    if not isinstance(search, dict):
        raise PublishError("allowlist_search_invalid", "searchObjects missing", 2)
    if search.get("class") != "optional-thin-search-data" or search.get("activation") is not False \
            or search.get("root") is not False or search.get("catalogRootHashCovers") is not False:
        raise PublishError("allowlist_search_invalid", "searchObjects must be non-root optional data not covered by catalog root hash", 2)
    allowed_years = search.get("allowedYears")
    if allowed_years != years:
        raise PublishError("allowlist_search_invalid", "searchObjects.allowedYears must be exact 1949-2026", 2)
    keys = search.get("keys")
    expected_keys = [f"packages/{y}/search.json" for y in years]
    if keys != expected_keys:
        raise PublishError("allowlist_search_invalid", "searchObjects.keys must be exact 78 standard thin-search keys", 2)
    allowed_search_keys = set(expected_keys)
    for key in expected_keys:
        if SEARCH_KEY_RE.fullmatch(key) is None:
            raise PublishError("allowlist_search_invalid", "search key failed standard pattern", 2, {"key": key})
        if key in entries_by_key:
            raise PublishError("allowlist_search_invalid", "search key collides with base manifest key", 2, {"key": key})

    pins = {}
    optional_items = allow.get("optionalDataObjects") or []
    if not isinstance(optional_items, list):
        raise PublishError("allowlist_invalid", "optionalDataObjects must be a list", 2)
    for idx, item in enumerate(optional_items):
        pin = _normalize_allowlist_pin(item, allowed_search_keys, f"optionalDataObjects[{idx}]")
        key = pin["key"]
        if key in pins and (pins[key]["bytes"] != pin["bytes"] or pins[key]["sha256"] != pin["sha256"]):
            raise PublishError("allowlist_search_pin_conflict", "conflicting duplicate search pin", 2, {"key": key})
        pins[key] = pin

    phase_pins = {}
    phase_items = allow.get("phaseRoots") or []
    if not isinstance(phase_items, list):
        raise PublishError("allowlist_invalid", "phaseRoots must be a list", 2)
    for idx, item in enumerate(phase_items):
        if not isinstance(item, dict):
            raise PublishError("allowlist_invalid", f"phaseRoots[{idx}] must be an object", 2)
        key = item.get("key")
        if not isinstance(key, str) or PHASE_ROOT_KEY_RE.fullmatch(key) is None:
            raise PublishError("allowlist_phase_invalid", f"phaseRoots[{idx}] key outside immutable phase allowlist", 2,
                               {"key": key})
        if key in entries_by_key or key in allowed_search_keys:
            raise PublishError("allowlist_phase_invalid", "phase key collides with national release object", 2, {"key": key})
        size = item.get("bytes")
        sha = item.get("sha256")
        if not isinstance(size, int) or isinstance(size, bool) or size < 0 or not isinstance(sha, str) or not SHA_RE.fullmatch(sha):
            raise PublishError("allowlist_phase_invalid", f"phaseRoots[{idx}] bytes/sha256 invalid", 2, {"key": key})
        if item.get("nationalRoot") not in (None, False) or item.get("writable") not in (None, False) \
                or item.get("activation") not in (None, False):
            raise PublishError("allowlist_phase_invalid", "phase pin must be immutable non-writable non-national metadata", 2,
                               {"key": key})
        if key in phase_pins:
            raise PublishError("allowlist_phase_invalid", "duplicate phase root pin", 2, {"key": key})
        phase_pins[key] = {"key": key, "bytes": size, "sha256": sha,
                           "class": "immutable-phase-root-metadata",
                           "nationalRoot": False, "writable": False, "activation": False}

    return {
        "path": str(Path(path)),
        "sha256": sha256_bytes(raw),
        "schema": SCHEMA_ALLOWLIST,
        "version": version,
        "versionIdentity": allow.get("versionIdentity"),
        "baseManifestSha256": manifest_sha,
        "catalogRoot": copy_pin(cat_ref),
        "nativeRoot": {
            "manifestSha256": native_ref.get("manifestSha256"),
            "rootIndexSha256": native_ref.get("rootIndexSha256"),
            "registrySha256": native_ref.get("registrySha256"),
        },
        "allowedSearchYears": years,
        "allowedSearchKeys": expected_keys,
        "searchPins": pins,
        "phasePins": phase_pins,
    }


def copy_pin(value):
    return {k: value.get(k) for k in ("key", "bytes", "sha256")} if isinstance(value, dict) else None


def _load_search_supplements(paths, allow_ctx, manifest, manifest_sha):
    supplements = []
    pins = {k: dict(v) for k, v in allow_ctx["searchPins"].items()}
    allowed_search_keys = set(allow_ctx["allowedSearchKeys"])
    for idx, raw_path in enumerate(paths or []):
        obj, raw = strict_json_file(raw_path, f"search supplement[{idx}]")
        if not isinstance(obj, dict) or obj.get("schema") != SCHEMA_SEARCH_SUPPLEMENT:
            raise PublishError("search_supplement_invalid", f"search supplement[{idx}] schema invalid", 2)
        if obj.get("version") != allow_ctx["version"] or obj.get("versionIdentity") != allow_ctx["versionIdentity"]:
            raise PublishError("search_supplement_version_mismatch", f"search supplement[{idx}] version differs from allowlist", 2)
        if obj.get("baseManifestSha256") not in (None, manifest_sha):
            raise PublishError("search_supplement_manifest_mismatch", f"search supplement[{idx}] baseManifestSha256 mismatch", 2)
        objs = obj.get("objects")
        if not isinstance(objs, list):
            raise PublishError("search_supplement_invalid", f"search supplement[{idx}] lacks objects list", 2)
        for j, item in enumerate(objs):
            pin = _normalize_allowlist_pin(item, allowed_search_keys, f"search supplement[{idx}].objects[{j}]")
            key = pin["key"]
            if key in pins and (pins[key]["bytes"] != pin["bytes"] or pins[key]["sha256"] != pin["sha256"]):
                raise PublishError("search_supplement_pin_conflict", "conflicting search pin for key", 2, {"key": key})
            pins[key] = pin
        supplements.append({"path": str(Path(raw_path)), "sha256": sha256_bytes(raw), "objectCount": len(objs)})
    return supplements, pins


def _make_optional_search_entry(key, pin, manifest_order):
    m = SEARCH_KEY_RE.fullmatch(key)
    if not m:
        raise PublishError("allowlist_search_invalid", "invalid thin-search key", 2, {"key": key})
    year = int(m.group(1))
    return {
        "key": key,
        "bytes": pin["bytes"],
        "sha256": pin["sha256"],
        "source_rel": key,
        "activation": False,
        "content_type": "application/json; charset=utf-8",
        "manifest_order": manifest_order,
        "root_hint": "search",
        "phase": "data",
        "optional_data": True,
        "object_class": "search",
        "classification": "optional-thin-search-data",
        "year": year,
        "catalog_root_hash_covers": False,
        "required_for_activation": bool(pin.get("requiredForActivation", True)),
    }


def _verify_search_entry_local(entry, roots):
    path = _verify_local_entry(entry, roots)
    data = path.read_bytes()
    validate_search_object_content(entry["key"], entry["year"], data)
    return path


def build_plan(manifest_path, source_root, version, bucket, compose_plan_path,
               expected_plan_sha256, expected_plan_digest, state_dir,
               allowlist_path=None, search_supplements=None, plan_mode="full",
               batch_years=None, batch_classes=None, batch_id=None):
    manifest_path = Path(manifest_path)
    if not manifest_path.is_file():
        raise PublishError("manifest_missing", f"release manifest not found: {manifest_path}", 2)
    reject_staging_path(manifest_path, "release manifest")
    roots = normalize_source_roots(source_root)
    compose_lock = verify_compose_plan(
        compose_plan_path, expected_plan_sha256, version, expected_plan_digest
    )
    manifest, manifest_raw = strict_json_file(manifest_path, "release manifest")
    if not isinstance(manifest, dict):
        raise PublishError("manifest_invalid", "release manifest must be an object", 2)
    manifest_sha = sha256_bytes(manifest_raw)
    if plan_mode not in ("full", "prefill", "activate"):
        raise PublishError("plan_mode_invalid", f"unsupported plan mode: {plan_mode}", 2)
    if plan_mode != "full" and not allowlist_path:
        raise PublishError("allowlist_required_for_mode", f"--allowlist is required for plan mode {plan_mode}", 2)
    if plan_mode == "full" and allowlist_path:
        raise PublishError("allowlist_mode_required", "use --plan-mode prefill or activate with --allowlist", 2)
    combined_schema = manifest.get("schema") == "ctamap.two_root_public_upload_manifest.v1"
    if combined_schema:
        validate_combined_two_root_pre(manifest, roots, bucket)
    base_entries, contract = _prepare_entries(manifest, manifest_path, roots,
                                              verify_all_local=not bool(allowlist_path))
    if not base_entries:
        raise PublishError("manifest_empty", "release manifest contains no objects", 2)
    combined_manifest = None
    if combined_schema:
        validate_combined_two_root_post(manifest, base_entries, contract, bucket)
        combined_manifest = {
            "schema": manifest.get("schema"),
            "version": manifest.get("version"),
            "versionIdentity": manifest.get("versionIdentity"),
            "targetProject": manifest.get("targetProject"),
            "productionCommit": manifest.get("productionCommit"),
            "r2Bucket": manifest.get("r2Bucket"),
            "activationOrder": manifest.get("activationOrder"),
            "fileCount": manifest.get("fileCount"),
            "totalBytes": manifest.get("totalBytes"),
            "productionBinding": manifest.get("productionBinding"),
            "rootsMeta": manifest.get("roots"),
        }
    global_entries = list(base_entries)
    release_meta = None
    batch_meta = None
    mode = "full"
    if allowlist_path:
        base_by_key = {e["key"]: e for e in base_entries}
        allow_ctx = _load_national_allowlist(
            allowlist_path, manifest, manifest_sha, base_by_key, roots, version
        )
        supplements, search_pins = _load_search_supplements(
            search_supplements, allow_ctx, manifest, manifest_sha
        )
        years = expected_national_years()
        search_years = parse_years_spec(batch_years)
        classes = parse_classes_spec(batch_classes)
        if plan_mode == "activate" and (search_years or batch_classes):
            raise PublishError("activate_batch_filter_invalid", "activate mode does not accept year/class filters", 2)
        selected_search_keys = []
        if plan_mode == "prefill":
            if search_years is None:
                search_years = years
            if "search" in classes:
                selected_search_keys = [k for k in sorted(search_pins)
                                        if int(SEARCH_KEY_RE.fullmatch(k).group(1)) in set(search_years)]
        elif plan_mode == "activate":
            missing_search = sorted(set(allow_ctx["allowedSearchKeys"]) - set(search_pins))
            if missing_search:
                raise PublishError("search_supplement_incomplete_for_activation",
                                   "activation requires explicit pins for all 78 thin-search years",
                                   2, {"missing_count": len(missing_search),
                                       "missing_years": [int(SEARCH_KEY_RE.fullmatch(k).group(1)) for k in missing_search[:10]]})
            selected_search_keys = sorted(search_pins)
        # Build metadata for all pinned optional search objects into the global allowlist.
        optional_entries = []
        for offset, key in enumerate(sorted(search_pins)):
            optional_entries.append(_make_optional_search_entry(key, search_pins[key], len(base_entries) + offset))
        optional_by_key = {e["key"]: e for e in optional_entries}
        for key in optional_by_key:
            if key in base_by_key:
                raise PublishError("allowlist_search_invalid", "optional search key collides with base manifest", 2, {"key": key})
        # Verify local bytes/SHA and JSON content for every search object this plan may write or certify.
        verify_search_keys = set(selected_search_keys) if plan_mode == "prefill" else set(search_pins)
        if verify_search_keys:
            if not any(r["name"] == "search" for r in roots):
                raise PublishError("search_source_root_required",
                                   "optional thin-search pins require a named search source root (--source-root search=PATH)", 2)
        for key in sorted(verify_search_keys):
            _verify_search_entry_local(optional_by_key[key], roots)
        global_entries.extend(optional_entries)
        release_meta = {
            "allowlist": {"path": allow_ctx["path"], "sha256": allow_ctx["sha256"]},
            "searchSupplements": supplements,
            "catalogRootHash": allow_ctx["catalogRoot"],
            "nativeRootHashes": allow_ctx["nativeRoot"],
            "searchActivationYears": allow_ctx["allowedSearchYears"],
            "searchPins": [dict(search_pins[k]) for k in sorted(search_pins)],
            "phasePins": [dict(allow_ctx["phasePins"][k]) for k in sorted(allow_ctx["phasePins"])],
            "requiredDataEntries": len([e for e in global_entries if not e["activation"]]),
            "requiredDataBytes": sum(e["bytes"] for e in global_entries if not e["activation"]),
            "catalogManifestCoversSearch": False,
        }
        if plan_mode == "prefill":
            selected_years = set(search_years) if search_years is not None else set(years)
            selected_classes = set(classes)
            selected = []
            for e in global_entries:
                if e["activation"]:
                    continue
                if entry_year_of(e["key"]) not in selected_years:
                    continue
                if entry_class_of(e) not in selected_classes:
                    continue
                selected.append(e)
            if not selected:
                raise PublishError("empty_prefill_batch", "prefill batch selected no objects", 2)
            if any(e["activation"] for e in selected):
                raise PublishError("prefill_activation_forbidden", "prefill batch may not contain activation roots", 2)
            selected = sorted(selected, key=lambda e: (entry_year_of(e["key"]) or 0, e["key"]))
            entries = selected
            mode = "prefill"
            batch_meta = {
                "mode": "prefill",
                "id": batch_id or f"prefill-{min(selected_years)}-{max(selected_years)}-{'-'.join(classes)}",
                "years": sorted(selected_years),
                "classes": classes,
                "entry_count": len(selected),
                "bytes": sum(e["bytes"] for e in selected),
                "search_entry_count": sum(1 for e in selected if entry_class_of(e) == "search"),
                "activation_entry_count": 0,
            }
        else:
            activation_entries = sorted([e for e in base_entries if e["activation"]], key=activation_sort_key)
            if not activation_entries:
                raise PublishError("activation_entries_missing", "activate plan requires national activation roots", 2)
            if activation_entries[-1]["key"] != "manifest.json":
                raise PublishError("catalog_manifest_not_last", "catalog manifest.json must be the last activation root", 2)
            entries = activation_entries
            mode = "activate"
            batch_meta = {
                "mode": "activate",
                "id": batch_id or "activate-national-roots",
                "years": years,
                "classes": [],
                "entry_count": len(entries),
                "bytes": sum(e["bytes"] for e in entries),
                "activation_entry_count": len(entries),
                "required_data_entry_count": release_meta["requiredDataEntries"],
                "required_data_bytes": release_meta["requiredDataBytes"],
                "search_required_years": years,
            }
        # Write an auditable batch list (small per-year list or root activation list).
        batch_list = {
            "schema": "ctamap.national-transfer-batch-list-v1",
            "mode": mode,
            "version": version,
            "versionIdentity": manifest.get("versionIdentity"),
            "baseManifestSha256": manifest_sha,
            "allowlistSha256": allow_ctx["sha256"],
            "allowlistPath": allow_ctx["path"],
            "searchSupplementSha256s": [s["sha256"] for s in supplements],
            "batch": {k: v for k, v in batch_meta.items()},
            "entries": [
                {
                    "key": e["key"],
                    "bytes": e["bytes"],
                    "sha256": e["sha256"],
                    "class": entry_class_of(e),
                    "year": entry_year_of(e["key"]),
                    "activation": bool(e["activation"]),
                    "optional_data": bool(e.get("optional_data", False)),
                }
                for e in entries
            ],
        }
        batch_meta["list_sha256"] = sha256_bytes(canonical_bytes(batch_list))
        batch_meta["list_file"] = "batch-list.json"
        state_dir = Path(state_dir)
        state_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_json(state_dir / "batch-list.json", batch_list)
    else:
        entries = base_entries

    activation_entries = [e for e in entries if e["activation"]]
    data_entries = [e for e in entries if not e["activation"]]
    max_obj = max(e["bytes"] for e in entries)
    if max_obj > REST_MAX_OBJECT_BYTES:
        raise PublishError(
            "object_exceeds_rest_limit",
            "an object exceeds the official REST PUT object size limit",
            3,
            {"max_object_bytes": max_obj, "rest_limit_bytes": REST_MAX_OBJECT_BYTES},
        )
    totals = {
        "objects": len(entries),
        "bytes": sum(e["bytes"] for e in entries),
        "max_object_bytes": max_obj,
        "data_objects": len(data_entries),
        "data_bytes": sum(e["bytes"] for e in data_entries),
        "activation_objects": len(activation_entries),
        "activation_bytes": sum(e["bytes"] for e in activation_entries),
        "activation_keys_ordered": [e["key"] for e in sorted(activation_entries, key=activation_sort_key)],
    }
    page_env_plan = None
    if contract.get("full_registry_sha256"):
        page_env_plan = {"NATIVE_FULL_SCOPE_REGISTRY_SHA256": contract["full_registry_sha256"]}
    core = {
        "schema": SCHEMA_PLAN,
        "version": version,
        "bucket": bucket,
        "manifest": {"path": str(manifest_path), "sha256": manifest_sha},
        "source_root": roots[0]["path"],
        "source_roots": roots,
        "compose_plan": compose_lock,
        "entries": entries,
        "totals": totals,
        "root_contract": contract,
        "pages_env_plan": page_env_plan,
        "combined_manifest": combined_manifest,
    }
    if allowlist_path:
        core["mode"] = mode
        core["batch"] = batch_meta
        core["release"] = release_meta
    plan_digest = sha256_bytes(canonical_bytes(core))
    plan = dict(core)
    plan["plan_sha256"] = plan_digest
    plan["created_utc"] = now_utc()
    plan["notes"] = {
        "rest_api_has_cas": False,
        "safety_model": "single-writer lock + preflight full existing-digest compare + before-root check",
        "overlay_roots": [{"name": r["name"], "path": r["path"]} for r in roots],
        "no_copy_overlay": True,
        "activation_order": totals["activation_keys_ordered"],
    }
    if allowlist_path:
        plan["notes"].update({
            "plan_mode": mode,
            "batch_id": batch_meta["id"],
            "allowlist": release_meta["allowlist"],
            "catalog_root_hash_is_distinct_from_search": True,
            "search_objects_are_optional_data_not_roots": True,
            "resume_never_uses_etag_as_sha_proof": True,
        })
    state_dir = Path(state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_json(state_dir / "plan.json", plan)
    return plan


def activation_sort_key(entry):
    if "activation_rank" in entry:
        return (0, entry["activation_rank"], entry.get("manifest_order", 0), entry["key"])
    return (1, ACTIVATION_PRIORITY.get(entry["key"], 500), entry.get("manifest_order", 0), entry["key"])


def plan_digest_of(plan):
    keys = [
        "schema", "version", "bucket", "manifest", "source_root", "source_roots",
        "compose_plan", "entries", "totals", "root_contract", "pages_env_plan",
        "combined_manifest",
    ]
    for extra in ("mode", "batch", "release"):
        if extra in plan:
            keys.append(extra)
    core = {k: plan[k] for k in keys}
    return sha256_bytes(canonical_bytes(core))


def _progress_signature(plan):
    return {
        "plan_sha256": plan["plan_sha256"],
        "version": plan["version"],
        "bucket": plan["bucket"],
        "manifest_sha256": plan["manifest"]["sha256"],
        "compose_plan_sha256": plan["compose_plan"]["sha256"],
        "compose_plan_digest": plan["compose_plan"].get("planDigest"),
    }


def _load_or_init_progress(plan, state_dir):
    path = Path(state_dir) / "progress.json"
    sig = _progress_signature(plan)
    if path.is_file():
        prog = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(prog, dict) or prog.get("schema") != SCHEMA_PROGRESS:
            raise PublishError("progress_invalid", "existing progress file has unexpected schema", 3)
        if prog.get("release") != sig:
            raise PublishError("progress_release_mismatch", "existing progress belongs to a different release lock", 3)
        prog.setdefault("objects", {})
        return prog, path
    return {
        "schema": SCHEMA_PROGRESS,
        "release": sig,
        "started_utc": now_utc(),
        "objects": {},
        "before_root_check": None,
        "root_activation_complete": False,
        "complete": False,
        "counts": {},
    }, path


def _save_progress(prog, path):
    prog["updated_utc"] = now_utc()
    count_by_status = {}
    for obj in (prog.get("objects") or {}).values():
        st = obj.get("status", "unknown")
        count_by_status[st] = count_by_status.get(st, 0) + 1
    prog["counts"] = count_by_status
    atomic_write_json(path, prog)


class R2RestClient:
    def __init__(self, api_base, account_id, token, bucket, timeout=60):
        self.api_base = api_base.rstrip("/")
        self.account_id = account_id
        self.token = token
        self.bucket = bucket
        self.timeout = timeout
        self._tls = threading.local()

    def _url(self, path_tail, query=None):
        base = f"{self.api_base}/accounts/{self.account_id}/r2/buckets/{self.bucket}{path_tail}"
        if query:
            base += "?" + urllib.parse.urlencode(query)
        return base

    def _get_opener(self):
        opener = getattr(self._tls, "opener", None)
        if opener is None:
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({}),
                urllib.request.HTTPSHandler(context=ssl.create_default_context()),
            )
            self._tls.opener = opener
        return opener

    def _open(self, req, timeout=None):
        return self._get_opener().open(req, timeout=timeout or self.timeout)

    def _request(self, method, path_tail, query=None, data=None, headers=None, timeout=None):
        hdrs = {
            "Authorization": "Bearer " + self.token,
            "User-Agent": "CTAmap-native-map-r2-release/1.0",
        }
        if headers:
            hdrs.update(headers)
        req = urllib.request.Request(self._url(path_tail, query), data=data, method=method, headers=hdrs)
        try:
            with self._open(req, timeout=timeout) as resp:
                body = resp.read()
                return resp.status, dict(resp.headers), body
        except urllib.error.HTTPError as exc:
            try:
                body = exc.read()
            except Exception:
                body = b""
            return exc.code, dict(exc.headers or {}), body
        except Exception as exc:
            return None, {}, json.dumps({"exception": type(exc).__name__, "message": str(exc)}).encode()

    def list_objects(self, prefix=""):
        cursor = None
        all_objs = {}
        pages = 0
        while True:
            query = {"prefix": prefix, "per_page": 1000}
            if cursor:
                query["cursor"] = cursor
            status, headers, body = self._request("GET", "/objects", query=query)
            if status != 200:
                raise PublishError(
                    "r2_list_failed",
                    "R2 object list request failed",
                    3,
                    {"http": status, "error_excerpt": body[:200].decode("utf-8", "replace")},
                )
            try:
                payload = json.loads(body.decode("utf-8"))
            except Exception as exc:
                raise PublishError("r2_list_invalid_json", f"invalid R2 object list JSON: {exc}", 3)
            if not isinstance(payload, dict) or payload.get("success") is not True:
                raise PublishError("r2_list_unsuccessful", "R2 object list returned success=false", 3,
                                   {"http": status, "errors": payload.get("errors")})
            result = payload.get("result")
            if isinstance(result, dict) and isinstance(result.get("objects"), list):
                result = result["objects"]
            if not isinstance(result, list):
                raise PublishError("r2_list_invalid_result", "R2 object list result is not a list", 3)
            for obj in result:
                if not isinstance(obj, dict) or not isinstance(obj.get("key"), str):
                    raise PublishError("r2_list_invalid_object", "R2 object list contains malformed object", 3)
                key = obj["key"]
                if key in all_objs:
                    raise PublishError("r2_list_duplicate_key", f"R2 object list duplicate key: {key}", 3)
                size = obj.get("size")
                if not isinstance(size, int) or isinstance(size, bool) or size < 0:
                    raise PublishError("r2_list_invalid_object", f"R2 object list invalid size for {key}", 3)
                all_objs[key] = {
                    "key": key,
                    "size": size,
                    "etag": obj.get("etag"),
                    "last_modified": obj.get("last_modified"),
                }
            pages += 1
            info = payload.get("result_info") if isinstance(payload.get("result_info"), dict) else {}
            truncated = bool(info.get("is_truncated"))
            cursor = info.get("cursor")
            if not truncated or not cursor:
                break
            if pages > 10000:
                raise PublishError("r2_list_page_limit", "R2 object list pagination exceeded safety limit", 3)
        return all_objs, pages

    def get_object_digest(self, key, timeout=None):
        encoded = urllib.parse.quote(key, safe="/")
        status, headers, body = self._request("GET", "/objects/" + encoded, timeout=timeout)
        if status != 200:
            return {"status": status, "bytes": None, "sha256": None, "error": body[:200].decode("utf-8", "replace")}
        h = hashlib.sha256()
        total = len(body)
        h.update(body)
        return {
            "status": 200,
            "bytes": total,
            "sha256": h.hexdigest(),
            "etag": headers.get("ETag") or headers.get("etag"),
            "content_type": headers.get("Content-Type") or headers.get("content-type"),
        }

    def put_object_bytes(self, key, data, content_type, timeout=None):
        encoded = urllib.parse.quote(key, safe="/")
        return self._request(
            "PUT",
            "/objects/" + encoded,
            data=data,
            headers={"Content-Type": content_type},
            timeout=timeout,
        )


def _parse_put_response(status, headers, body):
    etag = headers.get("ETag") or headers.get("etag")
    if not etag and body:
        try:
            j = json.loads(body.decode("utf-8"))
            r = j.get("result") if isinstance(j, dict) else None
            if isinstance(r, dict):
                etag = r.get("etag")
        except Exception:
            pass
    return etag


class AdaptiveRateLimiter:
    """Thread-safe global PUT start pacing with 429-triggered slowdown."""

    def __init__(self, base_interval=0.02, max_interval=1.0):
        self._lock = threading.Lock()
        self._base = max(0.0, float(base_interval))
        self._current = self._base
        self._max = max(self._base, float(max_interval))
        self._next_allowed = 0.0
        self._pause_until = 0.0
        self._penalties = 0
        self._successes = 0

    def wait_slot(self):
        while True:
            with self._lock:
                now = time.monotonic()
                slot = max(self._next_allowed, self._pause_until)
                if slot <= now:
                    self._next_allowed = now + self._current
                    return
                delay = slot - now
            time.sleep(min(delay, 0.25))

    def penalize(self, retry_after=None):
        with self._lock:
            self._penalties += 1
            ra = float(retry_after or 0.0)
            self._current = min(self._max, max(self._base * 2.0, self._current * 2.0, ra))
            self._pause_until = max(self._pause_until, time.monotonic() + min(ra, 30.0))

    def record_success(self):
        with self._lock:
            self._successes += 1
            if self._successes % 20 == 0 and self._current > self._base:
                self._current = max(self._base, self._current * 0.9)

    def snapshot(self):
        with self._lock:
            return {
                "base_put_interval_seconds": self._base,
                "current_put_interval_seconds": round(self._current, 6),
                "max_put_interval_seconds": self._max,
                "rate_limit_penalties": self._penalties,
                "successful_put_responses": self._successes,
            }


def _event(state, journal_path, obj):
    with state["io_lock"]:
        append_jsonl(journal_path, obj)


def _parse_put_response(status, headers, body):
    etag = headers.get("ETag") or headers.get("etag")
    if not etag and body:
        try:
            j = json.loads(body.decode("utf-8"))
            r = j.get("result") if isinstance(j, dict) else None
            if isinstance(r, dict):
                etag = r.get("etag")
        except Exception:
            pass
    return etag


def _network_upload_readback(entry, data, client, limiter, state_ctx, journal_path,
                             max_attempts, retry_base_delay):
    """One object: PUT with retry/ambiguity check, then real GET readback size+SHA."""
    key = entry["key"]
    attempts = 0
    ambiguous_recovered = False
    etag = None
    recovered_digest = None
    last_err = None
    while attempts < max_attempts:
        attempts += 1
        limiter.wait_slot()
        status, headers, body = client.put_object_bytes(key, data, entry["content_type"])
        if status is not None and 200 <= status < 300:
            etag = _parse_put_response(status, headers, body)
            limiter.record_success()
            _event(state_ctx, journal_path, {"event": "put_ok", "key": key, "attempt": attempts, "status": status})
            break
        retry_after = None
        if headers:
            ra = headers.get("Retry-After") or headers.get("retry-after")
            if isinstance(ra, str) and ra.strip().isdigit():
                retry_after = min(float(ra.strip()), 30.0)
        if status == 429:
            limiter.penalize(retry_after)
        if status in (400, 404, 409, 412, 413, 422):
            _event(state_ctx, journal_path, {"event": "put_rejected", "key": key, "attempt": attempts, "status": status})
            raise PublishError(
                "r2_put_rejected", f"R2 PUT rejected for {key}", 3,
                {"key": key, "http": status, "error_excerpt": body[:200].decode("utf-8", "replace")},
            )
        if status in (401, 403):
            _event(state_ctx, journal_path, {"event": "put_auth_error", "key": key, "attempt": attempts, "status": status})
            raise PublishError("r2_auth_error", "R2 authorization failed", 3, {"key": key, "http": status})
        transient = status is None or status in (408, 425, 429, 500, 502, 503, 504) or (
            isinstance(status, int) and status >= 500
        )
        if not transient:
            raise PublishError("r2_put_failed", f"R2 PUT failed for {key}", 3,
                               {"key": key, "http": status,
                                "error_excerpt": body[:160].decode("utf-8", "replace")})
        # Ambiguous/transient: verify actual remote state before any retry.
        remote = client.get_object_digest(key)
        if remote.get("status") == 200:
            if remote.get("bytes") == entry["bytes"] and remote.get("sha256") == entry["sha256"]:
                limiter.record_success()
                ambiguous_recovered = True
                recovered_digest = remote
                etag = remote.get("etag")
                _event(state_ctx, journal_path, {"event": "put_ambiguous_recovered", "key": key,
                                                 "attempt": attempts, "http": status})
                break
            _event(state_ctx, journal_path, {"event": "put_ambiguous_conflict", "key": key,
                                             "attempt": attempts, "http": status})
            raise PublishError("remote_conflict_during_retry",
                               f"remote object conflict detected for {key}; refusing overwrite", 3,
                               {"key": key, "http": status})
        if remote.get("status") == 404:
            last_err = {"http": status}
            _event(state_ctx, journal_path, {"event": "put_retry", "key": key, "attempt": attempts, "http": status})
            if attempts >= max_attempts:
                break
            delay = retry_after if retry_after is not None else min(10.0, retry_base_delay * (2 ** (attempts - 1)))
            if delay > 0:
                time.sleep(delay)
            continue
        _event(state_ctx, journal_path, {"event": "put_state_uncertain", "key": key,
                                         "attempt": attempts, "http": status,
                                         "verify_http": remote.get("status")})
        raise PublishError(
            "remote_state_uncertain",
            f"PUT outcome uncertain and remote state could not be confirmed for {key}; not retrying",
            3,
            {"key": key, "put_http": status, "verify_http": remote.get("status")},
        )
    else:
        pass
    if attempts >= max_attempts and last_err is not None and (etag is None and recovered_digest is None and status not in range(200, 300)):
        # loop exhausted without a successful PUT
        raise PublishError("r2_put_retries_exhausted", f"R2 PUT retries exhausted for {key}", 3,
                           {"key": key, "attempts": attempts, "last_error": last_err})
    if recovered_digest is not None:
        digest = recovered_digest
    else:
        # Real per-object GET readback: size + SHA-256 after PUT.
        digest = client.get_object_digest(key)
        if digest.get("status") != 200:
            raise PublishError("readback_read_failed", f"readback GET failed for {key}", 3,
                               {"key": key, "http": digest.get("status")})
        if digest.get("bytes") != entry["bytes"] or digest.get("sha256") != entry["sha256"]:
            _event(state_ctx, journal_path, {"event": "readback_mismatch", "key": key,
                                             "expected_bytes": entry["bytes"],
                                             "actual_bytes": digest.get("bytes")})
            raise PublishError(
                "readback_mismatch",
                f"readback size/SHA mismatch for {key}; refusing to activate roots",
                3,
                {"key": key, "expected_bytes": entry["bytes"], "actual_bytes": digest.get("bytes")},
            )
        _event(state_ctx, journal_path, {"event": "readback_ok", "key": key, "bytes": entry["bytes"]})
    return {
        "status": "uploaded",
        "upload_attempts": attempts,
        "remote_etag": etag,
        "readback_etag": digest.get("etag"),
        "readback_bytes": digest.get("bytes"),
        "readback_sha256": digest.get("sha256"),
        "ambiguous_recovered": ambiguous_recovered,
    }


def _record_upload_success(progress, entry, res):
    key = entry["key"]
    progress["objects"][key] = {
        "key": key,
        "bytes": entry["bytes"],
        "sha256": entry["sha256"],
        "activation": bool(entry["activation"]),
        "status": "uploaded",
        "upload_attempts": res["upload_attempts"],
        "remote_etag": res.get("remote_etag"),
        "readback_verified": True,
        "readback_bytes": res.get("readback_bytes"),
        "readback_sha256": res.get("readback_sha256"),
        "readback_etag": res.get("readback_etag"),
        "readback_at": now_utc(),
        "uploaded_at": now_utc(),
    }
    if res.get("ambiguous_recovered"):
        progress["objects"][key]["ambiguous_recovered"] = True


def _bounded_secondary_error(exc):
    if isinstance(exc, PublishError):
        details = exc.details if isinstance(exc.details, dict) else {}
        return {
            "code": exc.code,
            "operation": details.get("operation"),
            "error_type": details.get("error_type"),
            "errno": details.get("errno"),
            "winerror": details.get("winerror"),
        }
    return {
        "error_type": type(exc).__name__,
        "errno": getattr(exc, "errno", None),
        "winerror": getattr(exc, "winerror", None),
    }


def _attach_secondary_error(original, label, exc):
    """Preserve the original failure while recording bounded cleanup error classification."""
    if isinstance(original, PublishError):
        details = dict(original.details or {})
        secondary = dict(details.get("secondary_errors") or {})
        secondary[label] = _bounded_secondary_error(exc)
        details["secondary_errors"] = secondary
        original.details = details


def _run_upload_batch(entries, roots, client, limiter, state_ctx, progress, progress_path,
                      journal_path, workers, max_attempts, retry_base_delay, activation=False):
    if not entries:
        return
    workers = max(1, min(int(workers), 4))
    if workers == 1:
        for ent in entries:
            key = ent["key"]
            try:
                data = read_local_entry_bytes(ent, roots)
                res = _network_upload_readback(ent, data, client, limiter, state_ctx, journal_path,
                                               max_attempts, retry_base_delay)
            except Exception as exc:
                progress["objects"].setdefault(key, {
                    "key": key, "bytes": ent["bytes"], "sha256": ent["sha256"],
                    "activation": bool(activation),
                })
                progress["objects"][key]["status"] = "failed"
                progress["last_error_key"] = key
                try:
                    _save_progress(progress, progress_path)
                except Exception as save_exc:
                    _attach_secondary_error(exc, "progress_save", save_exc)
                try:
                    _event(state_ctx, journal_path, {
                        "event": "root_upload_failed" if activation else "upload_failed", "key": key,
                    })
                except Exception as event_exc:
                    _attach_secondary_error(exc, "journal_append", event_exc)
                raise
            _record_upload_success(progress, ent, res)
            _save_progress(progress, progress_path)
            _event(state_ctx, journal_path, {
                "event": "root_upload_verified" if activation else "upload_verified",
                "key": key, "attempts": res["upload_attempts"],
            })
        return

    first_error = None
    with ThreadPoolExecutor(max_workers=workers) as executor:
        pending = {}
        idx = 0
        while True:
            while first_error is None and idx < len(entries) and len(pending) < workers:
                ent = entries[idx]
                idx += 1
                try:
                    # Single D source queue: local disk read + SHA done on this thread, one item at a time,
                    # small bounded buffer (at most `workers` objects in flight).
                    data = read_local_entry_bytes(ent, roots)
                except Exception as exc:
                    first_error = exc
                    progress["objects"].setdefault(ent["key"], {
                        "key": ent["key"], "bytes": ent["bytes"], "sha256": ent["sha256"],
                        "activation": bool(activation),
                    })
                    progress["objects"][ent["key"]]["status"] = "failed"
                    progress["last_error_key"] = ent["key"]
                    try:
                        _save_progress(progress, progress_path)
                    except Exception as save_exc:
                        _attach_secondary_error(exc, "progress_save", save_exc)
                    break
                fut = executor.submit(
                    _network_upload_readback, ent, data, client, limiter, state_ctx, journal_path,
                    max_attempts, retry_base_delay,
                )
                pending[fut] = ent
            if first_error is not None:
                for fut in list(pending):
                    fut.cancel()
                if not pending:
                    break
                done, _ = wait(list(pending.keys()), return_when=FIRST_COMPLETED)
                for fut in done:
                    ent = pending.pop(fut, None)
                    if ent is None or fut.cancelled():
                        continue
                    try:
                        res = fut.result()
                    except Exception:
                        continue
                    _record_upload_success(progress, ent, res)
                    _save_progress(progress, progress_path)
                if not pending:
                    break
                continue
            if not pending:
                if idx >= len(entries):
                    break
                continue
            done, _ = wait(list(pending.keys()), return_when=FIRST_COMPLETED)
            for fut in done:
                ent = pending.pop(fut)
                try:
                    res = fut.result()
                except Exception as exc:
                    if first_error is None:
                        first_error = exc
                    key = ent["key"]
                    progress["objects"].setdefault(key, {
                        "key": key, "bytes": ent["bytes"], "sha256": ent["sha256"],
                        "activation": bool(activation),
                    })
                    progress["objects"][key]["status"] = "failed"
                    progress["last_error_key"] = key
                    try:
                        _save_progress(progress, progress_path)
                    except Exception as save_exc:
                        _attach_secondary_error(exc, "progress_save", save_exc)
                    try:
                        _event(state_ctx, journal_path, {
                            "event": "root_upload_failed" if activation else "upload_failed", "key": key,
                        })
                    except Exception as event_exc:
                        _attach_secondary_error(exc, "journal_append", event_exc)
                    continue
                _record_upload_success(progress, ent, res)
                _save_progress(progress, progress_path)
                _event(state_ctx, journal_path, {
                    "event": "root_upload_verified" if activation else "upload_verified",
                    "key": ent["key"], "attempts": res["upload_attempts"],
                })
        if first_error is not None:
            raise first_error


def execute_upload(plan, env_file, api_base, state_dir, min_put_interval=0.02,
                   max_attempts=5, retry_base_delay=0.5, readback_all=False, workers=1):
    if plan_digest_of(plan) != plan.get("plan_sha256"):
        raise PublishError("plan_digest_mismatch", "locked plan content no longer matches plan_sha256", 3)
    # Re-verify the compose plan file lock.
    cp = plan["compose_plan"]
    verify_compose_plan(cp["path"], cp["sha256"], plan["version"], cp.get("planDigest"))
    # Manifest file digest lock.
    m_path = Path(plan["manifest"]["path"])
    if not m_path.is_file() or sha256_file(m_path)[0] != plan["manifest"]["sha256"]:
        raise PublishError("manifest_changed", "release manifest changed after plan lock", 3)
    roots = normalize_source_roots(plan.get("source_roots") or plan.get("source_root"))
    acct, token = resolve_credentials(env_file)
    state_dir = Path(state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    journal = state_dir / "events.jsonl"
    receipt_path = state_dir / "upload-receipt.json"
    lock_path = state_dir / f"{plan['bucket']}.writer.lock"
    entries = plan["entries"]
    entries_by_key = {e["key"]: e for e in entries}
    data_entries = [e for e in entries if not e["activation"]]
    activation_entries = sorted([e for e in entries if e["activation"]], key=activation_sort_key)
    client = R2RestClient(api_base, acct, token, plan["bucket"])
    limiter = AdaptiveRateLimiter(min_put_interval)
    state = {"io_lock": threading.Lock()}
    workers = max(1, min(int(workers), 4))

    with FileLock(lock_path):
        progress, progress_path = _load_or_init_progress(plan, state_dir)
        progress["started_utc"] = progress.get("started_utc") or now_utc()
        append_jsonl(journal, {"event": "upload_start", "version": plan["version"],
                               "manifest_sha256": plan["manifest"]["sha256"],
                               "plan_sha256": plan["plan_sha256"], "bucket": plan["bucket"],
                               "workers": workers, "min_put_interval": min_put_interval})
        state["max_attempts"] = max_attempts
        state["retry_base_delay"] = retry_base_delay

        # 1) Full pre-write remote inventory + digest compare for every existing object.
        remote, pages = client.list_objects(prefix="")
        unexpected = sorted(k for k in remote if k not in entries_by_key)
        if unexpected:
            append_jsonl(journal, {"event": "unexpected_remote_objects", "count": len(unexpected),
                                   "sample_keys": unexpected[:10]})
            raise PublishError(
                "unexpected_remote_objects",
                "remote bucket contains objects not in the release manifest; refusing to write",
                3,
                {"count": len(unexpected), "sample_keys": unexpected[:10]},
            )
        verified_existing = {}
        for key in sorted(remote.keys()):
            ent = entries_by_key[key]
            meta = remote[key]
            if meta["size"] != ent["bytes"]:
                raise PublishError(
                    "existing_remote_conflict",
                    f"existing remote object size conflict for {key}; refusing overwrite",
                    3,
                    {"key": key, "expected_bytes": ent["bytes"], "actual_bytes": meta["size"]},
                )
            digest = client.get_object_digest(key)
            if digest.get("status") != 200:
                raise PublishError("existing_remote_read_failed", f"cannot read existing remote object {key}", 3,
                                   {"key": key, "http": digest.get("status")})
            if digest.get("bytes") != ent["bytes"] or digest.get("sha256") != ent["sha256"]:
                raise PublishError(
                    "existing_remote_digest_conflict",
                    f"existing remote object digest conflict for {key}; refusing overwrite",
                    3,
                    {"key": key, "expected_bytes": ent["bytes"], "actual_bytes": digest.get("bytes")},
                )
            verified_existing[key] = True
            progress["objects"][key] = {
                "key": key,
                "bytes": ent["bytes"],
                "sha256": ent["sha256"],
                "activation": ent["activation"],
                "status": "existing_verified",
                "readback_verified": True,
                "readback_sha256": digest.get("sha256"),
                "readback_bytes": digest.get("bytes"),
                "remote_etag": digest.get("etag"),
                "readback_etag": digest.get("etag"),
                "verified_at": now_utc(),
            }
            append_jsonl(journal, {"event": "existing_verified", "key": key, "bytes": ent["bytes"]})
        _save_progress(progress, progress_path)

        # 2) Upload data (non-activation) objects, bounded concurrent network overlap.
        data_to_upload = [e for e in data_entries if e["key"] not in verified_existing]
        _run_upload_batch(data_to_upload, roots, client, limiter, state, progress, progress_path,
                          journal, workers, max_attempts, retry_base_delay, activation=False)

        if readback_all:
            # Optional explicit full re-readback; not the default (avoids a redundant 20GB pass).
            for ent in data_entries:
                key = ent["key"]
                digest = client.get_object_digest(key)
                if digest.get("status") != 200:
                    raise PublishError("readback_read_failed", f"readback GET failed for {key}", 3,
                                       {"key": key, "http": digest.get("status")})
                if digest.get("bytes") != ent["bytes"] or digest.get("sha256") != ent["sha256"]:
                    raise PublishError("readback_mismatch", f"readback size/SHA mismatch for {key}", 3,
                                       {"key": key, "expected_bytes": ent["bytes"],
                                        "actual_bytes": digest.get("bytes")})
                st = progress["objects"].get(key) or {}
                st.update({"readback_verified": True, "readback_bytes": digest.get("bytes"),
                           "readback_sha256": digest.get("sha256"), "readback_etag": digest.get("etag"),
                           "readback_at": now_utc()})
                progress["objects"][key] = st
                _save_progress(progress, progress_path)

        not_verified = [e["key"] for e in data_entries
                        if not (progress["objects"].get(e["key"]) or {}).get("readback_verified")]
        if not_verified:
            raise PublishError("before_root_unverified_data", "data objects not readback-verified", 3,
                               {"keys": not_verified[:10]})

        # 3) Before-root check: fresh remote listing + activation-key conflict check.
        remote_before_root, pages2 = client.list_objects(prefix="")
        unexpected2 = sorted(k for k in remote_before_root if k not in entries_by_key)
        if unexpected2:
            raise PublishError(
                "before_root_unexpected_remote_objects",
                "unexpected remote objects appeared before root activation",
                3,
                {"count": len(unexpected2), "sample_keys": unexpected2[:10]},
            )
        missing_data = [e["key"] for e in data_entries if e["key"] not in remote_before_root]
        if missing_data:
            raise PublishError("before_root_missing_data", "data objects missing before root activation", 3,
                               {"missing_count": len(missing_data), "sample_keys": missing_data[:10]})
        bad_data_size = [e["key"] for e in data_entries
                         if remote_before_root[e["key"]]["size"] != e["bytes"]]
        if bad_data_size:
            raise PublishError("before_root_data_size_conflict", "data object size changed before root activation", 3,
                               {"keys": bad_data_size[:10]})
        existing_activation = {}
        for ent in activation_entries:
            key = ent["key"]
            if key not in remote_before_root:
                continue
            if remote_before_root[key]["size"] != ent["bytes"]:
                raise PublishError("root_conflict_existing", f"existing root object size conflict: {key}", 3,
                                   {"key": key, "expected_bytes": ent["bytes"],
                                    "actual_bytes": remote_before_root[key]["size"]})
            digest = client.get_object_digest(key)
            if digest.get("status") != 200 or digest.get("bytes") != ent["bytes"] or digest.get("sha256") != ent["sha256"]:
                raise PublishError(
                    "root_conflict_existing",
                    f"existing root object digest conflict: {key}; refusing overwrite",
                    3,
                    {"key": key, "expected_bytes": ent["bytes"], "actual_bytes": digest.get("bytes")},
                )
            existing_activation[key] = True
            progress["objects"][key] = {
                "key": key, "bytes": ent["bytes"], "sha256": ent["sha256"],
                "activation": True, "status": "existing_verified", "readback_verified": True,
                "readback_bytes": digest.get("bytes"), "readback_sha256": digest.get("sha256"),
                "remote_etag": digest.get("etag"), "readback_etag": digest.get("etag"),
                "verified_at": now_utc(),
            }
            append_jsonl(journal, {"event": "existing_root_verified", "key": key})
        progress["before_root_check"] = {
            "ok": True,
            "at": now_utc(),
            "remote_objects": len(remote_before_root),
            "remote_pages": pages2,
            "data_objects_present": len(data_entries),
            "existing_activation_keys": sorted(existing_activation.keys()),
            "data_bytes_sum": sum(e["bytes"] for e in data_entries),
            "data_readback_verified": len(data_entries),
        }
        _save_progress(progress, progress_path)
        append_jsonl(journal, {"event": "before_root_check_ok", "remote_objects": len(remote_before_root),
                               "existing_activation_count": len(existing_activation)})

        # 4) Activate root/index objects last, sequential deterministic order.
        activation_to_upload = [e for e in activation_entries if e["key"] not in existing_activation]
        _run_upload_batch(activation_to_upload, roots, client, limiter, state, progress, progress_path,
                          journal, 1, max_attempts, retry_base_delay, activation=True)
        activation_unverified = [e["key"] for e in activation_entries
                                 if not (progress["objects"].get(e["key"]) or {}).get("readback_verified")]
        if activation_unverified:
            raise PublishError("root_unverified_after_upload", "root objects not readback-verified", 3,
                               {"keys": activation_unverified[:10]})
        progress["root_activation_complete"] = True

        # 5) Final metadata inventory check (low I/O; no redundant full readback).
        remote_final, pages3 = client.list_objects(prefix="")
        unexpected3 = sorted(k for k in remote_final if k not in entries_by_key)
        if unexpected3:
            raise PublishError("final_unexpected_remote_objects", "unexpected remote objects after upload", 3,
                               {"count": len(unexpected3), "sample_keys": unexpected3[:10]})
        missing_final = [e["key"] for e in entries if e["key"] not in remote_final]
        if missing_final:
            raise PublishError("final_missing_objects", "release objects missing after upload", 3,
                               {"missing_count": len(missing_final), "sample_keys": missing_final[:10]})
        bad_final = [e["key"] for e in entries if remote_final[e["key"]]["size"] != e["bytes"]]
        if bad_final:
            raise PublishError("final_size_conflict", "remote object size mismatch after upload", 3,
                               {"keys": bad_final[:10]})
        unverified_final = [e["key"] for e in entries
                            if not (progress["objects"].get(e["key"]) or {}).get("readback_verified")]
        if unverified_final:
            raise PublishError("final_unverified_objects", "objects not readback-verified", 3,
                               {"keys": unverified_final[:10]})
        progress["complete"] = True
        progress["completed_utc"] = now_utc()
        progress["final_inventory"] = {
            "remote_objects": len(remote_final),
            "remote_bytes": sum(x["size"] for x in remote_final.values()),
            "pages_last": pages3,
            "manifest_objects": len(entries),
            "manifest_bytes": sum(e["bytes"] for e in entries),
        }
        _save_progress(progress, progress_path)

        uploaded_new = sum(1 for v in progress["objects"].values() if v.get("status") == "uploaded")
        existing_count = sum(1 for v in progress["objects"].values() if v.get("status") == "existing_verified")
        receipt = {
            "schema": SCHEMA_RECEIPT,
            "ok": True,
            "finished_utc": now_utc(),
            "bucket": plan["bucket"],
            "version": plan["version"],
            "plan_sha256": plan["plan_sha256"],
            "manifest": plan["manifest"],
            "source_roots": plan.get("source_roots"),
            "compose_plan": plan["compose_plan"],
            "totals": plan["totals"],
            "root_contract": plan["root_contract"],
            "pages_env_plan": plan["pages_env_plan"],
            "workers": workers,
            "rate_limit": limiter.snapshot(),
            "safety": {
                "rest_api_has_cas": False,
                "single_writer_lock": str(lock_path),
                "preflight_existing_objects_verified": len(verified_existing),
                "before_root_check": progress["before_root_check"],
                "activation_order": [e["key"] for e in activation_entries],
                "root_activation_complete": True,
                "small_source_buffer": "single sequential local read/hash; at most workers objects in flight",
            },
            "counts": {
                "uploaded_this_run": uploaded_new,
                "existing_verified_existing": existing_count,
                "manifest_objects": len(entries),
                "manifest_bytes": sum(e["bytes"] for e in entries),
                "max_object_bytes": plan["totals"]["max_object_bytes"],
                "rest_max_object_bytes": REST_MAX_OBJECT_BYTES,
            },
            "progress_path": str(progress_path),
            "events_path": str(journal),
            "writes_performed": {
                "r2_puts": uploaded_new,
                "r2_overwrites": 0,
                "deletes": 0,
                "pages_or_bindings": 0,
            },
        }
        atomic_write_json(receipt_path, receipt)
        append_jsonl(journal, {"event": "upload_complete", "uploaded": uploaded_new,
                               "existing_verified": existing_count, "objects": len(entries)})
        return receipt


def _load_runtime_release(plan, roots):
    """Reconstruct the locked release namespace (base manifest + pinned search + phase pins)."""
    if not plan.get("release"):
        entries = plan["entries"]
        return {
            "global_entries": entries,
            "global_entries_by_key": {e["key"]: e for e in entries},
            "required_data_entries": [e for e in entries if not e["activation"]],
            "activation_entries": [e for e in entries if e["activation"]],
            "phase_pins": {},
            "release_meta": None,
        }
    rel = plan["release"]
    m_path = Path(plan["manifest"]["path"])
    if not m_path.is_file() or sha256_file(m_path)[0] != plan["manifest"]["sha256"]:
        raise PublishError("manifest_changed", "release manifest changed after plan lock", 3)
    manifest, _ = strict_json_file(m_path, "release manifest")
    base_entries = _parse_manifest_entries(manifest, roots)
    apply_manifest_activation_order(manifest, base_entries)
    search_entries = []
    for idx, pin in enumerate(rel.get("searchPins") or []):
        search_entries.append(_make_optional_search_entry(pin["key"], pin, len(base_entries) + idx))
    global_entries = base_entries + search_entries
    by_key = {}
    for ent in global_entries:
        if ent["key"] in by_key:
            raise PublishError("runtime_release_duplicate_key", "duplicate key in locked release namespace", 3,
                               {"key": ent["key"]})
        by_key[ent["key"]] = ent
    phase_pins = {}
    for pin in rel.get("phasePins") or []:
        phase_pins[pin["key"]] = dict(pin)
    return {
        "global_entries": global_entries,
        "global_entries_by_key": by_key,
        "required_data_entries": [e for e in global_entries if not e["activation"]],
        "activation_entries": sorted([e for e in global_entries if e["activation"]], key=activation_sort_key),
        "phase_pins": phase_pins,
        "release_meta": rel,
    }


def _read_journal_claims(journal_path):
    claims = {}
    malformed = 0
    lines = 0
    verified_events = {"upload_verified", "root_upload_verified", "existing_verified", "existing_root_verified"}
    failed_events = {"upload_failed", "root_upload_failed", "put_rejected", "readback_mismatch"}
    journal_path = Path(journal_path)
    if not journal_path.is_file():
        return claims, {"lines": 0, "malformed_lines": 0, "verified_keys": 0}
    for line in journal_path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        lines += 1
        try:
            rec = json.loads(line)
        except Exception:
            malformed += 1
            continue
        if not isinstance(rec, dict):
            malformed += 1
            continue
        key = rec.get("key")
        ev = rec.get("event")
        if not isinstance(key, str):
            continue
        if ev in verified_events:
            rec_info = claims.setdefault(key, {"verified": False, "events": []})
            rec_info["events"].append(ev)
            rec_info["verified"] = True
        elif ev in failed_events:
            rec_info = claims.setdefault(key, {"verified": False, "events": []})
            rec_info["events"].append(ev)
            rec_info["verified"] = False
    return claims, {"lines": lines, "malformed_lines": malformed,
                    "verified_keys": sum(1 for v in claims.values() if v.get("verified"))}


def _last_journal_event(path, max_bytes=65536):
    """Return the last complete JSON object from a bounded JSONL tail."""
    path = Path(path)
    try:
        with path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            start = max(0, size - max(1, int(max_bytes)))
            fh.seek(start)
            data = fh.read()
    except OSError:
        return None
    if start > 0:
        newline = data.find(bytes([10]))
        data = data[newline + 1:] if newline >= 0 else b""
    for raw in reversed(data.splitlines()):
        raw = raw.strip()
        if not raw:
            continue
        try:
            rec = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            continue
        if isinstance(rec, dict):
            return rec
    return None


def _last_journal_event_summary(path, max_bytes=65536):
    """Return only ledger-safe classification fields for the last journal event."""
    rec = _last_journal_event(path, max_bytes=max_bytes)
    if not isinstance(rec, dict):
        return None
    event = rec.get("event")
    at = rec.get("at")
    summary = {"classification": "journal_event"}
    if isinstance(event, str) and event:
        summary["event"] = event[:80]
        if event == "prefill_start":
            summary["classification"] = "prefill_start"
    if isinstance(at, str) and at:
        summary["at"] = at[:64]
    return summary


def _prefill_startup_diagnostic(plan, entries, remote, progress, journal,
                                prior_last_event=None, journal_info=None):
    """Describe prefill startup facts before any expensive remote GET/upload.

    Uses the existing append-only events.jsonl journal shape. Output is
    ledger-safe classification/counts only: no local paths, lock paths,
    bucket values, raw object keys, or production config values. Prefill
    re-reads every selected existing object with a full remote GET SHA-256 on
    each start; local progress/journal claims and ETag are never skip proof.
    """
    selected_keys = [e["key"] for e in entries]
    selected_existing = [key for key in selected_keys if key in remote]
    selected_existing_bytes = sum(int((remote[key] or {}).get("size") or 0)
                                  for key in selected_existing)
    progress_objects = progress.get("objects") if isinstance(progress.get("objects"), dict) else {}
    local_claims = 0
    for value in progress_objects.values():
        if not isinstance(value, dict):
            continue
        if value.get("readback_verified") or value.get("status") in ("uploaded", "existing_verified"):
            local_claims += 1
    journal_info = journal_info if isinstance(journal_info, dict) else {}
    if prior_last_event is None:
        prior_last_event = _last_journal_event_summary(journal)
    elif isinstance(prior_last_event, dict):
        prior_last_event = {
            k: prior_last_event[k]
            for k in ("event", "at", "classification")
            if isinstance(prior_last_event.get(k), str)
        } or None
    return {
        "event": "prefill_startup_diagnostic",
        "classification": "local_state_startup",
        "lock_state": "held",
        "lock_scope": "writer_lock",
        "plan_state": "locked_pins_valid",
        "plan_sha256": plan.get("plan_sha256"),
        "manifest_sha256": (plan.get("manifest") or {}).get("sha256"),
        "version": plan.get("version"),
        "mode": plan.get("mode"),
        "batch_present": bool(plan.get("batch")),
        "selected_objects": len(entries),
        "selected_bytes": sum(int(e.get("bytes") or 0) for e in entries),
        "remote_allowlisted_objects": len(remote),
        "remote_selected_existing": len(selected_existing),
        "remote_selected_existing_bytes": selected_existing_bytes,
        "expected_reget_objects": len(selected_existing),
        "expected_reget_bytes": selected_existing_bytes,
        "local_progress_claims": local_claims,
        "journal_verified_claims_seen": int(journal_info.get("verified_keys") or 0),
        "resume_skip_allowed": False,
        "resume_skip_requirements": [
            "plan_sha256_matches_locked_plan",
            "manifest_and_compose_pins_match",
            "remote_object_bytes_match",
            "remote_full_get_sha256_match",
            "never_use_etag_as_proof",
        ],
        "resume_skip_reason": (
            "prefill startup re-reads every selected existing object via full "
            "remote GET SHA-256; local progress/journal claims and ETag never skip GET"
        ),
        "version_identity_proof": "remote_full_get_sha256_required",
        "etag_used_as_proof": False,
        "weak_etag_accepted_as_sha": False,
        "last_event": prior_last_event,
        "failure_terminal_codes": list(PREFILL_STARTUP_FAILURE_TERMINAL_CODES),
        "started_utc": now_utc(),
    }


def _verify_phase_pins_existing(client, phase_pins, remote):
    phase_result = {}
    for key in sorted(phase_pins):
        pin = phase_pins[key]
        info = {"key": key, "present": key in remote, "bytes_expected": pin["bytes"],
                "sha256_expected": pin["sha256"], "verified": False, "etag_used_as_proof": False}
        if key not in remote:
            phase_result[key] = info
            continue
        if remote[key]["size"] != pin["bytes"]:
            raise PublishError("phase_root_conflict", f"existing immutable phase key size conflict: {key}", 3,
                               {"key": key, "expected_bytes": pin["bytes"], "actual_bytes": remote[key]["size"]})
        digest = client.get_object_digest(key)
        if digest.get("status") != 200 or digest.get("bytes") != pin["bytes"] or digest.get("sha256") != pin["sha256"]:
            raise PublishError("phase_root_conflict", f"existing immutable phase key SHA conflict: {key}", 3,
                               {"key": key, "expected_bytes": pin["bytes"], "actual_bytes": digest.get("bytes"),
                                "etag_observed": digest.get("etag"), "etag_used_as_proof": False})
        info.update({"verified": True, "bytes": digest["bytes"], "sha256": digest["sha256"],
                     "etag_observed": digest.get("etag")})
        phase_result[key] = info
    return phase_result


def _prior_data_verify_clue_counts(journal_path, entries):
    """Count durable data_sha_verified clues from earlier activate attempts.

    Clues are never used to skip a remote GET: the current process must still
    real-GET-SHA every required data object. They are reported only so the
    cross-process re-read boundary is explicit and conservative.
    """
    by_key = {e["key"]: e for e in entries}
    clue_keys = set()
    events = 0
    path = Path(journal_path)
    if not path.is_file():
        return {"prior_clue_objects": 0, "prior_clue_bytes": 0, "prior_clue_events": 0}
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except Exception:
            continue
        if not isinstance(rec, dict) or rec.get("event") != "data_sha_verified":
            continue
        if rec.get("basis") != "remote_get_sha256" or rec.get("etag_used_as_proof") is not False:
            continue
        key = rec.get("key")
        ent = by_key.get(key)
        if ent is None or rec.get("bytes") != ent["bytes"] or rec.get("sha256") != ent["sha256"]:
            continue
        clue_keys.add(key)
        events += 1
    return {
        "prior_clue_objects": len(clue_keys),
        "prior_clue_bytes": sum(by_key[k]["bytes"] for k in clue_keys),
        "prior_clue_events": events,
    }


def _verify_one_required_data(entry, client, limiter, max_attempts, retry_base_delay):
    """Real remote GET SHA-256 for one required data object; ETag is never proof.

    Only transient transport/429/5xx outcomes are retried, with bounded attempts.
    Size/SHA/auth/permanent errors fail closed immediately.
    """
    key = entry["key"]
    attempts = 0
    last_status = None
    while attempts < max_attempts:
        attempts += 1
        limiter.wait_slot()
        digest = client.get_object_digest(key)
        status = digest.get("status")
        if status == 200:
            if digest.get("bytes") == entry["bytes"] and digest.get("sha256") == entry["sha256"]:
                limiter.record_success()
                return {
                    "key": key,
                    "bytes": digest.get("bytes"),
                    "sha256": digest.get("sha256"),
                    "etag": digest.get("etag"),
                    "attempts": attempts,
                }
            raise PublishError(
                "activate_data_digest_conflict",
                f"required data object SHA-256 conflict for {key}; ETag ignored", 3,
                {"key": key, "expected_bytes": entry["bytes"],
                 "actual_bytes": digest.get("bytes"),
                 "etag_observed": digest.get("etag"),
                 "etag_used_as_proof": False, "status": status},
            )
        if status == 429:
            limiter.penalize()
        if status in (401, 403):
            raise PublishError(
                "r2_auth_error", "R2 authorization failed", 3,
                {"key": key, "http": status, "etag_used_as_proof": False},
            )
        transient = status is None or status in (408, 425, 429, 500, 502, 503, 504) or (
            isinstance(status, int) and status >= 500
        )
        if not transient:
            raise PublishError(
                "activate_data_digest_conflict",
                f"required data object GET failed for {key}; treating object as unverified", 3,
                {"key": key, "expected_bytes": entry["bytes"],
                 "actual_bytes": digest.get("bytes"), "status": status,
                 "etag_used_as_proof": False,
                 "error_excerpt": (digest.get("error") or "")[:160]},
            )
        last_status = status
        if attempts >= max_attempts:
            break
        delay = min(10.0, retry_base_delay * (2 ** (attempts - 1)))
        if delay > 0:
            time.sleep(delay)
    raise PublishError(
        "activate_data_get_retries_exhausted",
        f"required data GET retries exhausted for {key}; object remains unverified", 3,
        {"key": key, "attempts": attempts, "last_status": last_status,
         "etag_used_as_proof": False},
    )


def _verify_required_data_bounded(entries, client, limiter, state_ctx, journal_path,
                                  workers, max_attempts, retry_base_delay, run_id,
                                  progress=None, progress_path=None,
                                  checkpoint_every=16, checkpoint_seconds=5.0):
    """Bounded 1..3-lane read-only GET-SHA verification of every required data object.

    Reuses the candidate's bounded ThreadPoolExecutor + AdaptiveRateLimiter shape.
    Each object is verified by a real remote GET in this process; durable clues
    from earlier attempts never replace that GET. Each verified object appends a
    durable clue event (etag_used_as_proof=false) as the audit/recovery boundary.
    When progress/progress_path are supplied, cumulative counts for the current
    run are checkpointed with bounded frequency (every N completions or T seconds)
    under the state io_lock. Only real GET completions from this process/run are
    counted; old journal events and ETags are never treated as progress.
    """
    workers = max(1, min(int(workers), 3))
    checkpoint_every = max(1, int(checkpoint_every))
    try:
        checkpoint_seconds = max(0.0, float(checkpoint_seconds))
    except (TypeError, ValueError):
        checkpoint_seconds = 0.0
    total = len(entries)
    verified = {}
    verified_bytes = 0
    first_error = None
    progress_checkpoints = 0
    last_checkpoint_count = 0
    last_checkpoint_mono = time.monotonic()
    if not entries:
        return {"objects": 0, "bytes": 0, "workers": workers, "run_id": run_id,
                "progress_checkpoints": 0}

    def _progress_block():
        if not isinstance(progress, dict):
            return None
        block = progress.get("data_verification_in_progress")
        if not isinstance(block, dict) or block.get("run_id") != run_id:
            return None
        return block

    def _write_checkpoint(force=False):
        nonlocal progress_checkpoints, last_checkpoint_count, last_checkpoint_mono
        block = _progress_block()
        if block is None or progress_path is None:
            return
        completed_now = len(verified)
        if completed_now == last_checkpoint_count:
            return
        elapsed = time.monotonic() - last_checkpoint_mono
        if not force and completed_now - last_checkpoint_count < checkpoint_every and \
                (checkpoint_seconds <= 0.0 or elapsed < checkpoint_seconds):
            return
        with state_ctx["io_lock"]:
            block["verified_objects"] = completed_now
            block["verified_bytes"] = verified_bytes
            block["last_verified_utc"] = now_utc()
            block["progress_run_id"] = run_id
            block["basis"] = "remote_get_sha256"
            block["etag_used_as_proof"] = False
            _save_progress(progress, progress_path)
        progress_checkpoints += 1
        last_checkpoint_count = completed_now
        last_checkpoint_mono = time.monotonic()

    def _record(ent, res):
        nonlocal verified_bytes
        key = ent["key"]
        if key in verified:
            return
        verified[key] = res
        verified_bytes += ent["bytes"]
        with state_ctx["io_lock"]:
            append_jsonl(journal_path, {
                "event": "data_sha_verified",
                "key": key, "bytes": ent["bytes"], "sha256": ent["sha256"],
                "observed_bytes": res["bytes"], "observed_sha256": res["sha256"],
                "attempts": res["attempts"], "basis": "remote_get_sha256",
                "etag_used_as_proof": False, "verify_workers": workers,
                "verify_run_id": run_id,
            })
        _write_checkpoint()

    with ThreadPoolExecutor(max_workers=workers) as executor:
        pending = {}
        idx = 0
        try:
            while True:
                while first_error is None and idx < total and len(pending) < workers:
                    ent = entries[idx]
                    idx += 1
                    fut = executor.submit(
                        _verify_one_required_data, ent, client, limiter,
                        max_attempts, retry_base_delay,
                    )
                    pending[fut] = ent
                if not pending:
                    if first_error is not None or idx >= total:
                        break
                    continue
                done, _ = wait(list(pending.keys()), return_when=FIRST_COMPLETED)
                for fut in done:
                    ent = pending.pop(fut)
                    if first_error is not None:
                        continue
                    try:
                        res = fut.result()
                    except KeyboardInterrupt:
                        for pf in list(pending):
                            pf.cancel()
                        raise
                    except Exception as exc:
                        first_error = exc
                        continue
                    _record(ent, res)
                if first_error is not None:
                    for pf in list(pending):
                        pf.cancel()
        except BaseException:
            _write_checkpoint(force=True)
            raise
        if first_error is not None:
            _write_checkpoint(force=True)
    if first_error is not None:
        raise first_error
    if len(verified) != total:
        missing = [e["key"] for e in entries if e["key"] not in verified]
        _write_checkpoint(force=True)
        raise PublishError(
            "activate_data_verify_incomplete",
            "required data verification did not cover every object", 3,
            {"expected": total, "verified": len(verified),
             "missing_count": len(missing), "sample_keys": missing[:10],
             "etag_used_as_proof": False},
        )
    _write_checkpoint(force=True)
    return {"objects": len(verified), "bytes": verified_bytes,
            "workers": workers, "run_id": run_id,
            "progress_checkpoints": progress_checkpoints}


def _map_prefill_existing_verify_error(exc, key):
    if isinstance(exc, PublishError) and exc.code == "activate_data_digest_conflict":
        details = dict(exc.details or {})
        status = details.get("status")
        if status == 200:
            return PublishError(
                "existing_remote_digest_conflict",
                f"existing remote object digest conflict for {key}; refusing overwrite (ETag ignored)",
                3,
                {"key": key, "expected_bytes": details.get("expected_bytes"),
                 "actual_bytes": details.get("actual_bytes"),
                 "etag_observed": details.get("etag_observed"),
                 "etag_used_as_proof": False, "status": status},
            )
        return PublishError(
            "existing_remote_read_failed",
            f"cannot read existing remote object {key}", 3,
            {"key": key, "http": status, "etag_used_as_proof": False},
        )
    if isinstance(exc, PublishError) and exc.code == "activate_data_get_retries_exhausted":
        details = dict(exc.details or {})
        return PublishError(
            "existing_remote_read_failed",
            f"cannot read existing remote object {key}", 3,
            {"key": key, "http": details.get("last_status"),
             "attempts": details.get("attempts"), "etag_used_as_proof": False},
        )
    return exc


def _verify_prefill_existing_bounded(items, client, limiter, state_ctx, journal_path,
                                      progress, progress_path, journal_claims, workers,
                                      max_attempts, retry_base_delay, run_id,
                                      checkpoint_every=16):
    """Bounded 1..3-lane real-GET-SHA re-verification for existing prefill entries.

    Reuses _verify_one_required_data from bounded activation. Only GETs are
    concurrent; progress/journal writes stay serialized on the caller thread in
    sorted-entry order. Prior clues are never used to skip a GET.
    """
    workers = max(1, min(int(workers), 3))
    checkpoint_every = max(1, int(checkpoint_every))
    verified = {}
    counts = {"selected_existing_sha_verified": 0, "recovered_from_journal": 0,
              "reconciled_without_local_claim": 0}
    stats = {"objects": 0, "bytes": 0, "workers": workers, "run_id": run_id,
             "progress_checkpoints": 0, "journal_events": 0,
             "cross_process_reuse": False, "etag_used_as_proof": False}
    total = len(items)
    if total == 0:
        return verified, counts, stats
    pending = []
    idx = 0
    completed = 0
    with ThreadPoolExecutor(max_workers=workers) as executor:
        while idx < total or pending:
            while idx < total and len(pending) < workers:
                ent = items[idx]
                idx += 1
                fut = executor.submit(
                    _verify_one_required_data, ent, client, limiter,
                    max_attempts, retry_base_delay,
                )
                pending.append((ent, fut))
            ent, fut = pending.pop(0)
            try:
                res = fut.result()
            except KeyboardInterrupt:
                for _, pf in pending:
                    pf.cancel()
                if completed:
                    with state_ctx["io_lock"]:
                        _save_progress(progress, progress_path)
                        stats["progress_checkpoints"] += 1
                raise
            except Exception as exc:
                for _, pf in pending:
                    pf.cancel()
                err = _map_prefill_existing_verify_error(exc, ent["key"])
                with state_ctx["io_lock"]:
                    if isinstance(err, PublishError) and err.code == "existing_remote_digest_conflict":
                        append_jsonl(journal_path, {
                            "event": "existing_remote_digest_conflict", "key": ent["key"],
                            "expected_bytes": ent["bytes"],
                            "actual_bytes": err.details.get("actual_bytes"),
                            "etag_observed": err.details.get("etag_observed"),
                            "etag_used_as_proof": False,
                        })
                    else:
                        append_jsonl(journal_path, {
                            "event": "existing_remote_read_failed", "key": ent["key"],
                            "http": (err.details or {}).get("http") if isinstance(err, PublishError) else None,
                            "etag_used_as_proof": False,
                        })
                    if completed:
                        _save_progress(progress, progress_path)
                        stats["progress_checkpoints"] += 1
                if isinstance(err, PublishError):
                    raise err from exc
                raise
            key = ent["key"]
            verified[key] = True
            stats["objects"] += 1
            stats["bytes"] += ent["bytes"]
            prior = (progress.get("objects") or {}).get(key) or {}
            journal_claim = bool(journal_claims.get(key, {}).get("verified"))
            prior_claim = bool(prior.get("readback_verified")) or \
                prior.get("status") in ("uploaded", "existing_verified")
            if journal_claim and not prior_claim:
                counts["recovered_from_journal"] += 1
            elif not prior_claim:
                counts["reconciled_without_local_claim"] += 1
            counts["selected_existing_sha_verified"] += 1
            with state_ctx["io_lock"]:
                progress.setdefault("objects", {})[key] = {
                    "key": key, "bytes": ent["bytes"], "sha256": ent["sha256"],
                    "activation": False, "status": "existing_verified",
                    "readback_verified": True,
                    "readback_bytes": res["bytes"], "readback_sha256": res["sha256"],
                    "remote_etag": res.get("etag"), "readback_etag": res.get("etag"),
                    "verified_at": now_utc(), "verification_basis": "remote_get_sha256",
                    "etag_used_as_proof": False,
                    "reconciled_from_journal": journal_claim,
                    "reconciled_from_local_state": prior_claim,
                    "existing_verify_run_id": run_id,
                    "existing_verify_workers": workers,
                }
                append_jsonl(journal_path, {
                    "event": "reconcile_existing_sha_verified", "key": key,
                    "bytes": ent["bytes"], "journal_claim": journal_claim,
                    "local_claim": prior_claim, "etag_used_as_proof": False,
                    "verify_run_id": run_id, "verify_workers": workers,
                })
                stats["journal_events"] += 1
                completed += 1
                if completed % checkpoint_every == 0:
                    _save_progress(progress, progress_path)
                    stats["progress_checkpoints"] += 1
    with state_ctx["io_lock"]:
        if completed:
            _save_progress(progress, progress_path)
            stats["progress_checkpoints"] += 1
    if len(verified) != total:
        missing = [e["key"] for e in items if e["key"] not in verified]
        raise PublishError(
            "prefill_existing_verify_incomplete",
            "existing prefill verification did not cover every object", 3,
            {"expected": total, "verified": len(verified),
             "missing_count": len(missing), "sample_keys": missing[:10],
             "etag_used_as_proof": False},
        )
    return verified, counts, stats


def _write_completion_marker(path, plan, receipt_path, receipt):
    receipt_path = Path(receipt_path)
    receipt_bytes = receipt_path.read_bytes()
    marker = {
        "schema": SCHEMA_COMPLETION,
        "ok": True,
        "complete": True,
        "mode": plan.get("mode"),
        "version": plan["version"],
        "bucket": plan["bucket"],
        "plan_sha256": plan["plan_sha256"],
        "manifest_sha256": plan["manifest"]["sha256"],
        "batch": plan.get("batch"),
        "receipt_path": str(receipt_path),
        "receipt_sha256": sha256_bytes(receipt_bytes),
        "completed_utc": receipt.get("finished_utc") or now_utc(),
        "counts": receipt.get("counts"),
        "roots_written": receipt.get("safety", {}).get("roots_written", receipt.get("roots_written", 0)),
    }
    atomic_write_json(path, marker)
    return marker


def execute_prefill(plan, env_file, api_base, state_dir, min_put_interval=0.02,
                    max_attempts=5, retry_base_delay=0.5, workers=1, lock_path=None,
                    get_workers=1):
    get_workers = int(get_workers)
    if get_workers < 1 or get_workers > 3:
        raise PublishError("verify_workers_invalid", "--get-workers must be between 1 and 3", 2)
    if plan.get("mode") != "prefill" or not plan.get("release"):
        raise PublishError("prefill_plan_required", "prefill requires a locked prefill plan with --allowlist", 2)
    if plan_digest_of(plan) != plan.get("plan_sha256"):
        raise PublishError("plan_digest_mismatch", "locked plan content no longer matches plan_sha256", 3)
    cp = plan["compose_plan"]
    verify_compose_plan(cp["path"], cp["sha256"], plan["version"], cp.get("planDigest"))
    m_path = Path(plan["manifest"]["path"])
    if not m_path.is_file() or sha256_file(m_path)[0] != plan["manifest"]["sha256"]:
        raise PublishError("manifest_changed", "release manifest changed after plan lock", 3)
    roots = normalize_source_roots(plan.get("source_roots") or plan.get("source_root"))
    runtime = _load_runtime_release(plan, roots)
    entries = [dict(e) for e in plan["entries"]]
    if not entries:
        raise PublishError("prefill_entries_empty", "prefill plan contains no entries", 2)
    if any(e.get("activation") for e in entries):
        raise PublishError("prefill_activation_forbidden", "prefill plan may not contain activation roots", 3)
    entries_by_key = {e["key"]: e for e in entries}
    for e in entries:
        ref = runtime["global_entries_by_key"].get(e["key"])
        if ref is None or ref["bytes"] != e["bytes"] or ref["sha256"] != e["sha256"]:
            raise PublishError("plan_entry_mismatch", f"prefill entry differs from locked release namespace: {e['key']}", 3,
                               {"key": e["key"]})
        if ref.get("activation"):
            raise PublishError("prefill_activation_forbidden", f"prefill entry is an activation root: {e['key']}", 3,
                               {"key": e["key"]})
    acct, token = resolve_credentials(env_file)
    state_dir = Path(state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    journal = state_dir / "events.jsonl"
    receipt_path = state_dir / "prefill-receipt.json"
    completion_path = state_dir / "completion.json"
    lock_file = Path(lock_path) if lock_path else state_dir / f"{plan['bucket']}.writer.lock"
    client = R2RestClient(api_base, acct, token, plan["bucket"])
    limiter = AdaptiveRateLimiter(min_put_interval)
    state = {"io_lock": threading.Lock()}
    workers = max(1, min(int(workers), 4))

    with FileLock(lock_file):
        progress, progress_path = _load_or_init_progress(plan, state_dir)
        progress["started_utc"] = progress.get("started_utc") or now_utc()
        progress["mode"] = "prefill"
        progress["batch"] = plan.get("batch")
        prior_last_event = _last_journal_event_summary(journal)
        journal_claims, journal_info = _read_journal_claims(journal)
        append_jsonl(journal, {"event": "prefill_start", "version": plan["version"], "mode": "prefill",
                               "batch": plan.get("batch"), "manifest_sha256": plan["manifest"]["sha256"],
                               "plan_sha256": plan["plan_sha256"], "bucket": plan["bucket"],
                               "workers": workers, "get_workers": get_workers,
                               "min_put_interval": min_put_interval,
                               "journal_claims_seen": journal_info["verified_keys"]})
        remote, pages = client.list_objects(prefix="")
        allowed_keys = set(runtime["global_entries_by_key"].keys()) | set(runtime["phase_pins"].keys())
        unexpected = sorted(k for k in remote if k not in allowed_keys)
        if unexpected:
            append_jsonl(journal, {"event": "unexpected_remote_objects", "count": len(unexpected),
                                   "sample_keys": unexpected[:10]})
            raise PublishError("unexpected_remote_objects",
                               "remote bucket contains objects outside the locked national allowlist; refusing to write",
                               3, {"count": len(unexpected), "sample_keys": unexpected[:10]})
        # Existing activation roots must never precede prefill data.
        present_roots = sorted(e["key"] for e in runtime["activation_entries"] if e["key"] in remote)
        if present_roots:
            raise PublishError("activation_root_present_during_prefill",
                               "national activation roots already exist before/while prefilling data",
                               3, {"keys": present_roots[:10]})
        # Metadata size check for every remote allowlisted release object.
        for key, meta in remote.items():
            ref = runtime["global_entries_by_key"].get(key)
            if ref is not None and meta["size"] != ref["bytes"]:
                raise PublishError("existing_remote_size_conflict",
                                   f"existing remote object size conflict for {key}; refusing overwrite", 3,
                                   {"key": key, "expected_bytes": ref["bytes"], "actual_bytes": meta["size"]})
        phase_result = _verify_phase_pins_existing(client, runtime["phase_pins"], remote)
        append_jsonl(journal, _prefill_startup_diagnostic(
            plan, entries, remote, progress, journal,
            prior_last_event=prior_last_event, journal_info=journal_info))
        # Reconcile selected batch existing objects against remote full GET SHA-256 (never ETag).
        verified_existing = {}
        reconciled = {
            "journal": journal_info,
            "progress_entries_before": len(progress.get("objects") or {}),
            "selected_existing_sha_verified": 0,
            "recovered_from_journal": 0,
            "reconciled_without_local_claim": 0,
            "requeued_missing_remote": 0,
            "journal_claims_missing_remote": 0,
            "etag_used_as_proof": False,
        }
        outside_count = 0
        outside_bytes = 0
        for key, meta in remote.items():
            ref = runtime["global_entries_by_key"].get(key)
            if ref is not None and key not in entries_by_key:
                outside_count += 1
                outside_bytes += meta["size"]
        sorted_entries = sorted(entries, key=lambda e: e["key"])
        requeued_any = False
        for ent in sorted_entries:
            key = ent["key"]
            if key in remote:
                continue
            prior = progress["objects"].get(key) if isinstance(progress.get("objects"), dict) else None
            prior_claims = bool((prior or {}).get("readback_verified")) or \
                (prior or {}).get("status") in ("uploaded", "existing_verified")
            journal_claim = bool(journal_claims.get(key, {}).get("verified"))
            if prior_claims or journal_claim:
                reconciled["requeued_missing_remote"] += 1
                if journal_claim:
                    reconciled["journal_claims_missing_remote"] += 1
                progress.setdefault("objects", {})[key] = {
                    "key": key, "bytes": ent["bytes"], "sha256": ent["sha256"],
                    "activation": False, "status": "reconcile_missing_requeue",
                    "readback_verified": False,
                    "reconcile_note": "claimed by local log/progress but absent remotely; requeued for upload",
                }
                append_jsonl(journal, {"event": "reconcile_missing_requeue", "key": key,
                                       "journal_claim": journal_claim, "local_claim": prior_claims})
                requeued_any = True
        if requeued_any:
            _save_progress(progress, progress_path)
        existing_items = [ent for ent in sorted_entries if ent["key"] in remote]
        existing_run_id = f"{now_utc()}-{os.getpid()}-{time.time_ns()}"
        progress["existing_verification_in_progress"] = {
            "run_id": existing_run_id,
            "objects": len(existing_items),
            "bytes": sum(e["bytes"] for e in existing_items),
            "workers": get_workers,
            "min_get_interval_seconds": min_put_interval,
            "basis": "remote_get_sha256",
            "etag_used_as_proof": False,
            "cross_process_reuse": False,
            "started_utc": now_utc(),
        }
        _save_progress(progress, progress_path)
        verified_existing, existing_counts, existing_stats = _verify_prefill_existing_bounded(
            existing_items, client, limiter, state, journal, progress, progress_path,
            journal_claims, get_workers, max_attempts, retry_base_delay, existing_run_id,
        )
        reconciled.update(existing_counts)
        reconciled["existing_get_workers"] = get_workers
        reconciled["existing_get_run_id"] = existing_run_id
        reconciled["existing_cross_process_reuse"] = False
        reconciled["existing_prior_clues_used_to_skip"] = 0
        reconciled["existing_verify_progress_checkpoints"] = existing_stats["progress_checkpoints"]
        progress.pop("existing_verification_in_progress", None)
        progress["existing_verification"] = existing_stats
        reconciled["remote_allowed_existing_outside_batch"] = {"count": outside_count, "bytes": outside_bytes}

        upload_list = [e for e in entries if e["key"] not in verified_existing]
        _run_upload_batch(upload_list, roots, client, limiter, state, progress, progress_path,
                          journal, workers, max_attempts, retry_base_delay, activation=False)

        # Every selected object must be SHA-256 verified against the remote this run.
        unverified = []
        for ent in entries:
            rec = (progress.get("objects") or {}).get(ent["key"]) or {}
            if not rec.get("readback_verified") or rec.get("readback_bytes") != ent["bytes"] \
                    or rec.get("readback_sha256") != ent["sha256"] or rec.get("etag_used_as_proof"):
                unverified.append(ent["key"])
        if unverified:
            raise PublishError("prefill_unverified_entries", "prefill batch has unverified objects", 3,
                               {"keys": unverified[:10]})
        # Final inventory metadata check: still no unexpected keys, no roots, all selected present/size ok.
        remote_final, pages_final = client.list_objects(prefix="")
        unexpected_final = sorted(k for k in remote_final if k not in allowed_keys)
        if unexpected_final:
            raise PublishError("final_unexpected_remote_objects", "unexpected remote objects appeared during prefill", 3,
                               {"count": len(unexpected_final), "sample_keys": unexpected_final[:10]})
        present_roots_final = sorted(e["key"] for e in runtime["activation_entries"] if e["key"] in remote_final)
        if present_roots_final:
            raise PublishError("activation_root_present_during_prefill",
                               "activation roots appeared during prefill", 3, {"keys": present_roots_final[:10]})
        missing_selected = [e["key"] for e in entries if e["key"] not in remote_final]
        if missing_selected:
            raise PublishError("prefill_missing_objects", "prefill objects missing after upload", 3,
                               {"keys": missing_selected[:10]})
        bad_selected = [e["key"] for e in entries if remote_final[e["key"]]["size"] != e["bytes"]]
        if bad_selected:
            raise PublishError("prefill_size_conflict", "prefill objects changed size after upload", 3,
                               {"keys": bad_selected[:10]})
        uploaded_count = len(upload_list)
        existing_count = len(verified_existing)
        progress["counts"] = progress.get("counts") or {}
        progress["reconciliation"] = reconciled
        progress["phase_root"] = phase_result
        progress["complete"] = True
        progress["completed_utc"] = now_utc()
        progress["final_inventory"] = {"remote_objects": len(remote_final),
                                       "remote_bytes": sum(x["size"] for x in remote_final.values()),
                                       "selected_objects": len(entries),
                                       "selected_bytes": sum(e["bytes"] for e in entries)}
        _save_progress(progress, progress_path)
        receipt = {
            "schema": SCHEMA_PREFILL_RECEIPT,
            "ok": True,
            "finished_utc": now_utc(),
            "mode": "prefill",
            "bucket": plan["bucket"],
            "version": plan["version"],
            "plan_sha256": plan["plan_sha256"],
            "manifest": plan["manifest"],
            "source_roots": plan.get("source_roots"),
            "compose_plan": plan["compose_plan"],
            "release": plan.get("release"),
            "batch": plan.get("batch"),
            "counts": {
                "selected_objects": len(entries),
                "selected_bytes": sum(e["bytes"] for e in entries),
                "uploaded_this_run": uploaded_count,
                "uploaded_bytes_this_run": sum(e["bytes"] for e in upload_list),
                "existing_verified": existing_count,
                "existing_verified_bytes": sum(e["bytes"] for e in entries if e["key"] in verified_existing),
                "remote_allowed_existing_outside_batch": outside_count,
                "remote_allowed_existing_outside_batch_bytes": outside_bytes,
                "activation_roots_written": 0,
                "workers": workers,
                "get_workers": get_workers,
            },
            "reconciliation": reconciled,
            "phase_root": phase_result,
            "verification": {
                "local_sha256_before_upload": True,
                "uploaded_readback_get_sha256": True,
                "existing_remote_get_sha256": True,
                "existing_remote_get_workers": get_workers,
                "existing_remote_cross_process_reuse": False,
                "existing_remote_prior_clues_used_to_skip": 0,
                "existing_remote_verify_run_id": existing_run_id,
                "etag_used_as_proof": False,
                "weak_etag_accepted_as_sha": False,
                "search_content_validated_for_plan_selected_search": True,
            },
            "safety": {
                "single_writer_lock": str(lock_file),
                "roots_written": 0,
                "catalog_manifest_written": False,
                "activation_roots_present_during_prefill": False,
                "all_selected_sha_verified": True,
                "existing_get_bound": "bounded 1..3 read-only GET workers; real remote GET SHA per existing object; prior clues never skip GET",
                "small_source_buffer": "single sequential local read/hash; bounded workers 1..4; SHA/readback not lowered",
            },
            "paths": {"progress": str(progress_path), "events": str(journal),
                      "receipt": str(receipt_path), "completion": str(completion_path),
                      "batch_list": str(state_dir / "batch-list.json")},
        }
        atomic_write_json(receipt_path, receipt)
        marker = _write_completion_marker(completion_path, plan, receipt_path, receipt)
        append_jsonl(journal, {"event": "prefill_complete", "uploaded": uploaded_count,
                               "existing_verified": existing_count, "roots_written": 0,
                               "completion_receipt_sha256": marker["receipt_sha256"]})
        return receipt


def execute_activate(plan, env_file, api_base, state_dir, min_put_interval=0.02,
                     max_attempts=5, retry_base_delay=0.5, lock_path=None,
                     get_workers=3):
    get_workers = int(get_workers)
    if get_workers < 1 or get_workers > 3:
        raise PublishError("verify_workers_invalid", "--get-workers must be between 1 and 3", 2)
    if plan.get("mode") != "activate" or not plan.get("release"):
        raise PublishError("activate_plan_required", "activate requires a locked activate plan with --allowlist", 2)
    if plan_digest_of(plan) != plan.get("plan_sha256"):
        raise PublishError("plan_digest_mismatch", "locked plan content no longer matches plan_sha256", 3)
    cp = plan["compose_plan"]
    verify_compose_plan(cp["path"], cp["sha256"], plan["version"], cp.get("planDigest"))
    m_path = Path(plan["manifest"]["path"])
    if not m_path.is_file() or sha256_file(m_path)[0] != plan["manifest"]["sha256"]:
        raise PublishError("manifest_changed", "release manifest changed after plan lock", 3)
    roots = normalize_source_roots(plan.get("source_roots") or plan.get("source_root"))
    runtime = _load_runtime_release(plan, roots)
    activation_entries = sorted([dict(e) for e in plan["entries"]], key=activation_sort_key)
    if not activation_entries or any(not e.get("activation") for e in activation_entries):
        raise PublishError("activate_entries_invalid", "activate plan entries must be activation roots only", 2)
    if activation_entries[-1]["key"] != "manifest.json":
        raise PublishError("catalog_manifest_not_last", "catalog manifest.json must be the final activation root", 3)
    for e in activation_entries:
        ref = runtime["global_entries_by_key"].get(e["key"])
        if ref is None or ref["bytes"] != e["bytes"] or ref["sha256"] != e["sha256"] or not ref["activation"]:
            raise PublishError("activate_entry_mismatch", f"activation entry differs from locked release: {e['key']}", 3,
                               {"key": e["key"]})
    required_data = runtime["required_data_entries"]
    search_entries = [e for e in required_data if entry_class_of(e) == "search"]
    expected_search_keys = [f"packages/{y}/search.json" for y in expected_national_years()]
    if sorted(e["key"] for e in search_entries) != sorted(expected_search_keys):
        raise PublishError("activation_search_incomplete",
                           "activation requires all 78 pinned thin-search data objects", 3,
                           {"present": len(search_entries), "expected": len(expected_search_keys)})
    acct, token = resolve_credentials(env_file)
    state_dir = Path(state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    journal = state_dir / "events.jsonl"
    receipt_path = state_dir / "activate-receipt.json"
    completion_path = state_dir / "completion.json"
    lock_file = Path(lock_path) if lock_path else state_dir / f"{plan['bucket']}.writer.lock"
    client = R2RestClient(api_base, acct, token, plan["bucket"])
    limiter = AdaptiveRateLimiter(min_put_interval)
    state = {"io_lock": threading.Lock()}

    with FileLock(lock_file):
        progress, progress_path = _load_or_init_progress(plan, state_dir)
        progress["started_utc"] = progress.get("started_utc") or now_utc()
        progress["mode"] = "activate"
        append_jsonl(journal, {"event": "activate_start", "version": plan["version"],
                               "manifest_sha256": plan["manifest"]["sha256"],
                               "plan_sha256": plan["plan_sha256"], "bucket": plan["bucket"],
                               "required_data_objects": len(required_data),
                               "required_data_bytes": sum(e["bytes"] for e in required_data)})
        remote, pages = client.list_objects(prefix="")
        allowed_keys = set(runtime["global_entries_by_key"].keys()) | set(runtime["phase_pins"].keys())
        unexpected = sorted(k for k in remote if k not in allowed_keys)
        if unexpected:
            raise PublishError("unexpected_remote_objects",
                               "remote bucket contains objects outside the locked national allowlist; refusing activation",
                               3, {"count": len(unexpected), "sample_keys": unexpected[:10]})
        phase_result = _verify_phase_pins_existing(client, runtime["phase_pins"], remote)
        # All 78 thin search + all base data objects must be present and size-exact before reading SHA.
        missing_data = [e["key"] for e in required_data if e["key"] not in remote]
        if missing_data:
            raise PublishError("activate_missing_data", "activation requires every data object present", 3,
                               {"missing_count": len(missing_data), "sample_keys": missing_data[:10]})
        bad_data_size = [e["key"] for e in required_data if remote[e["key"]]["size"] != e["bytes"]]
        if bad_data_size:
            raise PublishError("activate_data_size_conflict", "required data object size conflict", 3,
                               {"keys": bad_data_size[:10]})
        # Bounded read-only GET-SHA verification of every required data object
        # (all base data + all 78 search + probes + pre-staged 1999; no data PUTs).
        verify_run_id = f"{now_utc()}-{os.getpid()}-{time.time_ns()}"
        prior_clues = _prior_data_verify_clue_counts(journal, required_data)
        progress["data_verification_in_progress"] = {
            "run_id": verify_run_id,
            "objects": len(required_data),
            "bytes": sum(e["bytes"] for e in required_data),
            "verified_objects": 0,
            "verified_bytes": 0,
            "last_verified_utc": None,
            "workers": get_workers,
            "min_get_interval_seconds": min_put_interval,
            "basis": "remote_get_sha256",
            "etag_used_as_proof": False,
            "cross_process_reuse": False,
            "prior_clues_used_to_skip": 0,
            **prior_clues,
            "started_utc": now_utc(),
        }
        _save_progress(progress, progress_path)
        append_jsonl(journal, {
            "event": "data_verify_start", "run_id": verify_run_id,
            "required_data_objects": len(required_data),
            "required_data_bytes": sum(e["bytes"] for e in required_data),
            "get_workers": get_workers, "min_get_interval": min_put_interval,
            "prior_clue_objects": prior_clues["prior_clue_objects"],
            "prior_clues_used_to_skip": 0,
            "cross_process_reuse": False,
            "etag_used_as_proof": False,
        })
        verify_result = _verify_required_data_bounded(
            required_data, client, limiter, state, journal,
            get_workers, max_attempts, retry_base_delay, verify_run_id,
            progress=progress, progress_path=progress_path,
        )
        data_bytes_verified = verify_result["bytes"]
        progress["data_verification"] = {
            "objects": verify_result["objects"], "bytes": data_bytes_verified,
            "basis": "remote_get_sha256", "etag_used_as_proof": False,
            "verify_workers": verify_result["workers"],
            "verify_min_interval_seconds": min_put_interval,
            "verify_run_id": verify_run_id,
            "cross_process_reuse": False,
            "prior_clue_objects": prior_clues["prior_clue_objects"],
            "prior_clue_bytes": prior_clues["prior_clue_bytes"],
            "prior_clues_used_to_skip": 0,
        }
        progress.pop("data_verification_in_progress", None)
        append_jsonl(journal, {
            "event": "data_verify_complete", "run_id": verify_run_id,
            "objects": verify_result["objects"], "bytes": data_bytes_verified,
            "verify_workers": verify_result["workers"],
            "cross_process_reuse": False,
            "prior_clues_used_to_skip": 0,
            "basis": "remote_get_sha256", "etag_used_as_proof": False,
        })
        # Existing activation roots: full SHA compare, skip only exact matches; conflicts abort.
        existing_activation = {}
        for ent in activation_entries:
            key = ent["key"]
            if key not in remote:
                continue
            if remote[key]["size"] != ent["bytes"]:
                raise PublishError("root_conflict_existing", f"existing root size conflict: {key}", 3,
                                   {"key": key, "expected_bytes": ent["bytes"], "actual_bytes": remote[key]["size"]})
            digest = client.get_object_digest(key)
            if digest.get("status") != 200 or digest.get("bytes") != ent["bytes"] \
                    or digest.get("sha256") != ent["sha256"]:
                raise PublishError("root_conflict_existing",
                                   f"existing root digest conflict: {key}; refusing overwrite (ETag ignored)", 3,
                                   {"key": key, "expected_bytes": ent["bytes"], "actual_bytes": digest.get("bytes"),
                                    "etag_observed": digest.get("etag"), "etag_used_as_proof": False})
            existing_activation[key] = True
            progress.setdefault("objects", {})[key] = {
                "key": key, "bytes": ent["bytes"], "sha256": ent["sha256"],
                "activation": True, "status": "existing_verified", "readback_verified": True,
                "readback_bytes": digest.get("bytes"), "readback_sha256": digest.get("sha256"),
                "remote_etag": digest.get("etag"), "readback_etag": digest.get("etag"),
                "verified_at": now_utc(), "verification_basis": "remote_get_sha256",
                "etag_used_as_proof": False,
            }
            append_jsonl(journal, {"event": "existing_root_verified", "key": key,
                                   "etag_used_as_proof": False})
        # Fresh metadata inventory immediately before root activation.
        remote_before_root, pages_before = client.list_objects(prefix="")
        unexpected_before = sorted(k for k in remote_before_root if k not in allowed_keys)
        if unexpected_before:
            raise PublishError("before_root_unexpected_remote_objects",
                               "unexpected remote objects appeared before root activation", 3,
                               {"count": len(unexpected_before), "sample_keys": unexpected_before[:10]})
        missing_before = [e["key"] for e in required_data if e["key"] not in remote_before_root]
        if missing_before:
            raise PublishError("before_root_missing_data", "data objects missing before root activation", 3,
                               {"missing_count": len(missing_before), "sample_keys": missing_before[:10]})
        bad_before = [e["key"] for e in required_data if remote_before_root[e["key"]]["size"] != e["bytes"]]
        if bad_before:
            raise PublishError("before_root_data_size_conflict", "data size changed before root activation", 3,
                               {"keys": bad_before[:10]})
        progress["before_root_check"] = {
            "ok": True, "at": now_utc(), "remote_objects": len(remote_before_root),
            "remote_pages": pages_before, "required_data_present": len(required_data),
            "required_data_bytes": sum(e["bytes"] for e in required_data),
            "required_data_sha_verified": len(required_data),
            "existing_activation_keys": sorted(existing_activation.keys()),
            "search_objects_verified": len(search_entries),
        }
        _save_progress(progress, progress_path)
        append_jsonl(journal, {"event": "before_root_check_ok", "remote_objects": len(remote_before_root),
                               "existing_activation_count": len(existing_activation),
                               "data_sha_verified": len(required_data)})
        activation_to_upload = [e for e in activation_entries if e["key"] not in existing_activation]
        _run_upload_batch(activation_to_upload, roots, client, limiter, state, progress, progress_path,
                          journal, 1, max_attempts, retry_base_delay, activation=True)
        # Verify every activation root is readback verified and final inventory is complete.
        activation_unverified = []
        for ent in activation_entries:
            rec = (progress.get("objects") or {}).get(ent["key"]) or {}
            if not rec.get("readback_verified") or rec.get("readback_bytes") != ent["bytes"] \
                    or rec.get("readback_sha256") != ent["sha256"] or rec.get("etag_used_as_proof"):
                activation_unverified.append(ent["key"])
        if activation_unverified:
            raise PublishError("root_unverified_after_upload", "root objects not readback-verified", 3,
                               {"keys": activation_unverified[:10]})
        remote_final, pages_final = client.list_objects(prefix="")
        unexpected_final = sorted(k for k in remote_final if k not in allowed_keys)
        if unexpected_final:
            raise PublishError("final_unexpected_remote_objects", "unexpected remote objects after activation", 3,
                               {"count": len(unexpected_final), "sample_keys": unexpected_final[:10]})
        missing_final = [e["key"] for e in runtime["global_entries"] if e["key"] not in remote_final]
        if missing_final:
            raise PublishError("final_missing_objects", "release objects missing after activation", 3,
                               {"missing_count": len(missing_final), "sample_keys": missing_final[:10]})
        bad_final = [e["key"] for e in runtime["global_entries"]
                     if remote_final[e["key"]]["size"] != e["bytes"]]
        if bad_final:
            raise PublishError("final_size_conflict", "remote object size mismatch after activation", 3,
                               {"keys": bad_final[:10]})
        progress["root_activation_complete"] = True
        progress["complete"] = True
        progress["completed_utc"] = now_utc()
        progress["phase_root"] = phase_result
        progress["final_inventory"] = {
            "remote_objects": len(remote_final),
            "remote_bytes": sum(x["size"] for x in remote_final.values()),
            "manifest_objects": len(runtime["global_entries"]),
            "manifest_bytes": sum(e["bytes"] for e in runtime["global_entries"]),
            "pages_last": pages_final,
        }
        _save_progress(progress, progress_path)
        receipt = {
            "schema": SCHEMA_ACTIVATE_RECEIPT,
            "ok": True,
            "finished_utc": now_utc(),
            "mode": "activate",
            "bucket": plan["bucket"],
            "version": plan["version"],
            "plan_sha256": plan["plan_sha256"],
            "manifest": plan["manifest"],
            "source_roots": plan.get("source_roots"),
            "compose_plan": plan["compose_plan"],
            "release": plan.get("release"),
            "batch": plan.get("batch"),
            "counts": {
                "required_data_objects": len(required_data),
                "required_data_bytes": sum(e["bytes"] for e in required_data),
                "required_data_sha_verified": len(required_data),
                "search_objects_verified": len(search_entries),
                "existing_activation_roots": len(existing_activation),
                "activation_roots_uploaded": len(activation_to_upload),
                "activation_roots_written": len(activation_to_upload),
                "manifest_objects_total": len(runtime["global_entries"]),
                "manifest_bytes_total": sum(e["bytes"] for e in runtime["global_entries"]),
            },
            "activation_order": [e["key"] for e in activation_entries],
            "activation_uploaded_order": [e["key"] for e in activation_to_upload],
            "last_root_key": activation_entries[-1]["key"],
            "catalog_manifest_last": activation_entries[-1]["key"] == "manifest.json",
            "phase_root": phase_result,
            "verification": {
                "required_data_remote_get_sha256": True,
                "activation_readback_get_sha256": True,
                "local_sha256_before_upload": True,
                "etag_used_as_proof": False,
                "weak_etag_accepted_as_sha": False,
                "search_all_78_pinned_and_verified": True,
                "required_data_verify_workers": verify_result["workers"],
                "required_data_verify_min_interval_seconds": min_put_interval,
                "required_data_cross_process_reuse": False,
                "required_data_prior_clue_objects": prior_clues["prior_clue_objects"],
                "required_data_prior_clues_used_to_skip": 0,
            },
            "safety": {
                "single_writer_lock": str(lock_file),
                "roots_written": len(activation_to_upload),
                "before_root_check": progress["before_root_check"],
                "all_required_data_sha_verified_before_any_root_put": True,
                "all_activation_roots_readback_sha_verified": True,
                "no_data_put_during_activation": True,
                "required_data_verify_bound": "bounded 1..3 read-only GET workers; real remote GET SHA per object",
            },
            "paths": {"progress": str(progress_path), "events": str(journal),
                      "receipt": str(receipt_path), "completion": str(completion_path),
                      "batch_list": str(state_dir / "batch-list.json")},
        }
        atomic_write_json(receipt_path, receipt)
        marker = _write_completion_marker(completion_path, plan, receipt_path, receipt)
        append_jsonl(journal, {"event": "activate_complete", "activation_uploaded": len(activation_to_upload),
                               "existing_activation": len(existing_activation),
                               "last_root_key": activation_entries[-1]["key"],
                               "completion_receipt_sha256": marker["receipt_sha256"]})
        return receipt


def _select_spot_check_keys(entries, limit):
    if limit <= 0:
        return []
    by_activation = []
    for ent in sorted([e for e in entries if e["activation"]], key=activation_sort_key):
        if ent["key"] not in by_activation:
            by_activation.append(ent["key"])
    groups = {}
    for ent in entries:
        m = re.search(r"(19\d{2}|20\d{2})", ent["key"])
        if not m:
            continue
        year = int(m.group(1))
        if year < 1949 or year > 2026:
            continue
        groups.setdefault(year, []).append(ent)
    per_year = []
    for year in sorted(groups):
        # Smallest object per year keeps spot-check readback low I/O.
        pick = sorted(groups[year], key=lambda e: (e["bytes"], e["key"]))[0]
        per_year.append(pick["key"])
    selected = []
    if limit <= len(by_activation):
        selected = by_activation[:limit]
    else:
        selected = list(by_activation)
        remaining = limit - len(selected)
        if remaining > 0 and per_year:
            if remaining >= len(per_year):
                selected.extend(per_year)
            else:
                for i in range(remaining):
                    idx = round(i * (len(per_year) - 1) / max(1, remaining - 1)) if remaining > 1 else 0
                    selected.append(per_year[idx])
    if len(selected) < limit:
        chosen = set(selected)
        rest = sorted((e for e in entries if e["key"] not in chosen), key=lambda e: (e["bytes"], e["key"]))
        for ent in rest:
            if len(selected) >= limit:
                break
            selected.append(ent["key"])
    # Deduplicate preserving order.
    out = []
    seen = set()
    for key in selected:
        if key not in seen:
            seen.add(key)
            out.append(key)
    return out


def verify_remote(plan, env_file, api_base, state_dir, verify_all_sha=False, sample_sha_count=12):
    if plan_digest_of(plan) != plan.get("plan_sha256"):
        raise PublishError("plan_digest_mismatch", "locked plan content no longer matches plan_sha256", 3)
    cp = plan["compose_plan"]
    verify_compose_plan(cp["path"], cp["sha256"], plan["version"], cp.get("planDigest"))
    if not Path(plan["manifest"]["path"]).is_file() or sha256_file(plan["manifest"]["path"])[0] != plan["manifest"]["sha256"]:
        raise PublishError("manifest_changed", "release manifest changed after plan lock", 3)
    acct, token = resolve_credentials(env_file)
    client = R2RestClient(api_base, acct, token, plan["bucket"])
    remote, pages = client.list_objects(prefix="")
    entries = plan["entries"]
    by_key = {e["key"]: e for e in entries}
    unexpected = sorted(k for k in remote if k not in by_key)
    missing = sorted(k for k in by_key if k not in remote)
    size_mismatch = sorted(k for k, e in by_key.items() if k in remote and remote[k]["size"] != e["bytes"])
    checksum_mismatch = []
    checked_sha = 0
    spot_keys = []
    if verify_all_sha:
        for key in sorted(by_key):
            if key not in remote or key in size_mismatch or key in missing:
                continue
            d = client.get_object_digest(key)
            checked_sha += 1
            if d.get("status") != 200 or d.get("bytes") != by_key[key]["bytes"] or d.get("sha256") != by_key[key]["sha256"]:
                checksum_mismatch.append(key)
    elif sample_sha_count and sample_sha_count > 0:
        spot_keys = _select_spot_check_keys(entries, sample_sha_count)
        for key in spot_keys:
            if key not in remote or key in size_mismatch or key in missing:
                continue
            d = client.get_object_digest(key)
            checked_sha += 1
            if d.get("status") != 200 or d.get("bytes") != by_key[key]["bytes"] or d.get("sha256") != by_key[key]["sha256"]:
                checksum_mismatch.append(key)
    # ETag cross-check against local progress readback/upload ETags when present.
    progress_path = Path(state_dir) / "progress.json"
    etag_checked = 0
    etag_mismatch = []
    etag_check_available = False
    if progress_path.is_file():
        try:
            prog = json.loads(progress_path.read_text(encoding="utf-8"))
            objs = prog.get("objects") if isinstance(prog, dict) else None
            if isinstance(objs, dict):
                etag_check_available = True
                for key, meta in remote.items():
                    rec = objs.get(key)
                    if not isinstance(rec, dict):
                        continue
                    local_etag = rec.get("readback_etag") or rec.get("remote_etag")
                    remote_etag = meta.get("etag")
                    if not local_etag or not remote_etag:
                        continue
                    etag_checked += 1
                    if str(local_etag).strip('"').lower() != str(remote_etag).strip('"').lower():
                        etag_mismatch.append(key)
        except Exception:
            etag_check_available = False
    ok = not (unexpected or missing or size_mismatch or checksum_mismatch or etag_mismatch)
    receipt = {
        "schema": SCHEMA_VERIFY,
        "ok": ok,
        "finished_utc": now_utc(),
        "bucket": plan["bucket"],
        "version": plan["version"],
        "plan_sha256": plan["plan_sha256"],
        "manifest_sha256": plan["manifest"]["sha256"],
        "remote": {"objects": len(remote), "bytes": sum(x["size"] for x in remote.values()), "pages": pages},
        "manifest": {"objects": len(entries), "bytes": sum(e["bytes"] for e in entries)},
        "unexpected_keys": unexpected[:20],
        "missing_keys": missing[:20],
        "size_mismatch_keys": size_mismatch[:20],
        "checksum_mismatch_keys": checksum_mismatch[:20],
        "full_sha_performed": bool(verify_all_sha),
        "spot_checked_keys": spot_keys[:30],
        "checked_sha_objects": checked_sha,
        "etag_check_available": etag_check_available,
        "etag_checked_objects": etag_checked,
        "etag_mismatch_keys": etag_mismatch[:20],
        "root_contract": plan["root_contract"],
        "pages_env_plan": plan["pages_env_plan"],
    }
    state_dir = Path(state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_json(state_dir / "verify-receipt.json", receipt)
    if not ok:
        raise PublishError(
            "remote_verify_failed",
            "remote bucket does not match locked release plan",
            3,
            {"unexpected": len(unexpected), "missing": len(missing),
             "size_mismatch": len(size_mismatch), "checksum_mismatch": len(checksum_mismatch),
             "etag_mismatch": len(etag_mismatch)},
        )
    return receipt


def _print_json(obj):
    print(json.dumps(obj, ensure_ascii=True, indent=2))


def cmd_plan(args):
    if not args.compose_plan:
        raise PublishError("compose_plan_required", "--compose-plan is required", 2)
    expected_sha = args.expected_plan_sha256
    expected_digest = args.expected_plan_digest
    if not expected_sha:
        raise PublishError("expected_plan_sha_required", "--expected-plan-sha256 is required", 2)
    plan = build_plan(
        args.manifest, args.source_root, args.version, args.bucket,
        args.compose_plan, expected_sha, expected_digest, args.state_dir,
        allowlist_path=getattr(args, "allowlist", None),
        search_supplements=getattr(args, "search_supplement", None),
        plan_mode=getattr(args, "plan_mode", "full"),
        batch_years=getattr(args, "batch_years", None),
        batch_classes=getattr(args, "classes", None),
        batch_id=getattr(args, "batch_id", None),
    )
    summary = {
        "ok": True,
        "plan_sha256": plan["plan_sha256"],
        "plan_path": str(Path(args.state_dir) / "plan.json"),
        "version": plan["version"],
        "bucket": plan["bucket"],
        "manifest": plan["manifest"],
        "compose_plan": plan["compose_plan"],
        "totals": plan["totals"],
        "root_contract": plan["root_contract"],
        "pages_env_plan": plan["pages_env_plan"],
        "rest_max_object_bytes": REST_MAX_OBJECT_BYTES,
        "rest_api_has_cas": False,
    }
    if plan.get("mode"):
        summary["mode"] = plan["mode"]
        summary["batch"] = plan.get("batch")
        summary["release"] = plan.get("release")
        summary["batch_list_path"] = str(Path(args.state_dir) / "batch-list.json")
    _print_json(summary)
    return 0


def _load_plan_for_apply(args):
    plan_path = Path(args.plan_file) if args.plan_file else Path(args.state_dir) / "plan.json"
    if not plan_path.is_file():
        raise PublishError("plan_file_missing", f"plan file not found: {plan_path}", 2)
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    if not isinstance(plan, dict) or plan.get("schema") != SCHEMA_PLAN:
        raise PublishError("plan_invalid", "unexpected plan schema", 2)
    if args.plan_sha256:
        recalculated = plan_digest_of(plan)
        if recalculated != args.plan_sha256 or plan.get("plan_sha256") != recalculated:
            raise PublishError("plan_sha_mismatch", "plan file digest does not match --plan-sha256", 3,
                               {"planned": plan.get("plan_sha256"), "recalculated": recalculated,
                                "provided": args.plan_sha256})
    return plan


def cmd_upload(args):
    if not args.apply:
        raise PublishError("apply_required", "upload requires --apply --plan-sha256", 2)
    if not args.plan_sha256:
        raise PublishError("plan_sha_required", "upload requires --plan-sha256 from plan output", 2)
    plan = _load_plan_for_apply(args)
    if args.bucket and args.bucket != plan["bucket"]:
        raise PublishError("bucket_mismatch", "CLI bucket differs from locked plan bucket", 2)
    if args.workers < 1 or args.workers > 4:
        raise PublishError("workers_invalid", "--workers must be between 1 and 4", 2)
    receipt = execute_upload(
        plan, args.env_file, args.api_base, args.state_dir,
        min_put_interval=args.min_put_interval,
        max_attempts=args.max_attempts,
        retry_base_delay=args.retry_base_delay,
        readback_all=args.readback_all,
        workers=args.workers,
    )
    _print_json({
        "ok": receipt["ok"],
        "receipt_path": str(Path(args.state_dir) / "upload-receipt.json"),
        "bucket": receipt["bucket"],
        "version": receipt["version"],
        "plan_sha256": receipt["plan_sha256"],
        "counts": receipt["counts"],
        "workers": receipt.get("workers"),
        "rate_limit": receipt.get("rate_limit"),
        "pages_env_plan": receipt["pages_env_plan"],
        "root_contract": receipt["root_contract"],
        "safety": receipt["safety"],
    })
    return 0


def cmd_prefill(args):
    if not args.apply:
        raise PublishError("apply_required", "prefill requires --apply --plan-sha256", 2)
    if not args.plan_sha256:
        raise PublishError("plan_sha_required", "prefill requires --plan-sha256 from plan output", 2)
    plan = _load_plan_for_apply(args)
    if plan.get("mode") != "prefill":
        raise PublishError("prefill_plan_required", "plan is not a prefill plan", 2)
    if args.bucket and args.bucket != plan["bucket"]:
        raise PublishError("bucket_mismatch", "CLI bucket differs from locked plan bucket", 2)
    if args.workers < 1 or args.workers > 4:
        raise PublishError("workers_invalid", "--workers must be between 1 and 4", 2)
    if args.get_workers < 1 or args.get_workers > 3:
        raise PublishError("verify_workers_invalid", "--get-workers must be between 1 and 3", 2)
    receipt = execute_prefill(
        plan, args.env_file, args.api_base, args.state_dir,
        min_put_interval=args.min_put_interval,
        max_attempts=args.max_attempts,
        retry_base_delay=args.retry_base_delay,
        workers=args.workers,
        lock_path=args.writer_lock,
        get_workers=args.get_workers,
    )
    _print_json({
        "ok": receipt["ok"],
        "receipt_path": str(Path(args.state_dir) / "prefill-receipt.json"),
        "completion_path": str(Path(args.state_dir) / "completion.json"),
        "mode": receipt["mode"],
        "bucket": receipt["bucket"],
        "version": receipt["version"],
        "plan_sha256": receipt["plan_sha256"],
        "batch": receipt.get("batch"),
        "counts": receipt["counts"],
        "reconciliation": receipt.get("reconciliation"),
        "phase_root": receipt.get("phase_root"),
        "verification": receipt["verification"],
        "safety": receipt["safety"],
    })
    return 0


def cmd_activate(args):
    if not args.apply:
        raise PublishError("apply_required", "activate requires --apply --plan-sha256", 2)
    if not args.plan_sha256:
        raise PublishError("plan_sha_required", "activate requires --plan-sha256 from plan output", 2)
    plan = _load_plan_for_apply(args)
    if plan.get("mode") != "activate":
        raise PublishError("activate_plan_required", "plan is not an activate plan", 2)
    if args.bucket and args.bucket != plan["bucket"]:
        raise PublishError("bucket_mismatch", "CLI bucket differs from locked plan bucket", 2)
    receipt = execute_activate(
        plan, args.env_file, args.api_base, args.state_dir,
        min_put_interval=args.min_put_interval,
        max_attempts=args.max_attempts,
        retry_base_delay=args.retry_base_delay,
        lock_path=args.writer_lock,
        get_workers=args.get_workers,
    )
    _print_json({
        "ok": receipt["ok"],
        "receipt_path": str(Path(args.state_dir) / "activate-receipt.json"),
        "completion_path": str(Path(args.state_dir) / "completion.json"),
        "mode": receipt["mode"],
        "bucket": receipt["bucket"],
        "version": receipt["version"],
        "plan_sha256": receipt["plan_sha256"],
        "counts": receipt["counts"],
        "activation_order": receipt["activation_order"],
        "last_root_key": receipt["last_root_key"],
        "catalog_manifest_last": receipt["catalog_manifest_last"],
        "phase_root": receipt.get("phase_root"),
        "verification": receipt["verification"],
        "safety": receipt["safety"],
    })
    return 0


def cmd_verify(args):
    plan = _load_plan_for_apply(args)
    if getattr(args, "full_sha", False):
        full_sha, sample_count = True, 0
    elif getattr(args, "metadata_only", False):
        full_sha, sample_count = False, 0
    else:
        full_sha, sample_count = False, max(0, int(getattr(args, "sha_sample_count", 12)))
    rec = verify_remote(plan, args.env_file, args.api_base, args.state_dir,
                        verify_all_sha=full_sha, sample_sha_count=sample_count)
    _print_json({"ok": rec["ok"], "receipt_path": str(Path(args.state_dir) / "verify-receipt.json"),
                 "remote": rec["remote"], "manifest": rec["manifest"],
                 "full_sha_performed": rec["full_sha_performed"],
                 "checked_sha_objects": rec["checked_sha_objects"],
                 "spot_checked_keys": rec["spot_checked_keys"],
                 "etag_check_available": rec["etag_check_available"],
                 "etag_checked_objects": rec["etag_checked_objects"]})
    return 0


def build_parser():
    parser = argparse.ArgumentParser(description="CTAmap resumable private R2 release uploader (Cloudflare REST)")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("plan")
    p.add_argument("--manifest", required=True)
    p.add_argument("--source-root", action="append", required=True,
                   help="allowed overlay root path, repeatable; optional NAME=PATH form")
    p.add_argument("--version", default=REAL_SELECTED_VERSION)
    p.add_argument("--bucket", default=DEFAULT_BUCKET)
    p.add_argument("--compose-plan", default=None, help="locked compose plan path (required)")
    p.add_argument("--expected-plan-sha256", default=None)
    p.add_argument("--expected-plan-digest", default=None)
    p.add_argument("--state-dir", default=None, help="state/output directory (required)")
    p.add_argument("--allowlist", default=None, help="locked national transfer allowlist (optional data + phase pins)")
    p.add_argument("--search-supplement", action="append", default=None,
                   help="locked thin-search supplement manifest, repeatable")
    p.add_argument("--plan-mode", choices=("full", "prefill", "activate"), default="full")
    p.add_argument("--batch-years", default=None, help="prefill year/list/range, e.g. 1999,2000-2001")
    p.add_argument("--classes", default=None, help="prefill classes: native,catalog,search")
    p.add_argument("--batch-id", default=None)
    p.set_defaults(func=cmd_plan)

    u = sub.add_parser("upload")
    u.add_argument("--state-dir", default=None, help="state/output directory (required)")
    u.add_argument("--plan-file", default=None)
    u.add_argument("--plan-sha256", required=True)
    u.add_argument("--apply", action="store_true")
    u.add_argument("--env-file", default=None, help="optional env file; else CLOUDFLARE_* from public environment")
    u.add_argument("--api-base", default=DEFAULT_API_BASE)
    u.add_argument("--bucket", default=None)
    u.add_argument("--min-put-interval", type=float, default=0.02)
    u.add_argument("--max-attempts", type=int, default=5)
    u.add_argument("--retry-base-delay", type=float, default=0.5)
    u.add_argument("--readback-all", action="store_true")
    u.add_argument("--workers", type=int, default=3, help="bounded network workers 1..4 (default 3)")
    u.set_defaults(func=cmd_upload)

    pf = sub.add_parser("prefill", help="data-only bounded prefill; never writes national roots")
    pf.add_argument("--state-dir", default=None, help="state/output directory (required)")
    pf.add_argument("--plan-file", default=None)
    pf.add_argument("--plan-sha256", required=True)
    pf.add_argument("--apply", action="store_true")
    pf.add_argument("--env-file", default=None, help="optional env file; else CLOUDFLARE_* from public environment")
    pf.add_argument("--api-base", default=DEFAULT_API_BASE)
    pf.add_argument("--bucket", default=None)
    pf.add_argument("--min-put-interval", type=float, default=0.02)
    pf.add_argument("--max-attempts", type=int, default=5)
    pf.add_argument("--retry-base-delay", type=float, default=0.5)
    pf.add_argument("--workers", type=int, default=3, help="bounded network workers 1..4 (default 3)")
    pf.add_argument("--get-workers", type=int, default=1,
                    help="bounded read-only GET workers for existing-object SHA re-verification (1..3, default 1; pass 3 explicitly for bounded parallel reads)")
    pf.add_argument("--writer-lock", default=None, help="shared single-writer lock path across batch state dirs")
    pf.set_defaults(func=cmd_prefill)

    ac = sub.add_parser("activate", help="verify all required data SHA then write national roots last")
    ac.add_argument("--state-dir", default=None, help="state/output directory (required)")
    ac.add_argument("--plan-file", default=None)
    ac.add_argument("--plan-sha256", required=True)
    ac.add_argument("--apply", action="store_true")
    ac.add_argument("--env-file", default=None, help="optional env file; else CLOUDFLARE_* from public environment")
    ac.add_argument("--api-base", default=DEFAULT_API_BASE)
    ac.add_argument("--bucket", default=None)
    ac.add_argument("--min-put-interval", type=float, default=0.02)
    ac.add_argument("--max-attempts", type=int, default=5)
    ac.add_argument("--retry-base-delay", type=float, default=0.5)
    ac.add_argument("--get-workers", type=int, default=3,
                    help="bounded read-only GET workers for required-data SHA verification (1..3, default 3)")
    ac.add_argument("--writer-lock", default=None, help="shared single-writer lock path across batch state dirs")
    ac.set_defaults(func=cmd_activate)

    v = sub.add_parser("verify")
    v.add_argument("--state-dir", default=None, help="state/output directory (required)")
    v.add_argument("--plan-file", default=None)
    v.add_argument("--plan-sha256", required=False, default=None)
    v.add_argument("--env-file", default=None, help="optional env file; else CLOUDFLARE_* from public environment")
    v.add_argument("--api-base", default=DEFAULT_API_BASE)
    v.add_argument("--metadata-only", action="store_true", help="no SHA spot checks")
    v.add_argument("--full-sha", action="store_true", help="explicit full 20GB SHA readback (avoid unless evidence insufficient)")
    v.add_argument("--sha-sample-count", type=int, default=12, help="per-year/small-object spot-check count (default 12)")
    v.set_defaults(func=cmd_verify)
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if not getattr(args, "state_dir", None):
            raise PublishError("state_dir_required", "--state-dir is required", 2)
        return args.func(args)
    except PublishError as exc:
        _print_json({"ok": False, "error": {"code": exc.code, "message": exc.message,
                                            "details": exc.details, "exit_code": exc.exit_code}})
        return exc.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
