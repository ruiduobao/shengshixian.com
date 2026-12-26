"""AuditLedger: append-only index of receipts, before/after digests, hashes,
reviews, merges and rollbacks (SOP 2.1, 3.1 step 10, 4.2, 7.5).

- Appends hash-chained JSONL records only (no edit/delete API).
- Writes immutable receipt snapshots as new files under ``receipts/`` and
  refuses overwriting an existing receipt path or a digest mismatch.
- On demand builds ``sha256-manifest.json`` / ``SHA256SUMS`` deterministic
  inventories (derived files, written under a new name via a generation suffix
  to preserve append-only semantics).
"""
from __future__ import annotations

import os
from pathlib import Path

from .jsonl_store import AppendOnlyStore
from .util import (
    ValidationError,
    canonical_json,
    canonical_sha256,
    check_required,
    ensure_dir,
    is_sha256,
    now_iso,
    safe_join,
    sha256_bytes,
    sha256_file,
    write_new_file,
)

RECEIPT_TYPES = (
    "receipt",
    "before_after",
    "hash",
    "review",
    "merge",
    "rollback",
    "noop_duplicate",
    "gate",
)
MANIFEST_EXCLUDES = ("sha256-manifest.json", "SHA256SUMS")


def _is_excluded(path_logical: str) -> bool:
    parts = path_logical.replace("\\", "/").split("/")
    name = parts[-1]
    if any(p.startswith("sha256-manifest") or p == "SHA256SUMS" for p in parts[:-1]):
        return True
    if name.startswith("sha256-manifest") or name.startswith("SHA256SUMS"):
        return True
    return False


class AuditLedger(AppendOnlyStore):
    LOGICAL_PATH = "audit-ledger.jsonl"

    def __init__(self, root):
        super().__init__(root)

    def append_receipt(
        self,
        *,
        receipt_type: str,
        receipt_id: str,
        payload: dict,
        issue_id: str | None = None,
        round_: int | None = None,
        file_logical: str | None = None,
    ) -> dict:
        if receipt_type not in RECEIPT_TYPES:
            raise ValidationError("BAD_RECEIPT_TYPE", f"unknown receipt_type {receipt_type!r}")
        if not isinstance(receipt_id, str) or not receipt_id.strip():
            raise ValidationError("MISSING_FIELD", "receipt_id is required")
        if not isinstance(payload, dict):
            raise ValidationError("BAD_RECEIPT", "payload must be an object")
        if issue_id is not None and not isinstance(issue_id, str):
            raise ValidationError("BAD_RECEIPT", "issue_id must be string or null")
        if round_ is not None and (not isinstance(round_, int) or round_ < 1):
            raise ValidationError("ROUND_NOT_POSITIVE", "round must be int >= 1 when supplied")

        payload_sha = canonical_sha256(
            {k: v for k, v in payload.items() if k != "snapshot_bytes"}
        )
        snapshot_path = None
        snapshot_bytes = None
        if file_logical is not None:
            snapshot_path = file_logical
            raw = payload.get("snapshot_bytes")
            if raw is None:
                # Persist the canonical JSON of the receipt payload itself.
                snapshot_bytes = (canonical_json(payload) + "\n").encode("utf-8")
            elif isinstance(raw, (bytes, bytearray)):
                snapshot_bytes = bytes(raw)
            else:
                raise ValidationError(
                    "BAD_RECEIPT", "payload['snapshot_bytes'] must be raw bytes when supplied"
                )
            target = safe_join(self.root, snapshot_path)
            if target.exists():
                existing_sha = sha256_file(target)
                if existing_sha != sha256_bytes(bytes(snapshot_bytes)):
                    raise ValidationError(
                        "RECEIPT_FILE_CONFLICT",
                        f"receipt file {snapshot_path} already exists with different bytes",
                    )
                raise ValidationError(
                    "RECEIPT_FILE_EXISTS",
                    f"receipt file {snapshot_path} already exists; use a new receipt name",
                )
            write_new_file(self.root, snapshot_path, bytes(snapshot_bytes))
            readback = sha256_file(target)
            if readback != sha256_bytes(bytes(snapshot_bytes)):
                raise ValidationError("RECEIPT_WRITE_VERIFY_FAILED", "receipt snapshot readback mismatch")

        entry = {
            "type": "ledger",
            "receipt_type": receipt_type,
            "receipt_id": receipt_id,
            "issue_id": issue_id,
            "round": round_,
            "recorded_at": now_iso(),
            "payload_sha256": payload_sha,
            "payload": payload,
            "snapshot_path_logical": snapshot_path,
            "snapshot_sha256": sha256_bytes(snapshot_bytes) if snapshot_bytes is not None else None,
            "payload_keys": sorted(k for k in payload.keys() if k != "snapshot_bytes"),
        }
        # Never store raw bytes in the chain line; keep digest + snapshot file.
        if "snapshot_bytes" in entry["payload"]:
            entry["payload"] = {k: v for k, v in payload.items() if k != "snapshot_bytes"}
        self.append_payload(entry)
        return entry

    def list_entries(self, issue_id: str | None = None, receipt_type: str | None = None):
        entries = self._payloads()
        out = []
        for e in entries:
            if issue_id is not None and e.get("issue_id") != issue_id:
                continue
            if receipt_type is not None and e.get("receipt_type") != receipt_type:
                continue
            out.append(e)
        return out

    # ----------------------------------------------------------- inventories
    def collect_files(self):
        """Collect all files under the candidate root except derived manifests."""
        root = self.root
        result = []
        for dirpath, dirnames, filenames in os.walk(root):
            # Skip internal caches / test temp folders, which are not evidence.
            dirnames[:] = sorted(
                d
                for d in dirnames
                if d not in ("__pycache__", ".git", ".pytest_cache", "tmp")
            )
            for name in sorted(filenames):
                full = Path(dirpath) / name
                rel = str(full.relative_to(root)).replace("\\", "/")
                if _is_excluded(rel):
                    continue
                result.append(
                    {
                        "path": rel,
                        "bytes": full.stat().st_size,
                        "sha256": sha256_file(full),
                    }
                )
        result.sort(key=lambda x: x["path"])
        return result

    def write_inventory(self, target_name: str | None = None, manifest_name: str | None = None):
        """Write a deterministic SHA256SUMS + sha256-manifest.json snapshot.

        Existing derived manifests are never overwritten: if ``target_name``
        exists, a suffixed new name is chosen (or caller passes an explicit
        fresh name).  Returns paths + aggregate digest.
        """
        files = self.collect_files()
        lines = []
        for f in files:
            lines.append(f"{f['sha256']}  {f['path']}")
        # Include previously written manifests in SHA256SUMS?  No: they are
        # derived outputs, excluded from their own inventory for idempotence.
        sums_bytes = ("\n".join(lines) + ("\n" if lines else "")).encode("utf-8")
        aggregate = sha256_bytes(sums_bytes)

        if manifest_name is None:
            manifest_name = _fresh_name(self.root, "sha256-manifest", ".json")
        if target_name is None:
            target_name = _fresh_name(self.root, "SHA256SUMS", "")
        manifest = {
            "schema": "ctamap.sop-system-candidate.sha256-manifest.v1",
            "createdAt": now_iso(),
            "root": "<candidate-root-relative>",
            "algorithm": "SHA-256",
            "files": files,
            "aggregate": {
                "formula": "sha256 over the exact bytes of the paired SHA256SUMS file "
                '(sorted lines "<sha256>  <relative path>\\n")',
                "sha256": aggregate,
            },
            "excludes": list(MANIFEST_EXCLUDES) + ["derived manifests matching sha256-manifest*.json / SHA256SUMS*"],
            "note": "Local evidence manifest; not a publication receipt.",
        }
        manifest_bytes = (
            __import__("json").dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
        write_new_file(self.root, target_name, sums_bytes)
        write_new_file(self.root, manifest_name, manifest_bytes)
        return {
            "sha256sums_path": target_name,
            "sha256sums_sha256": aggregate,
            "manifest_path": manifest_name,
            "manifest_sha256": sha256_bytes(manifest_bytes),
            "files": files,
        }

    def verify_inventory(self, sums_name: str = "SHA256SUMS"):
        """Verify SHA256SUMS lines against files on disk (fail-closed)."""
        sums_path = safe_join(self.root, sums_name)
        if not sums_path.is_file():
            raise ValidationError("INVENTORY_MISSING", f"{sums_name} not found")
        lines = sums_path.read_text(encoding="utf-8").splitlines()
        checked = []
        for line in lines:
            if not line.strip():
                continue
            if "  " not in line:
                raise ValidationError("INVENTORY_CORRUPT", f"bad line: {line!r}")
            digest, rel = line.split("  ", 1)
            if not is_sha256(digest):
                raise ValidationError("INVENTORY_CORRUPT", f"bad digest: {digest!r}")
            path = safe_join(self.root, rel)
            if not path.is_file():
                raise ValidationError("INVENTORY_FILE_MISSING", f"listed file missing: {rel}")
            actual = sha256_file(path)
            if actual != digest:
                raise ValidationError(
                    "INVENTORY_HASH_MISMATCH", f"{rel} sha256 mismatch", {"actual": actual, "expected": digest}
                )
            checked.append(rel)
        recorded = self._payloads()
        return {"verified": len(checked), "files": checked, "ledger_entries": len(recorded)}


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
