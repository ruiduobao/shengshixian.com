"""Append-only, hash-chained JSONL store.

Design:
- One JSON object per line, UTF-8, canonical JSON.
- Entry envelope: {"seq": N, "prev": <sha256|GENESIS>, "payload": {...},
  "sha256": sha256(canonical_json({"seq": N, "prev": ..., "payload": ...}))}.
- Only append is possible.  Every append re-verifies the whole existing chain
  first and checks the file size grew by exactly the appended bytes; a tampered
  or truncated log fails closed before any new write.
- Single-writer is assumed and documented; the store never rewrites/truncates.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from .util import (
    GENESIS,
    BoundaryError,
    ValidationError,
    canonical_json,
    check_writable_root,
    ensure_dir,
    safe_join,
    sha256_bytes,
)


def _entry_sha(seq: int, prev: str, payload) -> str:
    return sha256_bytes(
        canonical_json({"seq": seq, "prev": prev, "payload": payload}).encode("utf-8")
    )


class ChainedJsonl:
    """Hash-chained append-only JSONL file.  No update/delete API exists."""

    def __init__(self, path: Path):
        self.path = Path(path)

    def read_raw_lines(self):
        if not self.path.exists():
            return []
        data = self.path.read_bytes()
        if data == b"":
            return []
        if not data.endswith(b"\n"):
            raise ValidationError("JSONL_TRUNCATED", f"{self.path.name} does not end with newline")
        raw_lines = data.split(b"\n")[:-1]
        if any(line == b"" for line in raw_lines):
            raise ValidationError("JSONL_CORRUPT", f"{self.path.name} contains a blank line")
        return raw_lines

    def verify(self):
        """Return verified envelopes or raise fail-closed ValidationError."""
        entries = []
        prev = GENESIS
        for idx, raw in enumerate(self.read_raw_lines(), start=1):
            try:
                obj = json.loads(raw.decode("utf-8"))
            except Exception as exc:
                raise ValidationError("JSONL_CORRUPT", f"line {idx} is not JSON: {exc}") from exc
            if not isinstance(obj, dict):
                raise ValidationError("JSONL_CORRUPT", f"line {idx} is not a JSON object")
            if set(obj.keys()) != {"seq", "prev", "payload", "sha256"}:
                raise ValidationError("JSONL_CORRUPT", f"line {idx} has unexpected envelope keys")
            if obj["seq"] != idx:
                raise ValidationError("JSONL_SEQ_GAP", f"expected seq {idx}, found {obj['seq']!r}")
            if obj["prev"] != prev:
                raise ValidationError("JSONL_CHAIN_BROKEN", f"line {idx} prev mismatch")
            calc = _entry_sha(obj["seq"], obj["prev"], obj["payload"])
            if calc != obj["sha256"]:
                raise ValidationError("JSONL_TAMPERED", f"line {idx} digest mismatch")
            prev = calc
            entries.append(obj)
        return entries

    def append(self, payload, entries=None):
        """Append one payload; returns the new envelope.  Never rewrites."""
        # Re-verify on every append (fail-closed against prior tampering).
        verified = self.verify()
        if entries is not None and len(entries) != len(verified):
            raise ValidationError("JSONL_CONCURRENT_WRITE", "log changed while appending")
        seq = len(verified) + 1
        prev = verified[-1]["sha256"] if verified else GENESIS
        env = {
            "seq": seq,
            "prev": prev,
            "payload": payload,
            "sha256": _entry_sha(seq, prev, payload),
        }
        line = (canonical_json(env) + "\n").encode("utf-8")

        ensure_dir(self.path.parent)
        size_before = self.path.stat().st_size if self.path.exists() else 0
        if not self.path.exists() and size_before != 0:
            raise ValidationError("JSONL_CONCURRENT_WRITE", "log appeared while appending")

        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
        if hasattr(os, "O_BINARY"):
            flags |= os.O_BINARY
        fd = os.open(self.path, flags, 0o644)
        try:
            view = memoryview(line)
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    raise OSError("short write")
                view = view[written:]
            os.fsync(fd)
        finally:
            os.close(fd)

        size_after = self.path.stat().st_size
        if size_after != size_before + len(line):
            raise ValidationError(
                "JSONL_SIZE_MISMATCH",
                f"expected size {size_before + len(line)}, got {size_after}",
            )
        return env


class AppendOnlyStore:
    """Base class binding a ChainedJsonl to a logical path under candidate root."""

    LOGICAL_PATH = "store.jsonl"

    def __init__(self, root):
        self.root = check_writable_root(root)
        self.logical_path = self.LOGICAL_PATH
        self.path = safe_join(self.root, self.logical_path)
        self.log = ChainedJsonl(self.path)

    def entries(self):
        return self.log.verify()

    def append_payload(self, payload):
        # Payloads are nested inside the envelope, so domain keys such as
        # "sha256" are valid there; only forbid a payload replacing the
        # envelope itself.
        if not isinstance(payload, dict):
            raise BoundaryError("payload must be a JSON object")
        return self.log.append(payload)

    def _payloads(self):
        return [e["payload"] for e in self.entries()]

    def last_digest(self) -> str:
        entries = self.entries()
        return entries[-1]["sha256"] if entries else GENESIS
