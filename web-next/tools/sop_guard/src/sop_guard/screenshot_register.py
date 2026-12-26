"""ScreenshotRegister: append-only registry of screenshot files and scene metadata
(SOP 2.1, 2.6, 3.1 step 1).

Rules:
- New screenshots are copied (byte-for-byte, new file only) into
  ``evidence/screenshots/<issue_id>/<round>/`` under the candidate root.
- Existing files are never overwritten.  Re-registering identical bytes is
  idempotent and returns the existing record; different bytes at the same
  logical path fail closed.
- The recorded ``screenshot_sha256``/``screenshot_bytes`` always comes from the
  actual file bytes, never from caller-supplied metadata; caller-declared values
  that disagree fail with ``SCREENSHOT_HASH_MISMATCH``.
"""
from __future__ import annotations

import re
from pathlib import Path

from .jsonl_store import AppendOnlyStore
from .util import (
    ValidationError,
    check_required,
    ensure_dir,
    is_sha256,
    now_iso,
    safe_join,
    sha256_bytes,
    write_new_file,
)

SCREENSHOT_ID_RE = re.compile(r"^SCR-[A-Za-z0-9._-]{3,100}$")
ISSUE_ID_RE = re.compile(r"^ISS-\d{8}-\d{3,}$")
ALLOWED_EXT = {".png", ".jpg", ".jpeg", ".webp"}
META_FIELDS = (
    "issue_id",
    "round",
    "page_route",
    "viewport",
    "locale",
    "timezone",
    "locator",
    "expected_match",
    "actual_observed",
    "dom_text_diff",
    "console_errors",
    "network_errors",
    "browser_build",
    "captured_at",
)


class ScreenshotRegister(AppendOnlyStore):
    LOGICAL_PATH = "screenshots.jsonl"

    def __init__(self, root):
        super().__init__(root)
        self._by_id = {}
        self._by_sha_issue_round = {}
        self._by_path = {}
        self._refresh()

    def _refresh(self):
        self._by_id = {}
        self._by_sha_issue_round = {}
        self._by_path = {}
        for p in self._payloads():
            if p.get("type") != "screenshot":
                continue
            self._by_id[p["screenshot_id"]] = p
            self._by_sha_issue_round[(p["screenshot_sha256"], p["issue_id"], p["round"])] = p
            self._by_path[p["path_logical"]] = p

    @staticmethod
    def _ext_for(filename: str) -> str:
        name = filename.replace("\\", "/").rsplit("/", 1)[-1]
        if "." not in name:
            raise ValidationError("BAD_SCREENSHOT_NAME", f"screenshot filename needs an extension: {filename!r}")
        ext = "." + name.rsplit(".", 1)[-1].lower()
        if ext not in ALLOWED_EXT:
            raise ValidationError("BAD_SCREENSHOT_NAME", f"unsupported screenshot extension: {ext}")
        return ext

    @staticmethod
    def _safe_stem(filename: str) -> str:
        name = filename.replace("\\", "/").rsplit("/", 1)[-1]
        stem = name.rsplit(".", 1)[0]
        cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", stem).strip(".-_")
        if not cleaned:
            raise ValidationError("BAD_SCREENSHOT_NAME", f"cannot derive safe name from {filename!r}")
        if len(cleaned) > 80:
            cleaned = cleaned[:80]
        return cleaned

    def logical_path_for(self, issue_id: str, round_: int, filename: str) -> str:
        if not isinstance(issue_id, str) or not ISSUE_ID_RE.match(issue_id):
            raise ValidationError("BAD_ISSUE_ID", f"invalid issue_id {issue_id!r}")
        if not isinstance(round_, int) or round_ < 1:
            raise ValidationError("ROUND_NOT_POSITIVE", "round must be int >= 1")
        ext = self._ext_for(filename)
        stem = self._safe_stem(filename)
        return f"evidence/screenshots/{issue_id}/round-{round_:04d}/{stem}{ext}"

    def register(
        self,
        *,
        issue_id: str,
        round_: int,
        source_file,
        declared_sha256: str | None = None,
        declared_bytes: int | None = None,
        screenshot_id: str | None = None,
        page_route: str = "",
        viewport: str = "",
        locale: str = "",
        timezone: str = "",
        locator: str = "",
        expected_match: str = "",
        actual_observed: str = "",
        dom_text_diff=None,
        console_errors=None,
        network_errors=None,
        browser_build: str | None = None,
        captured_at: str | None = None,
        note: str = "",
    ) -> dict:
        self._refresh()
        if not isinstance(issue_id, str) or not ISSUE_ID_RE.match(issue_id):
            raise ValidationError("BAD_ISSUE_ID", f"invalid issue_id {issue_id!r}")
        if not isinstance(round_, int) or round_ < 1:
            raise ValidationError("ROUND_NOT_POSITIVE", "round must be int >= 1")

        src = Path(source_file)
        if not src.is_file():
            raise ValidationError("SCREENSHOT_SOURCE_MISSING", f"source screenshot not found: {source_file}")
        raw = src.read_bytes()
        if len(raw) == 0:
            raise ValidationError("SCREENSHOT_EMPTY", "screenshot file is empty")
        actual_sha = sha256_bytes(raw)
        actual_bytes = len(raw)

        if declared_sha256 is not None:
            if not is_sha256(declared_sha256):
                raise ValidationError("BAD_SHA256_FIELD", "declared_sha256 must be 64-hex sha256")
            if declared_sha256 != actual_sha:
                raise ValidationError(
                    "SCREENSHOT_HASH_MISMATCH",
                    "declared screenshot sha256 does not match source file bytes",
                    {"actual": actual_sha, "declared": declared_sha256},
                )
        if declared_bytes is not None and declared_bytes != actual_bytes:
            raise ValidationError(
                "SCREENSHOT_HASH_MISMATCH",
                "declared screenshot bytes do not match source file",
                {"actual": actual_bytes, "declared": declared_bytes},
            )

        logical_path = self.logical_path_for(issue_id, round_, src.name)

        # Idempotent duplicate registration: same actual bytes for same issue+round.
        existing = self._by_sha_issue_round.get((actual_sha, issue_id, round_))
        if existing is not None:
            existing_file = safe_join(self.root, existing["path_logical"])
            if not existing_file.is_file() or sha256_bytes(existing_file.read_bytes()) != actual_sha:
                raise ValidationError(
                    "SCREENSHOT_FILE_TAMPERED",
                    f"candidate screenshot file for {existing['screenshot_id']} is missing or changed",
                )
            return existing

        if logical_path in self._by_path:
            raise ValidationError(
                "SCREENSHOT_PATH_CONFLICT",
                f"logical path {logical_path} already registered with different bytes; never overwrite",
            )
        target = safe_join(self.root, logical_path)
        if target.exists():
            # File exists on disk but not registered -> check tamper/partial write.
            on_disk = target.read_bytes()
            if sha256_bytes(on_disk) != actual_sha:
                raise ValidationError(
                    "SCREENSHOT_PATH_CONFLICT",
                    f"existing file at {logical_path} differs from incoming bytes; refusing overwrite",
                )
            raise ValidationError(
                "SCREENSHOT_UNREGISTERED_FILE",
                f"file {logical_path} exists but is not registered; restore from receipt or use new name",
            )

        if screenshot_id is None:
            n = len(self._by_id) + 1
            while f"SCR-{issue_id}-r{round_:02d}-{n:03d}" in self._by_id:
                n += 1
            screenshot_id = f"SCR-{issue_id}-r{round_:02d}-{n:03d}"
        else:
            if not isinstance(screenshot_id, str) or not SCREENSHOT_ID_RE.match(screenshot_id):
                raise ValidationError("BAD_SCREENSHOT_ID", f"invalid screenshot_id {screenshot_id!r}")
            if screenshot_id in self._by_id:
                raise ValidationError("SCREENSHOT_ID_EXISTS", f"screenshot_id already registered: {screenshot_id}")

        # Write new file atomically (O_EXCL), verifying bytes afterwards.
        write_new_file(self.root, logical_path, raw)
        if sha256_bytes(safe_join(self.root, logical_path).read_bytes()) != actual_sha:
            raise ValidationError("SCREENSHOT_WRITE_VERIFY_FAILED", "written screenshot readback mismatch")

        record = {
            "type": "screenshot",
            "screenshot_id": screenshot_id,
            "issue_id": issue_id,
            "round": round_,
            "screenshot_sha256": actual_sha,
            "screenshot_bytes": actual_bytes,
            "path_logical": logical_path,
            "page_route": page_route,
            "viewport": viewport,
            "locale": locale,
            "timezone": timezone,
            "locator": locator,
            "expected_match": expected_match,
            "actual_observed": actual_observed,
            "dom_text_diff": dom_text_diff,
            "console_errors": console_errors,
            "network_errors": network_errors,
            "browser_build": browser_build,
            "captured_at": captured_at,
            "registered_at": now_iso(),
            "note": note,
        }
        self.append_payload(record)
        self._by_id[screenshot_id] = record
        self._by_sha_issue_round[(actual_sha, issue_id, round_)] = record
        self._by_path[logical_path] = record
        return record

    def get(self, screenshot_id: str) -> dict | None:
        self._refresh()
        return self._by_id.get(screenshot_id)

    def list_for_issue(self, issue_id: str):
        self._refresh()
        return [p for p in self._by_id.values() if p["issue_id"] == issue_id]

    def list_all(self):
        self._refresh()
        return list(self._by_id.values())

    def verify_files(self):
        """Re-hash every registered screenshot file against its record."""
        problems = []
        for sid, rec in self._by_id.items():
            path = safe_join(self.root, rec["path_logical"])
            if not path.is_file():
                problems.append({"screenshot_id": sid, "error": "missing_file"})
                continue
            actual = sha256_bytes(path.read_bytes())
            if actual != rec["screenshot_sha256"]:
                problems.append(
                    {"screenshot_id": sid, "error": "sha256_mismatch", "actual": actual, "expected": rec["screenshot_sha256"]}
                )
        if problems:
            raise ValidationError("SCREENSHOT_TAMPERED", "registered screenshot files do not match", problems)
        return True
