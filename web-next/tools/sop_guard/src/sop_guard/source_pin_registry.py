"""SourcePinRegistry (SOP 2.1 / 2.2 source_registry, 3.1 step 3).

Registers source pins by logical name, SHA-256, bytes, version, layer/fields/CRS,
same-source group, license and applicability.  A pin with missing fields is
recorded as ``pending`` ("缺字段即待核，不得推进") and cannot be used to advance
an issue beyond triage; ``require_usable`` enforces that.

Append-only: pins are never edited in place.  A corrected pin is a new pin id.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

from .jsonl_store import AppendOnlyStore
from .util import (
    BoundaryError,
    ValidationError,
    canonical_sha256,
    check_required,
    ensure_dir,
    is_sha256,
    now_iso,
    safe_join,
    sha256_file,
)

PIN_REQUIRED = [
    "source_id",
    "path_logical",
    "sha256",
    "bytes",
    "version",
    "layer",
    "fields",
    "crs",
    "same_source_group",
    "license",
    "applicability",
]

SOURCE_ID_RE = re.compile(r"^SRC-[A-Za-z0-9._-]{3,80}$")


class SourcePinRegistry(AppendOnlyStore):
    LOGICAL_PATH = "source-pins.jsonl"

    def __init__(self, root):
        super().__init__(root)
        self._by_id = {p["source_id"]: p for p in self._payloads() if p.get("type") == "pin"}

    def _refresh(self):
        self._by_id = {p["source_id"]: p for p in self._payloads() if p.get("type") == "pin"}

    def missing_fields(self, pin: dict):
        missing = []
        for key in PIN_REQUIRED:
            if key not in pin:
                missing.append(key)
                continue
            val = pin[key]
            if val is None or val == "" or val == [] or val == {}:
                missing.append(key)
        if "sha256" in pin and pin["sha256"] not in (None, "") and not is_sha256(pin["sha256"]):
            missing.append("sha256(not 64-hex)")
        if "bytes" in pin and not (isinstance(pin["bytes"], int) and pin["bytes"] >= 0):
            missing.append("bytes(not non-negative int)")
        return missing

    def register(
        self,
        source_id: str,
        path_logical: str,
        sha256: str,
        bytes_: int,
        version,
        layer: str,
        fields,
        crs,
        same_source_group: str,
        license,
        applicability,
        *,
        pin_file_under_root: str | None = None,
        extra: dict | None = None,
    ) -> dict:
        self._refresh()
        if not isinstance(source_id, str) or not SOURCE_ID_RE.match(source_id):
            raise ValidationError("BAD_SOURCE_ID", f"invalid source_id {source_id!r}")
        if source_id in self._by_id:
            raise ValidationError("SOURCE_ID_EXISTS", f"source_id {source_id} already registered")
        if not isinstance(path_logical, str) or not path_logical.strip():
            raise ValidationError("MISSING_FIELD", "path_logical is required")
        if not is_sha256(sha256):
            raise ValidationError("BAD_SHA256", f"source pin sha256 must be 64-hex, got {sha256!r}")
        if not (isinstance(bytes_, int) and bytes_ >= 0):
            raise ValidationError("BAD_BYTES", f"bytes must be non-negative int, got {bytes_!r}")

        if pin_file_under_root is not None:
            # Optional: bind the pin to a file already copied into the candidate dir.
            file_path = safe_join(self.root, pin_file_under_root)
            if not file_path.is_file():
                raise ValidationError("PIN_FILE_MISSING", f"pin file not found: {pin_file_under_root}")
            actual_sha = sha256_file(file_path)
            actual_bytes = file_path.stat().st_size
            if actual_sha != sha256 or actual_bytes != bytes_:
                raise ValidationError(
                    "PIN_FILE_MISMATCH",
                    "declared sha256/bytes do not match candidate pin file",
                    {"actual_sha256": actual_sha, "actual_bytes": actual_bytes},
                )

        pin = {
            "type": "pin",
            "source_id": source_id,
            "path_logical": path_logical,
            "sha256": sha256,
            "bytes": bytes_,
            "version": version,
            "layer": layer,
            "fields": fields,
            "crs": crs,
            "same_source_group": same_source_group,
            "license": license,
            "applicability": applicability,
            "registered_at": now_iso(),
        }
        if pin_file_under_root is not None:
            # Record the local binding so sealed verification can re-check
            # the bound source file independently of the pin record.
            pin["pin_file_under_root"] = pin_file_under_root
            pin["pin_file_sha256"] = sha256
        if extra:
            for k, v in extra.items():
                if k not in pin:
                    pin[k] = v
        missing = self.missing_fields(pin)
        pin["status"] = "usable" if not missing else "pending"
        pin["missing_fields"] = missing
        pin["pin_record_sha256"] = canonical_sha256(
            {k: pin[k] for k in PIN_REQUIRED if k in pin}
        )
        self.append_payload(pin)
        self._by_id[source_id] = pin
        return pin

    def get(self, source_id: str) -> dict | None:
        self._refresh()
        return self._by_id.get(source_id)

    def require_usable(self, source_ids) -> list:
        if isinstance(source_ids, str):
            source_ids = [source_ids]
        if not source_ids:
            raise ValidationError("SOURCE_PIN_REQUIRED", "at least one source_pin_id is required")
        pins = []
        for sid in source_ids:
            pin = self._by_id.get(sid)
            if pin is None:
                raise ValidationError("SOURCE_PIN_UNKNOWN", f"source pin not registered: {sid}")
            if pin.get("status") != "usable":
                raise ValidationError(
                    "SOURCE_PIN_PENDING",
                    f"source pin {sid} is pending (missing {pin.get('missing_fields')})",
                )
            pins.append(pin)
        return pins

    def list_pins(self):
        self._refresh()
        return list(self._by_id.values())

    def distinct_source_groups(self, source_ids) -> int:
        groups = set()
        for sid in source_ids:
            pin = self._by_id.get(sid)
            if pin and pin.get("status") == "usable":
                groups.add(pin.get("same_source_group"))
        return len(groups)
