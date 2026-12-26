"""CandidateSystem: convenience facade wiring the append-only registries.

Everything lives under one candidate root (``candidate_root``); the root is
validated by ``check_writable_root`` before any component is constructed.
There is intentionally no geometry/patch/fanout/publish entry point here.

Verification has two explicit modes:
- ``verify_all()`` / unsealed scan: internal consistency of logs, screenshot
  files, local source-pin bindings and receipt snapshots.  It does NOT
  establish acceptance completeness by itself, requires all four required
  logs to be present and non-empty, and honestly reports that whole-line tail
  truncation of a log cannot be detected without an external trusted manifest.
- ``verify_sealed(manifest, manifest_sha256)`` / sealed verification: checks
  a sealed manifest (written by ``seal_inventory()``) whose SHA-256 is pinned
  out-of-band, plus every file hash, every required log's entry count, bytes,
  file hash and last-envelope digest, and every bound local source/receipt
  file.  Missing logs, missing files, whole-line tail truncation, appended
  lines or tampered files are rejected fail-closed.
"""
from __future__ import annotations

import json
from pathlib import Path

from .audit_ledger import AuditLedger
from .issue_board import IssueBoard
from .jsonl_store import ChainedJsonl
from .screenshot_register import ScreenshotRegister
from .source_pin_registry import SourcePinRegistry
from .util import (
    ValidationError,
    check_writable_root,
    is_sha256,
    now_iso,
    safe_join,
    sha256_bytes,
    sha256_file,
    write_new_file,
)

# The four append-only logs that make up an evidence root.
REQUIRED_LOGS = (
    ("issue-board.jsonl", "issues"),
    ("source-pins.jsonl", "pins"),
    ("screenshots.jsonl", "screenshots"),
    ("audit-ledger.jsonl", "ledger"),
)
REQUIRED_LOG_NAMES = tuple(name for name, _ in REQUIRED_LOGS)
INVENTORY_SCHEMA = "ctamap.sop-system-candidate.sha256-manifest.v1"
SEAL_SCHEMA = "ctamap.sop-system-candidate.seal.v1"


def _fresh_name(root: Path, base: str, ext: str) -> str:
    candidate = f"{base}{ext}"
    if not (root / candidate).exists():
        return candidate
    n = 2
    while True:
        candidate = f"{base}-{n:03d}{ext}"
        if not (root / candidate).exists():
            return candidate
        n += 1


class CandidateSystem:
    def __init__(self, root):
        self.root = check_writable_root(root)
        self.pins = SourcePinRegistry(self.root)
        self.issues = IssueBoard(self.root, pin_registry=self.pins)
        self.screenshots = ScreenshotRegister(self.root)
        self.ledger = AuditLedger(self.root)

    # ------------------------------------------------------------- internals
    def _store_for(self, name: str):
        for log_name, attr in REQUIRED_LOGS:
            if log_name == name:
                return getattr(self, attr)
        raise KeyError(name)

    def _collect_bound_files(self):
        """Return (bound, errors) for source-pin local bindings and receipt snapshots."""
        bound = []
        errors = []
        try:
            pins = self.pins.list_pins()
        except ValidationError as exc:
            return bound, [{"code": exc.code, "scope": "source-pins.jsonl", "message": exc.message}]
        for pin in pins:
            rel = pin.get("pin_file_under_root")
            if not rel:
                continue
            role = f"source_pin:{pin['source_id']}"
            try:
                path = safe_join(self.root, rel)
            except Exception as exc:  # pragma: no cover - guarded by pin registration
                errors.append({"code": "BOUND_FILE_BAD_PATH", "role": role, "path": rel, "message": str(exc)})
                continue
            if not path.is_file():
                errors.append({"code": "BOUND_FILE_MISSING", "role": role, "path": rel})
                continue
            actual = sha256_file(path)
            actual_bytes = path.stat().st_size
            if actual != pin.get("sha256") or actual_bytes != pin.get("bytes"):
                errors.append(
                    {
                        "code": "BOUND_FILE_MISMATCH",
                        "role": role,
                        "path": rel,
                        "actualSha256": actual,
                        "expectedSha256": pin.get("sha256"),
                        "actualBytes": actual_bytes,
                        "expectedBytes": pin.get("bytes"),
                    }
                )
                continue
            bound.append({"role": role, "path": rel, "sha256": actual, "bytes": actual_bytes})

        try:
            ledger_payloads = self.ledger._payloads()
        except ValidationError as exc:
            return bound, errors + [
                {"code": exc.code, "scope": "audit-ledger.jsonl", "message": exc.message}
            ]
        for payload in ledger_payloads:
            rel = payload.get("snapshot_path_logical")
            if not rel:
                continue
            role = f"receipt:{payload.get('receipt_id')}"
            try:
                path = safe_join(self.root, rel)
            except Exception as exc:  # pragma: no cover
                errors.append({"code": "BOUND_FILE_BAD_PATH", "role": role, "path": rel, "message": str(exc)})
                continue
            if not path.is_file():
                errors.append({"code": "BOUND_FILE_MISSING", "role": role, "path": rel})
                continue
            actual = sha256_file(path)
            if actual != payload.get("snapshot_sha256"):
                errors.append(
                    {
                        "code": "BOUND_FILE_MISMATCH",
                        "role": role,
                        "path": rel,
                        "actualSha256": actual,
                        "expectedSha256": payload.get("snapshot_sha256"),
                    }
                )
                continue
            bound.append(
                {"role": role, "path": rel, "sha256": actual, "bytes": path.stat().st_size}
            )
        return bound, errors

    def _verify_internal(self):
        """Unsealed internal consistency scan.  Returns (results, errors)."""
        errors = []
        logs = {}
        for name, attr in REQUIRED_LOGS:
            path = safe_join(self.root, name)
            info = {"present": path.is_file(), "bytes": 0, "entries": 0}
            logs[name] = info
            if not path.is_file():
                errors.append({"code": "LOG_MISSING", "log": name})
                continue
            info["bytes"] = path.stat().st_size
            if info["bytes"] == 0:
                errors.append({"code": "LOG_EMPTY", "log": name})
                continue
            try:
                entries = getattr(self, attr).entries()
            except ValidationError as exc:
                errors.append({"code": exc.code, "log": name, "message": exc.message})
                continue
            info["entries"] = len(entries)
            if not entries:
                errors.append({"code": "LOG_EMPTY", "log": name})

        issues = []
        try:
            for item in self.issues.list_issues():
                issues.append(
                    {
                        "issue_id": item["issue_id"],
                        "status": item["status"],
                        "round": item["round"],
                        "is_duplicate": item["is_duplicate"],
                        "duplicate_of": item["duplicate_of"],
                    }
                )
        except ValidationError as exc:
            errors.append({"code": exc.code, "log": "issue-board.jsonl", "message": exc.message})

        try:
            self.screenshots.verify_files()
        except ValidationError as exc:
            errors.append({"code": exc.code, "message": exc.message, "details": exc.details})

        bound, bound_errors = self._collect_bound_files()
        errors.extend(bound_errors)

        results = {
            "root_is_candidate_safe": True,
            "logs": logs,
            "issue_entries": logs["issue-board.jsonl"]["entries"],
            "pin_entries": logs["source-pins.jsonl"]["entries"],
            "screenshot_entries": logs["screenshots.jsonl"]["entries"],
            "ledger_entries": logs["audit-ledger.jsonl"]["entries"],
            "issues": issues,
            "bound_files": [
                {"role": b["role"], "path": b["path"], "sha256": b["sha256"], "bytes": b["bytes"]}
                for b in bound
            ],
        }
        return results, errors

    # ------------------------------------------------------------------ health
    def verify_all(self, manifest_path=None, expected_manifest_sha256=None):
        """Verify the evidence root.

        Without ``manifest_path`` this is the unsealed internal scan.
        With ``manifest_path`` it dispatches to :meth:`verify_sealed`.
        """
        if manifest_path is not None:
            return self.verify_sealed(manifest_path, expected_manifest_sha256=expected_manifest_sha256)
        results, errors = self._verify_internal()
        results["mode"] = "unsealed"
        results["sealed"] = False
        results["seal_status"] = "unsealed"
        results["errors"] = errors
        results["ok"] = len(errors) == 0
        results["acceptance_hint"] = (
            "Unsealed internal scan only. It cannot detect whole-line tail truncation of a log; "
            "use verify with a sealed manifest whose SHA-256 is pinned out-of-band for sealed verification."
        )
        return results

    # ------------------------------------------------------------------- seal
    def seal_inventory(self, manifest_name: str | None = None, sums_name: str | None = None):
        """Write a sealed inventory (SHA256SUMS + sha256-manifest.json with seal block).

        Fail-closed: all four required logs must exist, be non-empty and chain
        clean; bound source/receipt files must match; screenshots must verify.
        Existing derived manifests are never overwritten (fresh names chosen).
        """
        pre, errors = self._verify_internal()
        if errors:
            raise ValidationError(
                "SEAL_VERIFY_FAILED", "evidence root failed internal verification before sealing", errors
            )
        logs = {}
        for name, attr in REQUIRED_LOGS:
            store = getattr(self, attr)
            entries = store.entries()
            if not entries:
                raise ValidationError("LOG_EMPTY", f"required log is empty: {name}")
            path = store.path
            if sha256_file(path) != sha256_file(path):  # pragma: no cover - trivial
                raise ValidationError("SEAL_HASH_FAILED", name)
            logs[name] = {
                "entries": len(entries),
                "bytes": path.stat().st_size,
                "sha256": sha256_file(path),
                "lastDigest": entries[-1]["sha256"],
            }
        bound, bound_errors = self._collect_bound_files()
        if bound_errors:
            raise ValidationError("SEAL_VERIFY_FAILED", "bound file check failed before sealing", bound_errors)
        if len({b["role"] for b in bound}) != len(bound):
            raise ValidationError("SEAL_BOUND_ROLE_DUPLICATE", "bound file roles must be unique")

        files = self.ledger.collect_files()
        # Guard: every required log must appear in the inventory files list.
        listed = {f["path"] for f in files}
        missing = [n for n in REQUIRED_LOG_NAMES if n not in listed]
        if missing:
            raise ValidationError("SEAL_INCOMPLETE", f"required logs missing from inventory: {missing}")

        lines = [f"{f['sha256']}  {f['path']}" for f in files]
        sums_bytes = ("\n".join(lines) + ("\n" if lines else "")).encode("utf-8")
        aggregate = sha256_bytes(sums_bytes)

        if manifest_name is None:
            manifest_name = _fresh_name(self.root, "sha256-manifest", ".json")
        if sums_name is None:
            sums_name = _fresh_name(self.root, "SHA256SUMS", "")

        seal = {
            "sealSchema": SEAL_SCHEMA,
            "sealed": True,
            "sealedAt": now_iso(),
            "requiredLogs": list(REQUIRED_LOG_NAMES),
            "logs": logs,
            "boundFiles": bound,
        }
        manifest = {
            "schema": INVENTORY_SCHEMA,
            "createdAt": now_iso(),
            "root": "<candidate-root-relative>",
            "algorithm": "SHA-256",
            "files": files,
            "aggregate": {
                "formula": "sha256 over the exact bytes of the paired SHA256SUMS file "
                '(sorted lines "<sha256>  <relative path>\\n")',
                "sha256": aggregate,
            },
            "excludes": [
                "sha256-manifest.json",
                "SHA256SUMS",
                "derived manifests matching sha256-manifest*.json / SHA256SUMS*",
                "__pycache__/",
                ".pytest_cache/",
                ".git/",
                "tmp/",
            ],
            "seal": seal,
            "note": "Local evidence sealed manifest; not a publication receipt. "
            "Pin this file's SHA-256 out-of-band and pass it to verify --manifest-sha256.",
        }
        manifest_bytes = (
            json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
        manifest_sha = sha256_bytes(manifest_bytes)

        write_new_file(self.root, sums_name, sums_bytes)
        write_new_file(self.root, manifest_name, manifest_bytes)
        return {
            "manifest_path": manifest_name,
            "manifest_sha256": manifest_sha,
            "manifest_bytes": len(manifest_bytes),
            "sha256sums_path": sums_name,
            "sha256sums_sha256": aggregate,
            "seal": seal,
            "files": files,
            "precheck": pre,
        }

    def verify_sealed(self, manifest_path, expected_manifest_sha256=None):
        """Strict verification against a sealed manifest.

        ``manifest_path`` may live outside the evidence root (independent
        manifest); it is read-only.  Pass ``expected_manifest_sha256`` pinned
        from a trusted out-of-band channel to detect a rewritten manifest.
        Without that pin the result reports ``manifest_pinned=false`` and
        does not claim manifest authenticity.
        """
        errors = []
        manifest_p = Path(manifest_path)
        if not manifest_p.is_absolute():
            # A relative manifest path is resolved against the evidence root
            # first (so "sha256-manifest.json" never picks up a same-named
            # file from the caller's cwd), then against the cwd as a fallback
            # (e.g. "../other-evidence/sha256-manifest.json").
            try:
                root_relative = safe_join(self.root, str(manifest_path).replace("\\", "/"))
            except Exception:
                root_relative = None
            if root_relative is not None and root_relative.is_file():
                manifest_p = root_relative
            elif root_relative is not None and not manifest_p.is_file():
                manifest_p = root_relative
        if not manifest_p.is_file():
            raise ValidationError("SEALED_MANIFEST_MISSING", f"manifest not found: {manifest_path}")
        raw = manifest_p.read_bytes()
        actual_manifest_sha = sha256_bytes(raw)
        pinned = expected_manifest_sha256 is not None
        if pinned:
            if not is_sha256(expected_manifest_sha256):
                raise ValidationError(
                    "BAD_SHA256_FIELD", "expected_manifest_sha256 must be lowercase 64-hex"
                )
            if actual_manifest_sha != expected_manifest_sha256:
                raise ValidationError(
                    "SEALED_MANIFEST_PIN_MISMATCH",
                    "sealed manifest bytes do not match the out-of-band pinned sha256",
                    {"actual": actual_manifest_sha, "expected": expected_manifest_sha256},
                )
        try:
            manifest = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            raise ValidationError("SEALED_MANIFEST_CORRUPT", f"manifest is not JSON: {exc}") from exc
        if not isinstance(manifest, dict) or manifest.get("schema") != INVENTORY_SCHEMA:
            raise ValidationError("SEALED_MANIFEST_CORRUPT", "unexpected manifest schema")
        seal = manifest.get("seal")
        if not isinstance(seal, dict) or seal.get("sealed") is not True:
            raise ValidationError(
                "NOT_SEALED_MANIFEST", "manifest has no seal block; run seal or use unsealed verify"
            )
        if seal.get("sealSchema") != SEAL_SCHEMA:
            raise ValidationError("SEALED_MANIFEST_CORRUPT", "unexpected sealSchema")
        required = seal.get("requiredLogs")
        if not isinstance(required, list) or set(required) != set(REQUIRED_LOG_NAMES):
            raise ValidationError(
                "SEAL_INCOMPLETE",
                f"sealed manifest must bind exactly the required logs {list(REQUIRED_LOG_NAMES)}",
                {"requiredLogs": required},
            )
        seal_logs = seal.get("logs")
        if not isinstance(seal_logs, dict) or set(seal_logs.keys()) != set(REQUIRED_LOG_NAMES):
            raise ValidationError("SEAL_INCOMPLETE", "sealed manifest logs block must list all required logs")
        for name in REQUIRED_LOG_NAMES:
            info = seal_logs.get(name)
            if not isinstance(info, dict):
                raise ValidationError("SEAL_INCOMPLETE", f"seal log entry missing for {name}")
            for key in ("entries", "bytes", "sha256", "lastDigest"):
                if key not in info:
                    raise ValidationError("SEAL_INCOMPLETE", f"seal log entry for {name} missing {key}")
            if not is_sha256(info.get("lastDigest")) or not is_sha256(info.get("sha256")):
                raise ValidationError("SEALED_MANIFEST_CORRUPT", f"seal log digests invalid for {name}")

        # 1. Every file listed in the sealed inventory must exist and match.
        listed_files = manifest.get("files")
        if not isinstance(listed_files, list) or not listed_files:
            raise ValidationError("SEAL_INCOMPLETE", "sealed manifest files list is empty")
        for entry in listed_files:
            if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
                raise ValidationError("SEALED_MANIFEST_CORRUPT", "bad files entry")
            rel = entry["path"]
            path = safe_join(self.root, rel)
            if not path.is_file():
                errors.append({"code": "SEALED_FILE_MISSING", "path": rel})
                continue
            actual_sha = sha256_file(path)
            actual_bytes = path.stat().st_size
            if actual_sha != entry.get("sha256") or actual_bytes != entry.get("bytes"):
                errors.append(
                    {
                        "code": "SEALED_FILE_MISMATCH",
                        "path": rel,
                        "actualSha256": actual_sha,
                        "expectedSha256": entry.get("sha256"),
                        "actualBytes": actual_bytes,
                        "expectedBytes": entry.get("bytes"),
                    }
                )

        # 2. Every required log must exist, be non-empty, chain-verify, and
        #    match the sealed entry count, bytes, file hash and last digest.
        for name in REQUIRED_LOG_NAMES:
            want = seal_logs[name]
            path = safe_join(self.root, name)
            if not path.is_file():
                errors.append({"code": "SEALED_LOG_MISSING", "log": name})
                continue
            if path.stat().st_size == 0:
                errors.append({"code": "SEALED_LOG_EMPTY", "log": name})
                continue
            try:
                entries = ChainedJsonl(path).verify()
            except ValidationError as exc:
                errors.append({"code": "SEALED_" + exc.code, "log": name, "message": exc.message})
                continue
            actual_bytes = path.stat().st_size
            actual_sha = sha256_file(path)
            actual_last = entries[-1]["sha256"] if entries else None
            mismatches = {}
            if len(entries) != want["entries"]:
                mismatches["entries"] = {"actual": len(entries), "expected": want["entries"]}
            if actual_bytes != want["bytes"]:
                mismatches["bytes"] = {"actual": actual_bytes, "expected": want["bytes"]}
            if actual_sha != want["sha256"]:
                mismatches["sha256"] = {"actual": actual_sha, "expected": want["sha256"]}
            if actual_last != want["lastDigest"]:
                mismatches["lastDigest"] = {"actual": actual_last, "expected": want["lastDigest"]}
            if mismatches:
                errors.append({"code": "SEALED_LOG_MISMATCH", "log": name, "mismatches": mismatches})

        # 3. Sealed bound local sources and receipts must exist and match.
        seal_bound = seal.get("boundFiles")
        if not isinstance(seal_bound, list):
            raise ValidationError("SEALED_MANIFEST_CORRUPT", "seal.boundFiles must be a list")
        roles = set()
        for bf in seal_bound:
            if not isinstance(bf, dict) or not isinstance(bf.get("path"), str):
                raise ValidationError("SEALED_MANIFEST_CORRUPT", "bad boundFiles entry")
            role = bf.get("role")
            if role in roles:
                raise ValidationError("SEALED_MANIFEST_CORRUPT", f"duplicate bound role {role!r}")
            roles.add(role)
            rel = bf["path"]
            path = safe_join(self.root, rel)
            if not path.is_file():
                errors.append({"code": "SEALED_BOUND_FILE_MISSING", "role": role, "path": rel})
                continue
            if sha256_file(path) != bf.get("sha256") or path.stat().st_size != bf.get("bytes"):
                errors.append({"code": "SEALED_BOUND_FILE_MISMATCH", "role": role, "path": rel})

        # 4. Internal consistency scan as well (chains, issues replay, etc.).
        internal, internal_errors = self._verify_internal()
        errors.extend(internal_errors)

        results = {
            "mode": "sealed",
            "sealed": True,
            "seal_status": "sealed_verified" if not errors else "sealed_failed",
            "ok": len(errors) == 0,
            "manifest_path": str(manifest_path),
            "manifest_sha256": actual_manifest_sha,
            "manifest_pinned": pinned,
            "sealed_at": seal.get("sealedAt"),
            "required_logs": list(REQUIRED_LOG_NAMES),
            "sealed_logs": seal_logs,
            "bound_files": seal_bound,
            "internal": internal,
            "errors": errors,
            "acceptance_hint": (
                "Sealed verification compares the evidence tree against the sealed manifest. "
                "It detects whole-line tail truncation only when that manifest (and its own SHA-256) "
                "is trusted from outside the evidence tree; without manifest_pinned=true the manifest "
                "could have been rewritten together with the logs."
            ),
        }
        return results

    # ---------------------------------------------------------------- evidence
    def register_receipt(self, *, receipt_type: str, receipt_id: str, payload: dict, issue_id=None, round_=None, file_logical=None):
        """Append a receipt to the AuditLedger, optionally persisting a snapshot file."""
        return self.ledger.append_receipt(
            receipt_type=receipt_type,
            receipt_id=receipt_id,
            payload=payload,
            issue_id=issue_id,
            round_=round_,
            file_logical=file_logical,
        )

    def write_inventory(self, target_name=None, manifest_name=None):
        return self.ledger.write_inventory(target_name=target_name, manifest_name=manifest_name)

    def file_fingerprint(self, rel):
        path = safe_join(self.root, rel)
        if not path.is_file():
            raise ValidationError("FILE_MISSING", f"file not found under candidate root: {rel}")
        return {"path": rel, "bytes": path.stat().st_size, "sha256": sha256_file(path)}

    def status_of(self, issue_id):
        return self.issues.get_issue(issue_id)
