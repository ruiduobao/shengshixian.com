"""sop_guard: local review-registration tool for CTAmap SOP 2.1/2.6/3.1/4.2.

Status: local evidence registration only, no production write path.
This package registers evidence only.  It deliberately contains no geometry
modification routine, no lineage fanout executor and no publish/rollback path.
"""

from .util import BoundaryError, GuardError, ValidationError, sha256_bytes, sha256_file, canonical_sha256
from .jsonl_store import ChainedJsonl
from .issue_board import IssueBoard
from .screenshot_register import ScreenshotRegister
from .source_pin_registry import SourcePinRegistry
from .audit_ledger import AuditLedger
from .manifest_validator import validate_manifest
from .system import CandidateSystem

__all__ = [
    "BoundaryError",
    "GuardError",
    "ValidationError",
    "sha256_bytes",
    "sha256_file",
    "canonical_sha256",
    "ChainedJsonl",
    "IssueBoard",
    "ScreenshotRegister",
    "SourcePinRegistry",
    "AuditLedger",
    "CandidateSystem",
    "validate_manifest",
]

__version__ = "0.2.1"
