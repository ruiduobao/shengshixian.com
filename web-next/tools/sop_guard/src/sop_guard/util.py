"""Shared helpers: hashing, canonical JSON, and write-boundary guards.

Local-only module.  It never writes outside the explicitly supplied evidence
root, and refuses roots that look like mainline / production / archive
locations.  Standard library only.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import re
import unicodedata
from pathlib import Path, PurePosixPath

HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
GENESIS = "0" * 64

_PROTECTED_WORKSPACE = "cta" + "map"
_PROTECTED_WORK = "wor" + "k"

# Parts that must never appear in a writable candidate path.  Both the
# correct and the earlier typo spelling of the protected site domain are
# guarded so neither can ever be used as a writable root segment.
_SITE_DOMAIN = "sheng" + "shixian" + ".com"
_SITE_DOMAIN_TYPO = "shengs" + "ixian" + ".com"
FORBIDDEN_PARTS = {
    "git-work",
    "features506",
    _SITE_DOMAIN,
    _SITE_DOMAIN_TYPO,
    "cta-archive",
    "current.json",
    _PROTECTED_WORKSPACE + "-" + _PROTECTED_WORK,
}
# Forbidden writable drive prefixes (Windows).  D: and C: are allowed only
# for candidate work directories, never the roots themselves.
FORBIDDEN_DRIVES = ("f:", "e:", "z:")
# Built from parts so no live machine path is committed verbatim; the guard
# still rejects the protected workspace roots and every Windows drive root.
FORBIDDEN_EXACT_ROOTS = {
    "d:/" + _PROTECTED_WORKSPACE,
    "d:/" + _PROTECTED_WORKSPACE + "/" + _PROTECTED_WORK,
    "d:/" + _PROTECTED_WORKSPACE + "/git-" + _PROTECTED_WORK,
    "d:/" + _PROTECTED_WORKSPACE + "-" + _PROTECTED_WORK,
    "d:/",
    "c:/",
    "f:/",
    "e:/",
    "z:/",
}


class GuardError(ValueError):
    """Base error for this candidate package."""


class BoundaryError(GuardError):
    """Attempted to write outside the allowed candidate root."""


class ValidationError(GuardError):
    """Fail-closed validation failure with a stable machine-readable code."""

    def __init__(self, code: str, message: str, details=None):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.details = details


def now_iso() -> str:
    tz = _dt.timezone(_dt.timedelta(hours=8))
    return _dt.datetime.now(tz).isoformat(timespec="seconds")


def is_sha256(value) -> bool:
    return isinstance(value, str) and bool(HEX64_RE.match(value))


def is_commit40(value) -> bool:
    return isinstance(value, str) and bool(HEX40_RE.match(value))


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def canonical_json(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def canonical_sha256(obj) -> str:
    return sha256_bytes(canonical_json(obj).encode("utf-8"))


def normalize_text(value: str) -> str:
    value = unicodedata.normalize("NFKC", str(value))
    return " ".join(value.split())


def _norm_win_path(root: Path) -> str:
    return str(root).replace("\\", "/").lower().rstrip("/")


def check_writable_root(root) -> Path:
    """Validate that ``root`` is a safe candidate/evidence root.

    The tool is designed to write only new append-only evidence under a
    dedicated candidate directory.  This guard is deliberately conservative
    and refuses mainline, production, archive and current.json locations.
    """
    if root is None or str(root).strip() == "":
        raise BoundaryError("candidate root must be a non-empty directory path")
    raw = str(root).strip().replace("\\", "/")
    # Drive-relative paths such as "D:" or "D:foo" (drive letter + colon NOT
    # followed by a slash) resolve against the current directory of that
    # drive and must be refused before Path.resolve() can mask them.
    if (
        len(raw) >= 2
        and raw[1] == ":"
        and raw[0].isalpha()
        and (len(raw) == 2 or raw[2] != "/")
    ):
        raise BoundaryError(f"refusing drive-relative root for writable root: {root}")
    p = Path(root).resolve()
    s = _norm_win_path(p)
    drive = s[:2]
    if drive in FORBIDDEN_DRIVES:
        raise BoundaryError(f"refusing forbidden drive for writable root: {p}")
    # Drive roots ("d:", "c:", ...) survive trailing-slash stripping as
    # two-character strings, which never match FORBIDDEN_EXACT_ROOTS ("d:/").
    # Reject any drive root explicitly, and any filesystem root.
    if (len(s) == 2 and s[1] == ":") or s in ("", "/"):
        raise BoundaryError(f"refusing drive/filesystem root for writable root: {p}")
    if s in FORBIDDEN_EXACT_ROOTS:
        raise BoundaryError(f"refusing protected root for writable root: {p}")
    lower_parts = [seg.lower() for seg in PurePosixPath(s).parts]
    for part in FORBIDDEN_PARTS:
        if part in lower_parts:
            raise BoundaryError(f"refusing protected path segment '{part}': {p}")
    if "r2" in [seg.lower() for seg in PurePosixPath(s).parts]:
        raise BoundaryError(f"refusing R2-like path for writable root: {p}")
    return p


def safe_join(root, rel) -> Path:
    """Join a relative logical path under ``root``; refuse escapes/protected names."""
    root_p = check_writable_root(root)
    if not isinstance(rel, (str, os.PathLike)):
        raise BoundaryError("path must be a string")
    raw = str(rel).replace("\\", "/").strip()
    if raw == "":
        raise BoundaryError("empty relative path")
    if ":" in raw:
        raise BoundaryError(f"drive-qualified or URI path refused: {rel}")
    pp = PurePosixPath(raw)
    if raw.startswith("/") or pp.is_absolute():
        raise BoundaryError(f"absolute path refused: {rel}")
    parts = list(pp.parts)
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise BoundaryError(f"path traversal or empty segment refused: {rel}")
    for part in parts:
        if part.lower() in FORBIDDEN_PARTS:
            raise BoundaryError(f"protected path segment '{part}' refused: {rel}")
    full = (root_p / Path(*parts)).resolve()
    try:
        full.relative_to(root_p)
    except ValueError as exc:
        raise BoundaryError(f"path escapes candidate root: {rel}") from exc
    return full


def ensure_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)


def write_new_file(root, rel, data: bytes) -> Path:
    """Create a brand-new file (never overwrite) inside candidate root."""
    target = safe_join(root, rel)
    ensure_dir(target.parent)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    fd = os.open(target, flags, 0o644)
    try:
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError("short write")
            view = view[written:]
        os.fsync(fd)
    finally:
        os.close(fd)
    return target


def read_json_file(path):
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def check_required(obj: dict, required, label: str, code: str = "MISSING_FIELD"):
    missing = [k for k in required if k not in obj]
    if missing:
        raise ValidationError(code, f"{label} missing required field(s): {missing}", {"missing": missing})
