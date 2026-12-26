#!/usr/bin/env python3
"""review_cycle.py -- local read-only SOP review-cadence status and an
append-only review ledger for independently verified, applied repair orders.

Sits next to ``run_cli.py`` under ``web-next/tools/sop_guard/`` and bootstraps
the package-relative ``src`` directory itself, so it runs under
``python -I -B`` without PYTHONPATH:

  python -I -B web-next/tools/sop_guard/review_cycle.py status ...
  python -I -B web-next/tools/sop_guard/review_cycle.py open-cycle ...
  python -I -B web-next/tools/sop_guard/review_cycle.py close-cycle ...

Counting model (fail-closed, no invented data):
- The counting unit is one independent repair order identified ONLY by its
  stable ``revision_root`` (project-unique id or its canonical sha256).  The
  canonical root key is ``sha256:<sha256(normalised revision_root)>``; a
  ``revision_root_sha256`` supplied independently must equal that value, and
  raw/sha forms of the same root never double count.
  year/level/feature_id/modification_class are sub-record fields only; they
  are used inside a root as the sub-record dedupe key and NEVER as the
  counting key.
- A root counts 1 only when its whole member group is complete (declared /
  expected members match), every member has a valid latest independent PASS
  (E3/E4, data evidence_class, refined modification_class, differing
  before/after hashes, verified_by, independent_workstation, verified_at,
  source pins), no later FAIL, no stale PASS, no rollback, no source-log
  conflict, AND the change was actually applied to a verified derivative or
  merged derivative (``application_status`` + non-empty ``applied_ref`` +
  ``actual_change_count`` >= 1 or non-empty ``changed_targets``).  A
  candidate with only a PASS flag is excluded.  Formal publication is NOT a
  precondition for counting.
- An entity_id is optional for annual stable unique identity; it is never
  fabricated.  year / level / feature_id and the before/after/nontarget
  snapshots and the actual verdict are always checked.
- Demo/simulated/observation/display-only/unverified/stale/rolled-back rows
  and non-data-task rows (data_task=false, duplicates) are excluded with
  explicit reason codes and never silently dropped.
- Cadence defaults to 30 (configurable).  Verified roots accumulate across
  batches and sessions and are never reset at a boundary.  Cleared coverage
  comes only from an append-only hash-chained ledger re-read on every status
  run and bound to a pinned file sha256 (or a pinned anchor file).
- Cross-batch coverage validity is checked per covered root against that
  root's stored member/evidence snapshot.  Adding unrelated revisions,
  replaying identical rows, or opening new batches never invalidates old
  coverage; only a real change, deletion or rollback inside coverage alerts.
  Other valid cycles are not zeroed when one cycle becomes stale.
- ``status`` is read-only.  ``open-cycle`` / ``close-cycle`` only append to the
  local ledger; they never edit any SOP document.  ``close-cycle`` (clear)
  re-verifies the underlying inputs and coverage first, requires real SOP
  before/after files, a passing test-results file bound to the new SOP digest,
  and a pinned independent review receipt that binds the coverage IDs, SOP
  digests, improvements, test evidence and snapshot.  Self-reported strings
  alone cannot clear a cycle.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import re
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_SRC = _HERE / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from sop_guard.issue_board import (  # noqa: E402
    DATA_EVIDENCE_CLASSES,
    NONTARGET_CHECK_KEYS,
    REFINED_MODIFICATION_CLASSES,
)
from sop_guard.jsonl_store import ChainedJsonl  # noqa: E402
from sop_guard.system import CandidateSystem  # noqa: E402
from sop_guard.util import (  # noqa: E402
    BoundaryError,
    ValidationError,
    canonical_json,
    canonical_sha256,
    check_writable_root,
    ensure_dir,
    is_sha256,
    now_iso,
    safe_join,
    sha256_bytes,
    sha256_file,
    write_new_file,
)

STATUS_SCHEMA = "ctamap.sop.review-cycle.status.v1"
LEDGER_SCHEMA = "ctamap.sop.review-cycle.ledger.v1"
ANCHOR_SCHEMA = "ctamap.sop.review-cycle.ledger-anchor.v1"
ROOT_SCHEMA = "ctamap.sop.review-cycle.revision-root.v1"
MEMBER_SCHEMA = "ctamap.sop.review-cycle.revision-member.v1"
LEGACY_V1_SCHEMA = "ctamap.sop.review-cycle.revision.v1"
ACCEPTED_REV_SCHEMAS = {ROOT_SCHEMA, MEMBER_SCHEMA, LEGACY_V1_SCHEMA}
REVISION_MAP_SCHEMA = "ctamap.sop.review-cycle.revision-map.v1"
CLOSE_RECEIPT_SCHEMA = "ctamap.sop.review-cycle.close-review-receipt.v1"
TEST_EVIDENCE_SCHEMA = "ctamap.sop.review-cycle.test-evidence.v1"
DEFAULT_CADENCE = 30
VALID_STRENGTHS = ("E3_cross_source_or_official_chain", "E4_independent_reverification")
INVALID_EVIDENCE_CLASSES = ("display_only", "cache/propagation", "unknown")
EXCLUDED_ORIGINS = {
    "demo": "DEMO_OR_SIMULATED",
    "simulated": "DEMO_OR_SIMULATED",
    "synthetic": "DEMO_OR_SIMULATED",
    "observation": "OBSERVATION_OR_DISPLAY_ONLY",
    "observed": "OBSERVATION_OR_DISPLAY_ONLY",
    "observation_only": "OBSERVATION_OR_DISPLAY_ONLY",
    "display_only": "OBSERVATION_OR_DISPLAY_ONLY",
}
APPLIED_STATUSES = (
    "applied_to_verified_derivative",
    "applied_to_merged_derivative",
    "merged_to_verified_derivative",
    "applied",
    "merged",
    "published",
)
NOT_APPLIED_STATUSES = (
    "candidate",
    "candidate_only",
    "proposed",
    "pending_apply",
    "not_applied",
    "rejected",
    "withdrawn",
    "reverted",
)
# entity_id is intentionally NOT required: an annual stable identity
# (year, level, feature_id, modification_class) is acceptable; a missing
# entity_id is stored as null and never fabricated.
REQUIRED_MEMBER_FIELDS = (
    "year", "level", "feature_id", "modification_class",
    "evidence_class", "evidence_strength", "verdict", "round",
    "independently_verified", "review_id", "verified_by",
    "independent_workstation", "verified_at", "before_sha", "after_sha",
    "nontarget_sha", "source_pin_ids", "application_status", "applied_ref",
    "actual_change_count",
)
MEMBER_CRITICAL = tuple(
    list(REQUIRED_MEMBER_FIELDS)
    + [
        "entity_id", "severity", "derived_groups_count", "stale", "rollback_ref",
        "rolled_back", "origin", "changed_targets", "data_task", "is_duplicate",
    ]
)
OPTIONAL_CRITICAL = {
    "origin", "changed_targets", "severity", "derived_groups_count", "entity_id",
}
LEDGER_ENTRY_TYPES = {"cycle_open", "cycle_close"}
SEVERITIES = ("SEV-1", "SEV-2", "SEV-3", "INFO", "HOLD")
CYCLE_ID_RE = re.compile(r"^CYCLE-[A-Za-z0-9._-]{3,120}$")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


class ReviewCycleError(Exception):
    """Fail-closed error with a stable machine-readable code."""

    def __init__(self, code, message, details=None):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.details = details

    def as_dict(self):
        return {"code": self.code, "message": self.message, "details": self.details}


def _err(code, message, **extra):
    d = {"code": code, "message": message}
    d.update(extra)
    return d


def _is_str(v):
    return isinstance(v, str) and v.strip() != ""


def _norm(v):
    return " ".join(str(v).split())


def _parse_ts(value):
    if not _is_str(value):
        return None
    s = value.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(s)
    except Exception:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone(dt.timedelta(hours=8)))
    return parsed


def _duration(submitted_at, verified_at):
    a = _parse_ts(submitted_at)
    b = _parse_ts(verified_at)
    if a is None or b is None:
        return None
    sec = (b - a).total_seconds()
    return sec if sec >= 0 else None


# ============================================================== canonical keys
def _canonical_root_sha(raw):
    """Canonical sha256 for a stable revision_root id.

    Protocol: revision_root_sha256, when supplied, must equal
    sha256(utf-8(normalised revision_root)).
    """
    norm = _norm(raw)
    if norm.startswith("sha256:") and HEX64_RE.match(norm[7:]):
        return norm[7:]
    if HEX64_RE.match(norm):
        return norm
    return sha256_bytes(norm.encode("utf-8"))


def _root_key(row):
    """Return (canonical_key, raw_alias, errors).

    The key is ONLY the stable revision_root or its canonical sha256:
    ``sha256:<sha>``.  Raw and SHA forms unify to the same key; if both are
    present and disagree the row fails closed.
    """
    errors = []
    raw = row.get("revision_root", row.get("root", row.get("root_key")))
    sha = row.get("revision_root_sha256")
    raw_norm = _norm(raw) if _is_str(raw) else None
    sha_val = None
    if sha is not None:
        if not is_sha256(sha):
            errors.append(_err("BAD_REVISION_ROOT_SHA256", "revision_root_sha256 must be 64-hex lowercase"))
        else:
            sha_val = sha
    if raw_norm is not None:
        computed = _canonical_root_sha(raw_norm)
        if sha_val is not None and sha_val != computed:
            errors.append(_err(
                "REVISION_ROOT_KEY_INCONSISTENT",
                "revision_root_sha256 must equal sha256(normalised revision_root) and match the raw root",
                revision_root=raw_norm, computed_sha256=computed, provided_sha256=sha_val,
            ))
        elif sha_val is None:
            sha_val = computed
    if sha_val is None:
        if raw_norm is None:
            errors.append(_err("MISSING_REVISION_ROOT", "record has no stable revision_root (or revision_root_sha256)"))
        return None, raw_norm, errors
    return "sha256:" + sha_val, raw_norm, errors


def _member_key(root_key, m):
    payload = {
        "revision_root": root_key,
        "year": m.get("year"),
        "level": m.get("level"),
        "feature_id": m.get("feature_id"),
        "modification_class": m.get("modification_class"),
    }
    return sha256_bytes(canonical_json(payload).encode("utf-8"))


def _as_str_list(v):
    if v is None:
        return []
    if isinstance(v, list):
        return [x for x in v if _is_str(x)]
    if _is_str(v):
        return [v]
    return []


# ============================================================== member parsing
def _normalize_member(raw, origin_from_root=None, root_app=None):
    """Validate + normalize one member.  Returns (member, errors)."""
    errs = []
    if not isinstance(raw, dict):
        return None, [_err("MEMBER_NOT_OBJECT", "member must be a JSON object")]
    r = dict(raw)
    if root_app:
        for k, v in root_app.items():
            # Explicit null on a member is an unknown/not-applied field, not
            # permission to inherit a root-level assertion.
            if k not in r:
                r[k] = v
    m = {}
    for k in REQUIRED_MEMBER_FIELDS:
        if k not in r:
            errs.append(_err("MEMBER_MISSING_FIELD", f"member missing required field {k}", field=k))
    year = r.get("year")
    if "year" in r and (not isinstance(year, int) or isinstance(year, bool)):
        errs.append(_err("BAD_MEMBER_FIELD", "year must be int", field="year"))
    m["year"] = year
    # entity_id: optional; null/absent is allowed and never fabricated.
    ent = r.get("entity_id")
    if ent is not None and not _is_str(ent):
        errs.append(_err("BAD_MEMBER_FIELD", "entity_id must be non-empty string or null", field="entity_id"))
    m["entity_id"] = _norm(ent) if _is_str(ent) else None

    for k in (
        "level", "feature_id", "modification_class", "evidence_class",
        "evidence_strength", "verdict", "review_id", "verified_by",
        "independent_workstation", "verified_at",
    ):
        v = r.get(k)
        if k in r and not _is_str(v):
            errs.append(_err("BAD_MEMBER_FIELD", f"{k} must be non-empty string", field=k))
        m[k] = _norm(v) if isinstance(v, str) else v
    if m.get("verdict") is not None and m["verdict"] not in ("PASS", "FAIL"):
        errs.append(_err("BAD_MEMBER_FIELD", "verdict must be PASS or FAIL", field="verdict"))
    if m.get("verified_at") is not None and _parse_ts(m["verified_at"]) is None:
        errs.append(_err("BAD_MEMBER_FIELD", "verified_at must be an ISO timestamp (no invented time)", field="verified_at"))
    if m.get("feature_id") is not None and m["feature_id"] == "":
        errs.append(_err("BAD_MEMBER_FIELD", "feature_id must be non-empty", field="feature_id"))
    if m.get("modification_class") is not None and m["modification_class"] not in REFINED_MODIFICATION_CLASSES:
        errs.append(_err("BAD_MEMBER_FIELD", "modification_class is not a refined class", field="modification_class"))
    if m.get("evidence_class") is not None and m["evidence_class"] not in (
        "display_only", "cache/propagation", "public_field_mismatch",
        "source_geometry_error", "source_attribute_error", "parent_relation_error", "unknown",
    ):
        errs.append(_err("BAD_MEMBER_FIELD", "evidence_class is not recognised", field="evidence_class"))
    # round: historical archive import branch -- unconfirmed old records carry
    # round=null and MUST stay null (never fabricated as round 1).  Evidence
    # rows always supply a real int round.  A non-null value must be int >= 1.
    rnd = r.get("round")
    if rnd is not None and not (isinstance(rnd, int) and not isinstance(rnd, bool) and rnd >= 1):
        errs.append(_err("BAD_MEMBER_FIELD", "round must be int >= 1 or null (unconfirmed archive)", field="round"))
    m["round"] = rnd
    iv = r.get("independently_verified")
    if "independently_verified" in r and not isinstance(iv, bool):
        errs.append(_err("BAD_MEMBER_FIELD", "independently_verified must be boolean", field="independently_verified"))
    m["independently_verified"] = iv
    for k in ("before_sha", "after_sha", "nontarget_sha"):
        v = r.get(k)
        if k in r and not is_sha256(v):
            errs.append(_err("BAD_MEMBER_FIELD", f"{k} must be 64-hex lowercase sha256", field=k))
        m[k] = v
    if is_sha256(r.get("before_sha")) and r.get("before_sha") == r.get("after_sha"):
        errs.append(_err("BAD_MEMBER_FIELD", "before_sha and after_sha must differ"))
    pins = r.get("source_pin_ids")
    if not isinstance(pins, list) or not pins or not all(_is_str(x) for x in pins) or len(set(pins)) != len(pins):
        errs.append(_err("BAD_MEMBER_FIELD", "source_pin_ids must be a non-empty list of unique strings", field="source_pin_ids"))
        pins = []
    m["source_pin_ids"] = pins
    # optional strength fields
    sev = r.get("severity") or r.get("severity_after_triage") or r.get("severity_final")
    if sev is not None and sev not in SEVERITIES:
        errs.append(_err("BAD_MEMBER_FIELD", "severity is invalid", field="severity"))
    m["severity"] = sev
    dg = r.get("derived_groups_count")
    if dg is not None and not (isinstance(dg, int) and not isinstance(dg, bool) and dg >= 1):
        errs.append(_err("BAD_MEMBER_FIELD", "derived_groups_count must be int >= 1", field="derived_groups_count"))
        dg = None
    m["derived_groups_count"] = dg
    if sev in ("SEV-1", "SEV-2") and not (isinstance(dg, int) and dg >= 2):
        errs.append(_err("BAD_MEMBER_FIELD", "SEV-1/2 member requires derived_groups_count >= 2", field="derived_groups_count"))
    # application evidence (real change actually applied to derivative or merged)
    app = r.get("application_status")
    if app not in APPLIED_STATUSES and app not in NOT_APPLIED_STATUSES:
        errs.append(_err("BAD_MEMBER_FIELD", "application_status must be an applied or not-applied status", field="application_status"))
    m["application_status"] = app
    aref = r.get("applied_ref")
    if aref is not None and not _is_str(aref):
        errs.append(_err("BAD_MEMBER_FIELD", "applied_ref must be non-empty string or null", field="applied_ref"))
    m["applied_ref"] = _norm(aref) if isinstance(aref, str) else aref
    acc = r.get("actual_change_count")
    if acc is not None and not (isinstance(acc, int) and not isinstance(acc, bool) and acc >= 0):
        errs.append(_err("BAD_MEMBER_FIELD", "actual_change_count must be int >= 0 or null", field="actual_change_count"))
        acc = None
    m["actual_change_count"] = acc
    cts = r.get("changed_targets")
    if cts is not None and not isinstance(cts, list):
        errs.append(_err("BAD_MEMBER_FIELD", "changed_targets must be a list", field="changed_targets"))
        cts = None
    m["changed_targets"] = cts
    # non-data-task flags must not be silently dropped
    for flag in ("data_task", "is_duplicate"):
        v = r.get(flag)
        if v is not None and not isinstance(v, bool):
            errs.append(_err("BAD_MEMBER_FIELD", f"{flag} must be boolean", field=flag))
        m[flag] = v if isinstance(v, bool) else None
    # independent-review identity fields (optional in historical rows, checked in evidence rows)
    for k in ("author_workstation", "author_slot", "reviewer_slot"):
        v = r.get(k)
        if v is not None and not _is_str(v):
            errs.append(_err("BAD_MEMBER_FIELD", f"{k} must be non-empty string", field=k))
        m[k] = _norm(v) if _is_str(v) else None
    # identity namespace / explicit application batch / rework provenance (optional;
    # never invented when absent).
    for k in ("identity_namespace", "identity_key_type", "identity_key", "rework_classification"):
        v = r.get(k)
        if v is not None and not _is_str(v):
            errs.append(_err("BAD_MEMBER_FIELD", f"{k} must be non-empty string", field=k))
        m[k] = _norm(v) if _is_str(v) else None
    bid = r.get("application_batch_id", r.get("apply_batch_id"))
    if bid is not None and not _is_str(bid):
        errs.append(_err("BAD_MEMBER_FIELD", "application_batch_id must be non-empty string or null",
                         field="application_batch_id"))
    m["application_batch_id"] = _norm(bid) if _is_str(bid) else None
    for flag in ("data_rework", "verifier_script_rework"):
        v = r.get(flag)
        if v is not None and not isinstance(v, bool):
            errs.append(_err("BAD_MEMBER_FIELD", f"{flag} must be boolean", field=flag))
        m[flag] = v if isinstance(v, bool) else None
    # flags
    m["stale"] = bool(
        r.get("stale") is True or r.get("pass_stale") is True or r.get("old_pass") is True
        or r.get("superseded_by_review_id") or r.get("superseded_by_verification") is True
    )
    m["rollback_ref"] = r.get("rollback_ref")
    m["rolled_back"] = bool(r.get("rolled_back") is True)
    origin = r.get("origin") if r.get("origin") is not None else origin_from_root
    if origin is None and isinstance(r.get("source"), str):
        origin = r.get("source")
    m["origin"] = _norm(origin).lower() if isinstance(origin, str) else origin
    for flag in ("demo", "simulated", "synthetic", "observed_only", "observation_only", "observation"):
        if r.get(flag) is True:
            m["origin"] = "synthetic" if flag == "synthetic" else flag
    # attempts / first pass / reasons.  No attempt count or first-pass value is
    # invented when the input does not carry one.
    attempts = r.get("review_attempts")
    if attempts is not None and not (isinstance(attempts, int) and not isinstance(attempts, bool) and attempts >= 1):
        errs.append(_err("BAD_MEMBER_FIELD", "review_attempts must be int >= 1"))
        attempts = None
    fail_count = r.get("review_fail_count")
    if fail_count is not None and not (isinstance(fail_count, int) and not isinstance(fail_count, bool) and fail_count >= 0):
        errs.append(_err("BAD_MEMBER_FIELD", "review_fail_count must be int >= 0"))
        fail_count = None
    m["review_attempts"] = attempts
    m["review_fail_count"] = fail_count
    fp = r.get("first_pass")
    if fp is not None and not isinstance(fp, bool):
        errs.append(_err("BAD_MEMBER_FIELD", "first_pass must be boolean"))
        fp = None
    if isinstance(fp, bool):
        m["first_pass"] = fp
    elif attempts is not None and fail_count == 0:
        # With an exhaustive explicitly recorded zero FAIL count, every
        # recorded review passed; duplicate PASS re-verification does not turn
        # the original first pass into a failure.
        m["first_pass"] = True
    else:
        # Counts alone do not reveal whether a later FAIL came after a first
        # PASS; require explicit first_pass or the actual first review event.
        m["first_pass"] = None
    sub = r.get("submitted_at")
    if sub is not None:
        if not isinstance(sub, str) or _parse_ts(sub) is None:
            errs.append(_err("BAD_MEMBER_FIELD", "submitted_at must be null or an ISO timestamp", field="submitted_at"))
            sub = None
        else:
            sub = sub.strip()
    m["submitted_at"] = sub
    m["verified_at"] = m.get("verified_at")
    m["rework_reasons_recorded"] = any(k in r for k in ("rework_reason", "rework_reasons", "fail_reasons"))
    m["rework_reasons"] = sorted({_norm(x) for x in (
        _as_str_list(r.get("rework_reason"))
        + _as_str_list(r.get("rework_reasons"))
        + _as_str_list(r.get("fail_reasons"))
    )})
    m["missed_check_reasons_recorded"] = any(k in r for k in ("missed_check_reason", "missed_check_reasons"))
    m["missed_check_reasons"] = sorted({_norm(x) for x in (
        _as_str_list(r.get("missed_check_reason"))
        + _as_str_list(r.get("missed_check_reasons"))
    )})
    m["duration_seconds"] = _duration(m.get("submitted_at"), m.get("verified_at"))
    return m, errs


# =============================================================== history parse
def _row_origin_flags(row):
    flags = set()
    for flag in ("demo", "simulated", "synthetic", "observed_only", "observation_only", "observation"):
        if row.get(flag) is True:
            flags.add(EXCLUDED_ORIGINS.get(flag, "DEMO_OR_SIMULATED"))
    origin = row.get("origin")
    if isinstance(origin, str) and origin.strip().lower() in EXCLUDED_ORIGINS:
        flags.add(EXCLUDED_ORIGINS[origin.strip().lower()])
    return flags


def _new_view(root_key):
    return {
        "root_key": root_key,
        "revision_root_alias": None,
        "members": {},
        "declared_member_count": None,
        "expected_members": None,
        "root_application": {},
        "errors": [],
        "origin_flags": set(),
        "rollback_refs": [],
        "rolled_back": False,
        "non_data_task": False,
        "conflict_alert": False,
        "first_seen_order": None,
        "first_qualified_order": None,
        "retired": False,
        "supersedes": [],
        "superseded_by": [],
    }


def _root_level_application(row):
    """Root-level application declaration (only called for actual root rows).

    ``actual_change_count`` / ``changed_targets`` here are ROOT AGGREGATES,
    never per-member defaults; they must not be copied into each member.
    """
    out = {}
    for k in ("application_status", "applied_ref", "actual_change_count", "changed_targets",
              "severity", "derived_groups_count"):
        if k in row and row.get(k) is not None:
            out[k] = row[k]
    return out


def _member_defaults_from_root(root_app):
    """Only status/ref defaults (and strength metadata) may default onto a
    member that omitted them.  Root aggregate change counts/targets never do."""
    if not root_app:
        return None
    out = {}
    for k in ("application_status", "applied_ref", "severity", "derived_groups_count"):
        if k in root_app and root_app.get(k) is not None:
            out[k] = root_app[k]
    return out or None


RETIRED_STATUS_VALUES = {
    "retired", "retired_joint_root", "retired_superseded_batch_mapping_only",
    "superseded", "superseded_retired", "deprecated", "archived", "inactive",
}


def _str_refs(v):
    if _is_str(v):
        return [_norm(v)]
    if isinstance(v, list):
        return [_norm(x) for x in v if _is_str(x)]
    return []


def _collect_root_lifecycle(view, row):
    """Collect explicit retirement/supersession declarations from a row.
    These are the only proof used to prefer a new root over a retired joint
    root; absent proof is handled as an ambiguity diagnostic, never guessed."""
    for flag in ("retired", "is_retired", "superseded", "deprecated",
                 "retired_joint_root", "retired_root"):
        if row.get(flag) is True:
            view["retired"] = True
    for k in ("root_status", "revision_status", "lifecycle", "root_lifecycle", "counting_status", "status"):
        v = row.get(k)
        if _is_str(v) and v.strip().lower() in RETIRED_STATUS_VALUES:
            view["retired"] = True
    for k in ("superseded_by", "retired_by", "replaced_by"):
        refs = _str_refs(row.get(k))
        if refs:
            view["retired"] = True
            view["superseded_by"].extend(refs)
    for k in ("supersedes", "replaces", "retired_roots", "superseded_roots", "retires",
              "batch_parent_revision_root_retired"):
        refs = _str_refs(row.get(k))
        if refs:
            view["supersedes"].extend(refs)


def _member_has_application(m, root_aggregate=None):
    if not (m.get("application_status") in APPLIED_STATUSES and _is_str(m.get("applied_ref"))):
        return False
    acc = m.get("actual_change_count")
    if isinstance(acc, int) and not isinstance(acc, bool):
        return acc >= 1
    targets = m.get("changed_targets")
    if isinstance(targets, list):
        return len(targets) >= 1
    # A verified positive root total can establish change scale when per-member
    # counts are genuinely unavailable, while status/ref remain member-bound.
    # It cannot override an explicit zero/empty target list or a candidate.
    return isinstance(root_aggregate, int) and not isinstance(root_aggregate, bool) and root_aggregate >= 1


def _critical_diff(a, b):
    """Compare two member records.  Optional fields are wildcard when either
    side is absent; application statuses are compared by applied class."""
    for k in MEMBER_CRITICAL:
        va, vb = a.get(k), b.get(k)
        if k in OPTIONAL_CRITICAL and (va is None or vb is None):
            continue
        if k == "application_status":
            ca = "applied" if va in APPLIED_STATUSES else ("not_applied" if va in NOT_APPLIED_STATUSES else va)
            cb = "applied" if vb in APPLIED_STATUSES else ("not_applied" if vb in NOT_APPLIED_STATUSES else vb)
            if ca != cb:
                return True
            continue
        if k == "source_pin_ids" and isinstance(va, list) and isinstance(vb, list):
            if sorted(va) != sorted(vb):
                return True
            continue
        if va != vb:
            return True
    return False


def _apply_member(view, raw, origin_from_root=None, root_app=None):
    m, errs = _normalize_member(raw, origin_from_root=origin_from_root, root_app=root_app)
    if errs:
        view["errors"].extend(errs)
    if m is None:
        return
    if m.get("origin") in EXCLUDED_ORIGINS:
        view["origin_flags"].add(EXCLUDED_ORIGINS[m["origin"]])
    if m.get("rollback_ref"):
        view["rollback_refs"].append(str(m["rollback_ref"]))
    if m.get("rolled_back"):
        view["rolled_back"] = True
    rk = view["root_key"]
    mk = _member_key(rk, m)
    if mk in view["members"]:
        prev = view["members"][mk]
        if _critical_diff(prev, m):
            view["errors"].append(_err("DUPLICATE_MEMBER_CONFLICT",
                                       "same member repeated with different evidence/review state",
                                       prev_review_id=prev.get("review_id"), review_id=m.get("review_id")))
            if (m.get("verdict") == "FAIL" or m.get("rolled_back") or m.get("rollback_ref")
                    or m.get("stale") or m.get("is_duplicate") is True):
                view["conflict_alert"] = True
        return
    view["members"][mk] = m


def _ingest_rows(rows, source, source_rank=0):
    """Turn raw history/evidence rows into per-root views for one source.
    Returns (views, top_errors, duplicates_skipped).

    Registration order is the pinned first-occurrence row order per source
    (never a timestamp); replaying the same root later never reorders it.
    """
    views = {}
    top_errors = []
    dups = 0
    for idx, row in enumerate(rows):
        if not isinstance(row, dict):
            top_errors.append(_err("HISTORY_ROW_NOT_OBJECT", f"row {idx} is not an object"))
            continue
        schema = row.get("schema")
        if schema is not None and schema not in ACCEPTED_REV_SCHEMAS:
            top_errors.append(_err("HISTORY_ROW_SCHEMA_UNSUPPORTED", f"row {idx} unsupported schema {schema!r}"))
            continue
        rkey, ralias, rerrs = _root_key(row)
        if rerrs:
            top_errors.extend(rerrs)
            continue
        if rkey not in views:
            views[rkey] = _new_view(rkey)
        view = views[rkey]
        order_tuple = [source_rank, idx]
        if view["first_seen_order"] is None or tuple(order_tuple) < tuple(view["first_seen_order"]):
            view["first_seen_order"] = order_tuple
        if ralias and view["revision_root_alias"] is None:
            view["revision_root_alias"] = ralias
        _collect_root_lifecycle(view, row)
        view["origin_flags"].update(_row_origin_flags(row))
        if row.get("data_task") is False or row.get("is_duplicate") is True:
            view["non_data_task"] = True
        if row.get("rollback_ref"):
            view["rollback_refs"].append(str(row["rollback_ref"]))
        if row.get("rolled_back") is True:
            view["rolled_back"] = True
        dmc = row.get("declared_member_count")
        if dmc is not None:
            if not (isinstance(dmc, int) and not isinstance(dmc, bool) and dmc >= 1):
                view["errors"].append(_err("BAD_DECLARED_MEMBER_COUNT", "declared_member_count must be int >= 1"))
            elif view["declared_member_count"] is None:
                view["declared_member_count"] = dmc
            elif view["declared_member_count"] != dmc:
                view["errors"].append(_err("DECLARED_MEMBER_COUNT_CONFLICT", "declared_member_count differs within one source"))
        exp = row.get("expected_members")
        if exp is not None:
            if not isinstance(exp, list) or not exp or not all(isinstance(x, dict) for x in exp):
                view["errors"].append(_err("BAD_EXPECTED_MEMBERS", "expected_members must be a non-empty list of objects"))
            else:
                if view["expected_members"] is None:
                    view["expected_members"] = exp
                elif canonical_json(view["expected_members"]) != canonical_json(exp):
                    view["errors"].append(_err("EXPECTED_MEMBERS_CONFLICT", "expected_members differs within one source"))
        rtype = row.get("type") or row.get("kind")
        members = row.get("members") if isinstance(row.get("members"), list) else None
        is_root_row = (members is not None) or (rtype in ("revision_root", "root"))
        origin = row.get("origin") if isinstance(row.get("origin"), str) else None
        # IMPORTANT: flat revision-member.v1 / legacy rows carry per-member
        # application fields (e.g. distinct applied_ref/count).  Those are
        # MEMBER declarations, not root-level declarations, and must never be
        # compared as a root declaration across different members.
        app = _root_level_application(row) if is_root_row else {}
        if app:
            if view["root_application"] and canonical_json(view["root_application"]) != canonical_json(app):
                view["errors"].append(_err("ROOT_APPLICATION_CONFLICT", "root-level application fields differ within one source"))
            else:
                view["root_application"] = app
        defaults = _member_defaults_from_root(app)
        if is_root_row:
            if members is not None:
                if not members:
                    view["errors"].append(_err("NO_MEMBERS", "revision_root declares an empty members list"))
                for mraw in members:
                    _apply_member(view, mraw, origin_from_root=origin, root_app=defaults)
            else:
                view["errors"].append(_err("NO_MEMBERS", "revision_root row has no members list"))
        else:
            _apply_member(view, row, origin_from_root=origin, root_app=None)
        # The first point where the declared group is complete and every
        # recorded member meets the local eligibility checks. This is a row
        # position in the pinned input, never an event timestamp.
        if view["first_qualified_order"] is None and view["members"] and not view["errors"]:
            vm = list(view["members"].values())
            declared = view["declared_member_count"]
            expected = _expected_member_set(view["expected_members"]) if view["expected_members"] else None
            actual = {_member_matches_expected(m) for m in vm}
            aggregate = view["root_application"].get("actual_change_count")
            if (not view["origin_flags"] and not view["non_data_task"] and not view["rolled_back"]
                    and not view["rollback_refs"] and (declared is None or declared == len(vm))
                    and (expected is None or expected == actual)
                    and all(_member_reason(m, aggregate) is None for m in vm)):
                view["first_qualified_order"] = order_tuple
    return views, top_errors, dups


# ============================================================ root classification
def _expected_member_set(exp):
    keys = set()
    for e in exp or []:
        if not isinstance(e, dict):
            return None
        sub = {k: e.get(k) for k in ("year", "level", "feature_id", "modification_class")}
        if not (isinstance(sub["year"], int) and not isinstance(sub["year"], bool)
                and _is_str(sub["level"]) and _is_str(sub["feature_id"])
                and _is_str(sub["modification_class"])):
            return None
        key = canonical_json(sub)
        if key in keys:
            return None
        keys.add(key)
    return keys


def _member_matches_expected(m):
    return canonical_json({k: m.get(k) for k in ("year", "level", "feature_id", "modification_class")})


def _member_reason(m, root_aggregate=None):
    if m.get("origin") in EXCLUDED_ORIGINS:
        return EXCLUDED_ORIGINS[m["origin"]]
    if m.get("stale"):
        return "STALE_PASS"
    if m.get("rollback_ref") or m.get("rolled_back"):
        return "ROLLED_BACK"
    if m.get("is_duplicate") is True:
        return "DUPLICATE_NOT_A_DATA_TASK"
    if m.get("data_task") is False:
        return "NON_DATA_TASK"
    if m.get("evidence_class") in INVALID_EVIDENCE_CLASSES:
        return "OBSERVATION_OR_DISPLAY_ONLY"
    if m.get("modification_class") in (None, "none", "unknown"):
        return "UNRESOLVED_MODIFICATION_CLASS"
    if m.get("verdict") == "FAIL":
        return "LATER_FAIL"
    if m.get("verdict") != "PASS":
        return "MEMBER_NOT_VERIFIED"
    if m.get("independently_verified") is not True:
        return "MEMBER_NOT_VERIFIED"
    aw = m.get("author_workstation")
    iw = m.get("independent_workstation")
    if aw and iw and _norm(aw).replace("\\", "/").lower() == _norm(iw).replace("\\", "/").lower():
        return "SELF_REVIEW_NOT_INDEPENDENT"
    if m.get("author_slot") and m.get("reviewer_slot") and _norm(m["author_slot"]) == _norm(m["reviewer_slot"]):
        return "SELF_REVIEW_NOT_INDEPENDENT"
    if m.get("evidence_strength") not in VALID_STRENGTHS:
        return "EVIDENCE_STRENGTH_NOT_INDEPENDENT"
    if not _member_has_application(m, root_aggregate=root_aggregate):
        return "NOT_APPLIED_OR_CANDIDATE_ONLY"
    return None


def _severe_rework(m):
    if m.get("verifier_script_rework") is True and m.get("data_rework") is False:
        return False
    attempts = m.get("review_attempts")
    fails = m.get("review_fail_count")
    if isinstance(attempts, int) and attempts >= 3:
        return True
    if isinstance(fails, int) and fails >= 2:
        return True
    if m.get("severity") in ("SEV-1", "SEV-2") and isinstance(fails, int) and fails >= 1:
        return True
    return False


def _classify_roots(views_by_source):
    first_seen_by_key = {}
    for vs in views_by_source.values():
        for k, v in vs.items():
            fs = v.get("first_qualified_order") or v.get("first_seen_order")
            if fs is not None and (k not in first_seen_by_key or tuple(fs) < tuple(first_seen_by_key[k])):
                first_seen_by_key[k] = list(fs)
    all_keys = sorted(
        {k for vs in views_by_source.values() for k in vs},
        key=lambda k: (tuple(first_seen_by_key.get(k, [999999, 999999])), k),
    )
    events = []
    for root_key in all_keys:
        per_source = {s: vs[root_key] for s, vs in views_by_source.items() if root_key in vs}
        sources = sorted(per_source)
        origin_flags = set()
        rollbacks = []
        rolled_back = False
        non_data_task = False
        conflict_alert = False
        retired = False
        supersedes = []
        superseded_by = []
        first_seen_order = first_seen_by_key.get(root_key)
        errors = []
        aliases = set()
        declared_vals = set()
        expected_sets = []
        members = {}
        source_members = {}
        root_app = {}
        root_application_conflict = False
        for s, v in per_source.items():
            origin_flags.update(v["origin_flags"])
            rollbacks.extend(v["rollback_refs"])
            rolled_back = rolled_back or v["rolled_back"]
            non_data_task = non_data_task or v.get("non_data_task", False)
            conflict_alert = conflict_alert or v.get("conflict_alert", False)
            retired = retired or bool(v.get("retired"))
            supersedes.extend(v.get("supersedes") or [])
            superseded_by.extend(v.get("superseded_by") or [])
            errors.extend(v["errors"])
            if v.get("revision_root_alias"):
                aliases.add(v["revision_root_alias"])
            if v["declared_member_count"] is not None:
                declared_vals.add(v["declared_member_count"])
            if v["expected_members"] is not None:
                es = _expected_member_set(v["expected_members"])
                if es is None:
                    errors.append(_err("BAD_EXPECTED_MEMBERS", "expected_members entries are invalid"))
                else:
                    expected_sets.append(es)
            if v["root_application"]:
                if root_app and canonical_json(root_app) != canonical_json(v["root_application"]):
                    errors.append(_err("ROOT_APPLICATION_CONFLICT", "sources declare different root-level application fields"))
                    root_application_conflict = True
                else:
                    root_app = v["root_application"]
            source_members[s] = dict(v["members"])
            for mk, m in v["members"].items():
                if mk not in members:
                    members[mk] = m
        # Member defaults were applied only when fields were absent during
        # normalization; never override explicit null or copy root aggregates.
        # cross-source conflicts
        conflict = False
        if len(sources) > 1:
            first = sources[0]
            for other in sources[1:]:
                if set(source_members[first]) != set(source_members[other]):
                    conflict = True
                else:
                    for mk, ma in source_members[first].items():
                        if _critical_diff(ma, source_members[other][mk]):
                            conflict = True
                            break
        if len(declared_vals) > 1:
            errors.append(_err("DECLARED_COUNT_CONFLICT", "sources declare different member counts"))
            conflict = True
        if len(expected_sets) > 1 and any(es != expected_sets[0] for es in expected_sets[1:]):
            errors.append(_err("EXPECTED_MEMBERS_CONFLICT", "sources declare different expected_members"))
            conflict = True
        if root_application_conflict:
            conflict = True
        if conflict:
            errors.append(_err("ROOT_SOURCE_CONFLICT", "sources disagree on this root's members or state"))

        # metrics / trace
        years = sorted({m["year"] for m in members.values() if isinstance(m.get("year"), int)})
        levels = sorted({m["level"] for m in members.values() if _is_str(m.get("level"))})
        mlist_tmp = list(members.values())
        identity_namespace_counts = {}
        for m in mlist_tmp:
            ns = m.get("identity_namespace")
            if _is_str(ns):
                identity_namespace_counts[ns] = identity_namespace_counts.get(ns, 0) + 1
        members_without_namespace = sum(1 for m in mlist_tmp if not _is_str(m.get("identity_namespace")))
        MAP_FEATURE_NAMESPACES = {
            "map_feature", "native_feature", "public_feature", "feature",
            "v2_observation", "slot_v2_observation", "v2_feature",
        }
        feature_identities = set()
        for m in mlist_tmp:
            ns = m.get("identity_namespace")
            if (not _is_str(ns)) or ns in MAP_FEATURE_NAMESPACES:
                feature_identities.add(canonical_json([m.get("year"), m.get("level"), m.get("feature_id")]))
        features = sorted(feature_identities)
        physical_fingerprints = sorted({
            canonical_sha256({
                k: m.get(k) for k in (
                    "year", "level", "feature_id", "entity_id",
                    "modification_class", "before_sha", "after_sha", "nontarget_sha",
                )
            })
            for m in mlist_tmp
        })
        batch_ids = sorted({
            m.get("application_batch_id") for m in mlist_tmp if _is_str(m.get("application_batch_id"))
        })
        trace = []
        for mk, m in sorted(members.items()):
            trace.append({
                "member_dedupe_key": mk,
                "member_canonical_sha256": canonical_sha256(m),
                "review_id": m.get("review_id"), "round": m.get("round"), "verdict": m.get("verdict"),
                "evidence_strength": m.get("evidence_strength"), "verified_by": m.get("verified_by"),
                "independent_workstation": m.get("independent_workstation"),
                "verified_at": m.get("verified_at"),
                "before_sha": m.get("before_sha"), "after_sha": m.get("after_sha"),
                "nontarget_sha": m.get("nontarget_sha"), "source_pin_ids": m.get("source_pin_ids"),
                "year": m.get("year"), "level": m.get("level"), "feature_id": m.get("feature_id"),
                "entity_id": m.get("entity_id"), "modification_class": m.get("modification_class"),
                "identity_namespace": m.get("identity_namespace"),
                "identity_key": m.get("identity_key"),
                "evidence_class": m.get("evidence_class"),
                "application_status": m.get("application_status"), "applied_ref": m.get("applied_ref"),
                "application_batch_id": m.get("application_batch_id"),
                "actual_change_count": m.get("actual_change_count"),
                "independently_verified": m.get("independently_verified"),
                "stale": m.get("stale"), "rolled_back": m.get("rolled_back"),
                "data_task": m.get("data_task"), "is_duplicate": m.get("is_duplicate"),
                "data_rework": m.get("data_rework"),
                "verifier_script_rework": m.get("verifier_script_rework"),
                "rework_classification": m.get("rework_classification"),
            })

        # alerts are emitted before reason selection so rollback/severe rework
        # always raises an immediate alert.
        alerts = []
        seen_alert_kinds = set()
        if rolled_back or rollbacks:
            alerts.append({"code": "SEVERE_REWORK_OR_ROLLBACK", "kind": "rollback",
                           "revision_root": root_key,
                           "detail": "rollback record present; needs immediate review"})
            seen_alert_kinds.add("rollback")
        elif conflict_alert:
            alerts.append({"code": "SEVERE_REWORK_OR_ROLLBACK", "kind": "later_fail_or_rollback",
                           "revision_root": root_key,
                           "detail": "later conflicting FAIL/rollback record present on a repeated member"})
            seen_alert_kinds.add("later_fail_or_rollback")
        member_reasons = {}
        root_aggregate_for_evidence = root_app.get("actual_change_count")
        if root_aggregate_for_evidence is None and isinstance(root_app.get("changed_targets"), list):
            root_aggregate_for_evidence = len(root_app["changed_targets"])
        for mk, m in sorted(members.items()):
            mr = _member_reason(m, root_aggregate=root_aggregate_for_evidence)
            if mr is not None:
                member_reasons[mr] = member_reasons.get(mr, 0) + 1
            if mr == "LATER_FAIL" and "later_fail" not in seen_alert_kinds:
                alerts.append({"code": "SEVERE_REWORK_OR_ROLLBACK", "kind": "later_fail",
                               "revision_root": root_key,
                               "detail": f"latest review verdict is FAIL for member "
                                         f"{m.get('year')}/{m.get('level')}/{m.get('feature_id')}"})
                seen_alert_kinds.add("later_fail")
            if mr is None and _severe_rework(m) and "severe_rework" not in seen_alert_kinds:
                alerts.append({"code": "SEVERE_REWORK_OR_ROLLBACK", "kind": "severe_rework",
                               "revision_root": root_key,
                               "detail": "severe rework detected on verified member"})
                seen_alert_kinds.add("severe_rework")

        # exclusion priority
        reason = None
        codes = {e["code"] for e in errors}
        if origin_flags:
            reason = "DEMO_OR_SIMULATED" if "DEMO_OR_SIMULATED" in origin_flags else sorted(origin_flags)[0]
        if reason is None and non_data_task:
            reason = "NON_DATA_TASK"
        if reason is None:
            if "ROOT_SOURCE_CONFLICT" in codes or "DECLARED_COUNT_CONFLICT" in codes or "EXPECTED_MEMBERS_CONFLICT" in codes:
                reason = "ROOT_SOURCE_CONFLICT"
                alerts.append({"code": "SOURCE_ROOT_CONFLICT", "revision_root": root_key,
                               "detail": "sources disagree on members/state"})
            elif "ROOT_APPLICATION_CONFLICT" in codes:
                reason = "ROOT_APPLICATION_CONFLICT"
                alerts.append({"code": "SOURCE_ROOT_CONFLICT", "revision_root": root_key,
                               "detail": "root-level application declarations conflict"})
            elif rolled_back or rollbacks:
                reason = "ROLLED_BACK"
            elif errors:
                if "DUPLICATE_MEMBER_CONFLICT" in codes:
                    reason = "DUPLICATE_MEMBER_CONFLICT"
                else:
                    reason = "INCOMPLETE_OR_INVALID_MEMBER"
        if reason is None and len(members) == 0:
            reason = "NO_MEMBERS"
        if reason is None and declared_vals and max(declared_vals) != len(members):
            reason = "MEMBERS_INCOMPLETE"
        if reason is None and expected_sets:
            exp_set = expected_sets[0]
            act_set = {_member_matches_expected(m) for m in members.values()}
            # complete match required in both directions: missing expected
            # member OR an unexpected extra member excludes the whole root.
            if exp_set != act_set:
                reason = "MEMBERS_INCOMPLETE"
        if reason is None and member_reasons:
            for pref in (
                "LATER_FAIL", "STALE_PASS", "ROLLED_BACK", "DEMO_OR_SIMULATED",
                "OBSERVATION_OR_DISPLAY_ONLY", "DUPLICATE_NOT_A_DATA_TASK", "NON_DATA_TASK",
                "SELF_REVIEW_NOT_INDEPENDENT", "MEMBER_NOT_VERIFIED",
                "UNRESOLVED_MODIFICATION_CLASS", "EVIDENCE_STRENGTH_NOT_INDEPENDENT",
                "NOT_APPLIED_OR_CANDIDATE_ONLY",
            ):
                if pref in member_reasons:
                    reason = pref
                    break
            if reason is None:
                reason = sorted(member_reasons)[0]

        # actual change scale: root aggregate used once when declared; member
        # own values never overwritten and never added on top of root total.
        diagnostics = []
        member_total = 0
        member_counts_known = bool(mlist_tmp)
        for m in mlist_tmp:
            if isinstance(m.get("actual_change_count"), int):
                member_total += m["actual_change_count"]
            elif isinstance(m.get("changed_targets"), list):
                member_total += len(m["changed_targets"])
            else:
                member_counts_known = False
        root_declared_total = None
        if isinstance(root_app.get("actual_change_count"), int):
            root_declared_total = root_app["actual_change_count"]
        elif isinstance(root_app.get("changed_targets"), list):
            root_declared_total = len(root_app["changed_targets"])
        if root_declared_total is not None:
            actual_change_total = root_declared_total
            if member_counts_known and member_total != root_declared_total:
                diagnostics.append(_err(
                    "ROOT_MEMBER_CHANGE_COUNT_DIFFERS",
                    "root aggregate actual_change_count differs from member counts; root aggregate used once, members untouched",
                    root_declared=root_declared_total, member_total=member_total,
                ))
        else:
            actual_change_total = member_total

        mlist = list(members.values())
        review_ids = sorted({m.get("review_id") for m in mlist if _is_str(m.get("review_id"))})
        fps = [m.get("first_pass") for m in mlist]
        if mlist and all(v is True for v in fps):
            root_first_pass = True
        elif any(v is False for v in fps):
            root_first_pass = False
        else:
            root_first_pass = None
        event = {
            "revision_root": root_key,
            "revision_root_alias": sorted(aliases)[0] if aliases else None,
            "first_seen_order": first_seen_order,
            "sources": sources,
            "state": "verified" if reason is None else "excluded",
            "excluded_reason": reason,
            "message": "; ".join(sorted({e["message"] for e in errors})) if errors else None,
            "diagnostics": diagnostics,
            "member_count": len(members),
            "declared_member_count": max(declared_vals) if declared_vals else None,
            "expected_member_count": len(expected_sets[0]) if expected_sets else None,
            "target_count": len(members),
            "feature_count": len(features),
            "identity_namespace_counts": identity_namespace_counts,
            "members_without_identity_namespace": members_without_namespace,
            "years": years,
            "levels": levels,
            "batch_count": len(review_ids),
            "review_ids": review_ids,
            "application_batch_ids": batch_ids,
            "physical_revision_fingerprints": physical_fingerprints,
            "retired": retired,
            "supersedes": sorted(set(supersedes)),
            "superseded_by": sorted(set(superseded_by)),
            "actual_change_count": actual_change_total if reason is None else 0,
            "trace": trace,
            "alerts": alerts,
            "origin_flags": sorted(origin_flags),
            "rollback_refs": sorted(set(rollbacks)),
        }
        if reason is None:
            ev_all = [m.get("verified_at") for m in mlist]
            sub_all = [m.get("submitted_at") for m in mlist]
            ev_ok = bool(mlist) and all(_parse_ts(x) is not None for x in ev_all)
            sub_ok = bool(mlist) and all(_parse_ts(x) is not None for x in sub_all)
            event["first_pass"] = root_first_pass
            # Missing start time on ANY member makes submitted_at/duration
            # unavailable for the group (never borrow another member's time).
            event["verified_at"] = max(ev_all, key=_parse_ts) if ev_ok else None
            event["submitted_at"] = min(sub_all, key=_parse_ts) if sub_ok else None
            event["duration_seconds"] = (
                _duration(event["submitted_at"], event["verified_at"]) if (ev_ok and sub_ok) else None
            )
            event["rework_reasons"] = sorted({r for m in mlist for r in m.get("rework_reasons", [])})
            event["missed_check_reasons"] = sorted({r for m in mlist for r in m.get("missed_check_reasons", [])})
            event["rework_reasons_recorded"] = any(m.get("rework_reasons_recorded") for m in mlist)
            event["missed_check_reasons_recorded"] = any(m.get("missed_check_reasons_recorded") for m in mlist)
            event["records_without_reason"] = sum(
                1 for m in mlist
                if m.get("first_pass") is False and not m.get("rework_reasons")
            )
            event["data_rework_recorded"] = any(m.get("data_rework") is not None for m in mlist)
            event["data_rework_root"] = any(m.get("data_rework") is True for m in mlist)
            event["verifier_script_rework_recorded"] = any(
                m.get("verifier_script_rework") is not None for m in mlist)
            event["verifier_script_rework_root"] = any(
                m.get("verifier_script_rework") is True for m in mlist)
        events.append(event)
    return events


# ============================================== cross-root lifecycle / dedupe
def _apply_cross_root_lifecycle(events):
    """Apply explicit retirement/supersession and physical-revision dedupe.

    - Only explicit retirement declarations or supersede links retire a root;
      different real matters that merely share a bundle/package (different
      physical member evidence) are never merged.
    - A physical revision fingerprint is the member's stable identity + its
      before/after/nontarget snapshots.  Two roots reporting the exact same
      physical revision set are duplicate re-reports: earliest first-seen root
      is kept, later roots excluded with an alert/diagnostic.
    - Partial/ambiguous overlap without explicit retirement proof is NOT
      guessed: all involved roots are excluded with diagnostic so nothing is
      double or silently miscounted.
    """
    by_key = {e["revision_root"]: e for e in events}
    alias_to_key = {}
    for e in events:
        k = e["revision_root"]
        alias_to_key[k] = k
        al = e.get("revision_root_alias")
        if _is_str(al):
            alias_to_key[_norm(al)] = k
            alias_to_key[al] = k

    def resolve_ref(ref):
        if not _is_str(ref):
            return None
        r = _norm(ref)
        if r in alias_to_key:
            return alias_to_key[r]
        if r in by_key:
            return r
        return None

    for e in events:
        e.setdefault("diagnostics", [])
        e.setdefault("alerts", [])

    retired_keys = set()
    retire_reasons = {}
    for e in events:
        k = e["revision_root"]
        if e.get("retired"):
            retired_keys.add(k)
            retire_reasons.setdefault(k, "explicit_retired_flag_or_status")
        if e.get("superseded_by"):
            retired_keys.add(k)
            retire_reasons.setdefault(k, "explicit_superseded_by")
        for ref in e.get("supersedes", []):
            tgt = resolve_ref(ref)
            if tgt is not None and tgt != k:
                retired_keys.add(tgt)
                retire_reasons.setdefault(tgt, f"superseded_by_root:{k}")
            elif tgt is None:
                e["diagnostics"].append(_err(
                    "UNRESOLVED_SUPERSEDES_REF",
                    "supersedes/retired reference does not match any root in inputs",
                    reference=ref,
                ))

    for k in sorted(retired_keys):
        e = by_key.get(k)
        if e is None:
            continue
        if e["state"] == "verified":
            e["state"] = "excluded"
            e["excluded_reason"] = "RETIRED_OR_SUPERSEDED_ROOT"
            e["message"] = f"root retired/superseded ({retire_reasons.get(k)})"
            e["actual_change_count"] = 0
            e["alerts"].append({
                "code": "RETIRED_OR_SUPERSEDED_ROOT",
                "revision_root": k,
                "detail": retire_reasons.get(k),
            })
        e["diagnostics"].append(_err(
            "RETIRED_OR_SUPERSEDED_ROOT",
            "root is retired/superseded and not counted",
            root=k, reason=retire_reasons.get(k),
        ))

    active = [e for e in events if e["state"] == "verified"]
    fp_to_keys = {}
    for e in active:
        for fp in e.get("physical_revision_fingerprints", []):
            fp_to_keys.setdefault(fp, []).append(e["revision_root"])
    parent = {e["revision_root"]: e["revision_root"] for e in active}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    shared_fps = []
    for fp, keys in sorted(fp_to_keys.items()):
        uniq = sorted(set(keys))
        if len(uniq) > 1:
            shared_fps.append({"fingerprint": fp, "roots": uniq})
            for other in uniq[1:]:
                union(uniq[0], other)
    if not shared_fps:
        return events

    comps = {}
    for e in active:
        comps.setdefault(find(e["revision_root"]), []).append(e["revision_root"])
    for root_rep, roots in sorted(comps.items()):
        if len(roots) < 2:
            continue
        # earliest first-seen order first (tie by canonical key)
        roots = sorted(roots, key=lambda k: (
            tuple(by_key[k].get("first_seen_order") or [999999, 999999]), k))
        fp_sets = {k: set(by_key[k].get("physical_revision_fingerprints", [])) for k in roots}
        same_sets = all(fp_sets[k] == fp_sets[roots[0]] for k in roots[1:])
        def evidence_pairs(k):
            return {(t.get("review_id"), t.get("applied_ref")) for t in by_key[k].get("trace", [])}
        same_bound_evidence = (all(evidence_pairs(k) == evidence_pairs(roots[0]) for k in roots[1:])
                               and all(_is_str(a) and _is_str(b) for a, b in evidence_pairs(roots[0])))
        comp_shared = [s for s in shared_fps if set(s["roots"]) & set(roots)]
        if same_sets and same_bound_evidence:
            kept = roots[0]
            for k in roots[1:]:
                e = by_key[k]
                e["state"] = "excluded"
                e["excluded_reason"] = "CROSS_ROOT_DUPLICATE_PHYSICAL_REVISION"
                e["message"] = f"same physical revision already reported under root {kept}"
                e["actual_change_count"] = 0
                e["alerts"].append({
                    "code": "CROSS_ROOT_DUPLICATE_PHYSICAL_REVISION",
                    "revision_root": k, "kept_root": kept,
                    "detail": "duplicate physical member/evidence set across revision roots",
                })
                e["diagnostics"].append(_err(
                    "CROSS_ROOT_DUPLICATE_PHYSICAL_REVISION",
                    "duplicate physical revision across roots; kept earliest first-seen root",
                    kept_root=kept, root=k,
                    shared_fingerprints=len(fp_sets[k]),
                ))
        else:
            for k in roots:
                e = by_key[k]
                e["state"] = "excluded"
                e["excluded_reason"] = "CROSS_ROOT_DUPLICATE_AMBIGUOUS"
                e["message"] = "ambiguous partial physical-revision overlap across roots; lacks retirement/current-root proof"
                e["actual_change_count"] = 0
                e["alerts"].append({
                    "code": "AMBIGUOUS_CROSS_ROOT_PHYSICAL_REVISION",
                    "revision_root": k, "roots": roots,
                    "detail": "overlap without proof which root is current; not counted",
                })
                e["diagnostics"].append(_err(
                    "CROSS_ROOT_DUPLICATE_AMBIGUOUS",
                    "partial physical-revision overlap across roots lacks retirement/current proof; excluded rather than guessed",
                    roots=roots,
                    shared_fingerprints=[s["fingerprint"] for s in comp_shared],
                ))
    return events


# ================================================================ evidence input
def _demo_markers(cs):
    markers = []
    try:
        payloads = cs.ledger._payloads()
    except Exception:
        return []
    for pl in payloads:
        if not isinstance(pl, dict):
            continue
        inner = pl.get("payload") if isinstance(pl.get("payload"), dict) else {}
        for k in ("schema", "status", "note"):
            v = inner.get(k)
            if isinstance(v, str) and ("demo" in v.lower() or "synthetic" in v.lower() or "simulated" in v.lower()):
                markers.append(f"{k}:{v}")
        rid = pl.get("receipt_id")
        if isinstance(rid, str) and ("demo" in rid.lower() or "synthetic" in rid.lower()):
            markers.append(f"receipt_id:{rid}")
        snap = pl.get("snapshot_path_logical")
        if isinstance(snap, str) and "demo" in snap.lower():
            markers.append(f"snapshot:{snap}")
    return markers


def _load_revision_map(path, expected_sha256):
    p = Path(path)
    if not p.is_file():
        raise ReviewCycleError("REVISION_MAP_MISSING", f"revision map not found: {path}")
    raw = p.read_bytes()
    actual = sha256_bytes(raw)
    if expected_sha256 is None:
        raise ReviewCycleError("REVISION_MAP_UNPINNED", "revision map needs an out-of-band --revision-map-sha256 pin")
    if not is_sha256(expected_sha256):
        raise ReviewCycleError("BAD_SHA256_FIELD", "--revision-map-sha256 must be 64-hex lowercase")
    if actual != expected_sha256:
        raise ReviewCycleError("REVISION_MAP_SHA256_MISMATCH", "revision map bytes do not match pinned sha256",
                               {"actual": actual, "expected": expected_sha256})
    try:
        obj = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise ReviewCycleError("REVISION_MAP_CORRUPT", f"revision map is not valid JSON: {exc}") from exc
    if not isinstance(obj, dict):
        raise ReviewCycleError("REVISION_MAP_CORRUPT", "revision map must be a JSON object")
    if obj.get("schema") not in (None, REVISION_MAP_SCHEMA):
        raise ReviewCycleError("REVISION_MAP_CORRUPT", f"unexpected revision map schema {obj.get('schema')!r}")
    entries = obj.get("entries") if "entries" in obj else obj.get("mappings")
    if isinstance(entries, dict):
        norm_entries = []
        for sel, val in entries.items():
            if not isinstance(val, dict):
                raise ReviewCycleError("REVISION_MAP_CORRUPT", f"revision map entry {sel!r} must be an object")
            e = dict(val)
            if "issue_id" not in e and "dedupe_key" not in e:
                e["issue_id"] = sel
            norm_entries.append(e)
        entries = norm_entries
    if not isinstance(entries, list) or not entries:
        raise ReviewCycleError("REVISION_MAP_CORRUPT", "revision map needs a non-empty entries list")
    by_issue = {}
    by_dedupe = {}
    roots = {}
    for idx, e in enumerate(entries):
        if not isinstance(e, dict):
            raise ReviewCycleError("REVISION_MAP_CORRUPT", f"revision map entry {idx} is not an object")
        rkey, ralias, rerrs = _root_key(e)
        if rerrs:
            raise ReviewCycleError("REVISION_MAP_CORRUPT",
                                   f"revision map entry {idx} has invalid revision_root: {rerrs[0]['message']}",
                                   {"errors": rerrs})
        iid = e.get("issue_id")
        dk = e.get("dedupe_key")
        if not _is_str(iid) and not _is_str(dk):
            raise ReviewCycleError("REVISION_MAP_CORRUPT",
                                   f"revision map entry {idx} needs an issue_id or dedupe_key locator")
        declared = e.get("declared_member_count")
        if declared is not None and not (isinstance(declared, int) and not isinstance(declared, bool) and declared >= 1):
            raise ReviewCycleError("REVISION_MAP_CORRUPT",
                                   f"revision map entry {idx} declared_member_count must be int >= 1")
        exp = e.get("expected_members")
        if exp is not None:
            if not isinstance(exp, list) or not exp or _expected_member_set(exp) is None:
                raise ReviewCycleError(
                    "REVISION_MAP_CORRUPT",
                    f"revision map entry {idx} expected_members invalid; each needs year/level/feature_id/modification_class",
                )
        entry = {
            "root_key": rkey, "root_alias": ralias, "declared_member_count": declared,
            "expected_members": exp if exp is not None else None,
            "issue_id": _norm(iid) if _is_str(iid) else None,
            "dedupe_key": _norm(dk) if _is_str(dk) else None,
        }
        if _is_str(iid):
            iid_n = _norm(iid)
            if iid_n in by_issue and by_issue[iid_n]["root_key"] != rkey:
                raise ReviewCycleError("REVISION_MAP_CONFLICT",
                                       f"issue {iid_n} is mapped to multiple revision roots")
            by_issue[iid_n] = entry
        if _is_str(dk):
            dk_n = _norm(dk)
            if dk_n in by_dedupe and by_dedupe[dk_n]["root_key"] != rkey:
                raise ReviewCycleError("REVISION_MAP_CONFLICT",
                                       f"dedupe_key {dk_n} is mapped to multiple revision roots")
            by_dedupe[dk_n] = entry
        if rkey not in roots:
            roots[rkey] = {"root_alias": ralias}
        elif ralias and not roots[rkey]["root_alias"]:
            roots[rkey]["root_alias"] = ralias
    return {"by_issue": by_issue, "by_dedupe": by_dedupe, "roots": roots,
            "entry_count": len(entries), "sha256": actual}


def _resolve_issue_mapping(rev_map, iid, dedupe_key):
    if rev_map is None:
        return None, None
    by_issue = rev_map["by_issue"].get(_norm(iid))
    by_dedupe = rev_map["by_dedupe"].get(_norm(dedupe_key)) if _is_str(dedupe_key) else None
    if by_issue is not None and by_dedupe is not None and by_issue["root_key"] != by_dedupe["root_key"]:
        return None, _err("REVISION_MAP_CONFLICT",
                          "issue_id and dedupe_key map to different revision roots",
                          issue_id=iid, issue_root=by_issue["root_key"], dedupe_root=by_dedupe["root_key"])
    return (by_issue or by_dedupe), None


def _identity_from_issue(issue, target, mod_class):
    return {
        "year": target.get("year"), "level": target.get("level"),
        "feature_id": target.get("feature_id"), "modification_class": mod_class,
    }


def _evidence_rows(cs, manifest_path, manifest_sha, rev_map=None):
    """Extract revision roots and member evidence from a sealed r4 board.

    r4 semantics enforced:
    - an issue without an explicit/trusted revision_root mapping is NEVER
      counted under a synthetic ``evidence-issue:{iid}`` root; it is reported
      as excluded (UNMAPPED_REVISION_ROOT / DEMO_OR_SIMULATED).
    - unreviewed group members remain in expected_members and make the group
      incomplete (MEMBERS_INCOMPLETE), so the root does not count.
    - data_task=false issues are never silently skipped; duplicates and
      non-data tasks are reported in exclusions, non-duplicate non-data tasks
      are kept in the group and excluded (NON_DATA_TASK).
    - only an actual latest valid independent PASS on a real, applied
      (merged) change counts; a candidate PASS, stale PASS, later FAIL or
      self-review does not.
    """
    try:
        sealed = cs.verify_sealed(manifest_path, expected_manifest_sha256=manifest_sha)
    except ValidationError as exc:
        raise ReviewCycleError("EVIDENCE_SEALED_VERIFY_FAILED", f"sealed evidence rejected: {exc.code}",
                               _err(exc.code, exc.message)) from exc
    if not sealed.get("ok"):
        raise ReviewCycleError("EVIDENCE_SEALED_VERIFY_FAILED", "sealed evidence verification returned ok=false",
                               {"errors": sealed.get("errors", [])[:10]})
    if not sealed.get("sealed") or not sealed.get("manifest_pinned"):
        raise ReviewCycleError("EVIDENCE_MANIFEST_UNPINNED",
                               "sealed evidence needs a manifest pinned out-of-band (manifest_pinned=true)")
    markers = _demo_markers(cs)
    origin = "demo" if markers else "evidence"
    states, order = cs.issues._replay()
    groups = {}
    excluded_issues = []
    unmapped_issues = []
    unreviewed_issues = []
    data_task_false_issues = []
    mapping_conflicts = []
    duplicates = 0
    without_review = 0

    def group_for(root_key, root_alias, source_entry):
        g = groups.get(root_key)
        if g is None:
            g = {
                "root_key": root_key, "root_alias": root_alias, "members": [],
                "identities": {}, "expected_entries": [], "expected_keys": set(),
                "declared_values": set(), "issue_ids": [], "entry_conflicts": [],
                "first_seen_issue_index": len(groups),
            }
            groups[root_key] = g
        elif root_alias and not g["root_alias"]:
            g["root_alias"] = root_alias
        if source_entry is not None:
            dc = source_entry.get("declared_member_count")
            if dc is not None:
                g["declared_values"].add(dc)
            exp = source_entry.get("expected_members")
            if exp:
                for e in exp:
                    sub = {k: e.get(k) for k in ("year", "level", "feature_id", "modification_class")}
                    k = canonical_json(sub)
                    if k not in g["expected_keys"]:
                        g["expected_keys"].add(k)
                        g["expected_entries"].append(sub)
        return g

    for iid in order:
        st = states[iid]
        issue = st["issue"]
        target = issue.get("target") or {}
        mod_cls = issue.get("modification_class")
        dedupe_key = issue.get("dedupe_key")
        data_task = issue.get("data_task", True)
        if data_task is not True:
            data_task_false_issues.append({
                "issue_id": iid, "data_task": data_task,
                "is_duplicate": bool(issue.get("is_duplicate")),
                "status": st.get("status"),
            })
        # --- resolve the revision_root mapping.  Never fabricate a root key.
        own_root_key = own_root_alias = None
        if issue.get("revision_root") is not None or issue.get("revision_root_sha256") is not None:
            own_root_key, own_root_alias, own_errs = _root_key(issue)
            if own_errs:
                mapping_conflicts.append(_err("REVISION_ROOT_KEY_INCONSISTENT",
                                              "issue record has inconsistent revision_root fields",
                                              issue_id=iid, errors=own_errs))
                own_root_key = own_root_alias = None
        map_entry, map_err = _resolve_issue_mapping(rev_map, iid, dedupe_key)
        if map_err is not None:
            mapping_conflicts.append(dict(map_err, issue_id=iid))
            mapping_conflicts[-1]["issue_id"] = iid
            excluded_issues.append({
                "issue_id": iid, "origin": origin, "reason": "REVISION_MAP_CONFLICT",
                "data_task": data_task, "unmapped_revision_root": True,
            })
            continue
        if own_root_key and map_entry and own_root_key != map_entry["root_key"]:
            mapping_conflicts.append(_err("REVISION_ROOT_MAPPING_CONFLICT",
                                          "issue revision_root disagrees with trusted revision map",
                                          issue_id=iid, issue_root=own_root_key, mapped_root=map_entry["root_key"]))
            excluded_issues.append({
                "issue_id": iid, "origin": origin, "reason": "REVISION_ROOT_MAPPING_CONFLICT",
                "data_task": data_task, "unmapped_revision_root": True,
            })
            continue
        if own_root_key:
            root_key, root_alias = own_root_key, own_root_alias
        elif map_entry:
            root_key, root_alias = map_entry["root_key"], map_entry["root_alias"]
        else:
            root_key = root_alias = None
        is_dup = issue.get("is_duplicate") is True
        reviews = st.get("reviews", [])
        if is_dup:
            duplicates += 1
            reason = "DEMO_OR_SIMULATED" if origin == "demo" else "DUPLICATE_NOT_A_DATA_TASK"
            excluded_issues.append({
                "issue_id": iid, "origin": origin, "reason": reason,
                "data_task": data_task, "is_duplicate": True,
                "duplicate_of": issue.get("duplicate_of"),
                "unmapped_revision_root": root_key is None,
                "dedupe_key_used_as_root": False,
            })
            continue
        if root_key is None:
            if not reviews:
                without_review += 1
            reason = "DEMO_OR_SIMULATED" if origin == "demo" else "UNMAPPED_REVISION_ROOT"
            rec = {
                "issue_id": iid, "origin": origin, "reason": reason,
                "data_task": data_task, "is_duplicate": False,
                "unmapped_revision_root": True, "status": st.get("status"),
                "has_review": bool(st.get("reviews")),
                "dedupe_key_present": bool(_is_str(dedupe_key)),
            }
            excluded_issues.append(rec)
            unmapped_issues.append(rec)
            continue
        g = group_for(root_key, root_alias, map_entry)
        if iid not in g["issue_ids"]:
            g["issue_ids"].append(iid)
        imc = issue.get("revision_member_count")
        if imc is not None:
            if isinstance(imc, int) and not isinstance(imc, bool) and imc >= 1:
                g["declared_values"].add(imc)
            else:
                mapping_conflicts.append(_err("BAD_MEMBER_FIELD",
                                              "issue revision_member_count must be int >= 1",
                                              issue_id=iid))
        iexp = issue.get("expected_members")
        if isinstance(iexp, list) and iexp:
            for e in iexp:
                if isinstance(e, dict):
                    sub = {k: e.get(k) for k in ("year", "level", "feature_id", "modification_class")}
                    ik = canonical_json(sub)
                    if ik not in g["expected_keys"]:
                        g["expected_keys"].add(ik)
                        g["expected_entries"].append(sub)
        ident = _identity_from_issue(issue, target, mod_cls)
        ident_key = canonical_json({
            "year": ident["year"], "level": ident["level"],
            "feature_id": ident["feature_id"], "modification_class": ident["modification_class"],
        })
        if ident_key not in g["identities"]:
            g["identities"][ident_key] = ident
        # expected member list always includes every mapped (non-duplicate)
        # issue identity, so an unreviewed member blocks the group.
        if ident_key not in g["expected_keys"]:
            g["expected_keys"].add(ident_key)
            g["expected_entries"].append(ident)
        if not reviews:
            without_review += 1
            unreviewed_issues.append({
                "issue_id": iid, "revision_root": root_key,
                "revision_root_alias": g["root_alias"],
                "data_task": data_task, "reason": "MEMBER_NOT_VERIFIED_NO_REVIEW",
            })
            continue
        # --- build one member from the actual review/verification/apply state
        latest = reviews[-1]
        valid, valid_reason = cs.issues._latest_valid_pass_review(st, issue)
        rv = valid if valid is not None else latest
        pass_ever = any(r.get("verdict") == "PASS" for r in reviews)
        fail_count = sum(1 for r in reviews if r.get("verdict") == "FAIL")
        fail_reasons = []
        for r in reviews:
            if r.get("verdict") == "FAIL":
                fail_reasons.extend(_as_str_list(r.get("failures")))
        refs = rv.get("before_after_refs") or {}
        before_sha = refs.get("before_sha") or issue.get("before_sha")
        after_sha = refs.get("after_sha") or issue.get("after_sha")
        nontarget_sha = refs.get("nontarget_sha") or issue.get("nontarget_sha")
        rv_ws = rv.get("reviewerWorkstation")
        rv_slot = rv.get("reviewerSlot")
        rv_role = rv.get("reviewer_role")
        author_ws = issue.get("author_workstation")
        author_slot = issue.get("author_slot")
        self_review = bool(
            rv is not None and (
                (author_ws and rv_ws and _norm(author_ws).replace("\\", "/").lower() == _norm(rv_ws).replace("\\", "/").lower())
                or (author_slot and rv_slot and _norm(author_slot) == _norm(rv_slot))
                or not _is_str(rv_role) or not _is_str(rv_ws) or not _is_str(rv_slot)
            )
        )
        nontarget_checks = rv.get("non_target_protection") or {}
        nontarget_green = all(nontarget_checks.get(k) is True for k in NONTARGET_CHECK_KEYS)
        failures = _as_str_list(rv.get("failures"))
        strength = rv.get("evidence_strength")
        valid_pass_ok = bool(
            rv.get("verdict") == "PASS"
            and valid is not None
            and not self_review
            and nontarget_green
            and not failures
            and is_sha256(rv.get("input_manifest_sha256"))
            and strength in VALID_STRENGTHS
        )
        # stale PASS: a PASS exists, the latest review is PASS, but the valid
        # latest PASS check rejected it (new verification/new round/target...)
        stale_pass = bool(pass_ever and valid is None and latest.get("verdict") == "PASS")
        # actual application from replay (candidate PASS is not applied)
        rollbacks = st.get("rollbacks") or []
        rollback_ref = rollbacks[-1].get("rollback_ref") if rollbacks else None
        rolled_back = bool(rollbacks)
        merge_events = st.get("merge_events") or []
        merge_commit = merge_events[-1].get("merge_commit") if merge_events else None
        pubs = st.get("publications") or []
        pub_receipt = pubs[-1].get("publication_receipt_sha256") if pubs else None
        status_now = st.get("status")
        if rolled_back:
            app_status, applied_ref, actual_change, changed_targets = "reverted", None, 0, None
        elif merge_commit and status_now in ("merged", "published", "closed"):
            app_status, applied_ref, actual_change, changed_targets = "merged", _norm(merge_commit), 1, None
        elif pub_receipt and status_now in ("published", "closed"):
            app_status, applied_ref, actual_change, changed_targets = "published", _norm(pub_receipt), 1, None
        else:
            app_status, applied_ref, actual_change, changed_targets = "candidate", None, 0, None
        member = {
            "schema": MEMBER_SCHEMA,
            "year": target.get("year"), "level": target.get("level"),
            "feature_id": target.get("feature_id"),
            "entity_id": target.get("entity_id") if _is_str(target.get("entity_id")) else None,
            "modification_class": rv.get("modification_class") or mod_cls,
            "evidence_class": issue.get("evidence_class"),
            "evidence_strength": strength,
            "verdict": rv.get("verdict"),
            "round": rv.get("round"),
            "independently_verified": valid_pass_ok,
            "review_id": rv.get("reviewId"),
            "verified_by": rv_role,
            "independent_workstation": rv_ws,
            "verified_at": rv.get("recorded_at"),
            "submitted_at": issue.get("submitted_at") if _is_str(issue.get("submitted_at")) else None,
            "before_sha": before_sha, "after_sha": after_sha, "nontarget_sha": nontarget_sha,
            "source_pin_ids": _as_str_list(rv.get("source_pin_ids")),
            "severity": issue.get("severity_after_triage") or issue.get("severity_initial"),
            "derived_groups_count": rv.get("derived_groups_count"),
            "application_status": app_status, "applied_ref": applied_ref,
            "application_batch_id": (issue.get("application_batch_id")
                                     if _is_str(issue.get("application_batch_id")) else None),
            "identity_namespace": (issue.get("identity_namespace")
                                   if _is_str(issue.get("identity_namespace")) else None),
            "identity_key": (issue.get("identity_key")
                             if _is_str(issue.get("identity_key")) else None),
            "actual_change_count": actual_change, "changed_targets": changed_targets,
            "data_task": data_task is True,
            "is_duplicate": False,
            "stale": stale_pass, "rollback_ref": rollback_ref, "rolled_back": rolled_back,
            "origin": "demo" if origin == "demo" else None,
            "author_workstation": author_ws, "author_slot": author_slot,
            "reviewer_slot": rv_slot,
            "review_attempts": len(reviews), "review_fail_count": fail_count,
            # First-pass is judged from the explicit FIRST review event
            # (reviews[0]); re-verifying an already-PASS item does not turn a
            # real first-pass PASS into a failure.
            "first_pass": (reviews[0].get("verdict") == "PASS"),
            "rework_reasons": fail_reasons,
            "rework_reasons_recorded": True,
            "_evidence_issue_id": iid,
        }
        g["members"].append(member)

    rows = []
    for root_key in sorted(groups, key=lambda k: groups[k]["first_seen_issue_index"]):
        g = groups[root_key]
        if origin == "demo":
            # demo items are excluded; still emit one row per mapped root when
            # mapped, but never count.  Unmapped demo issues were reported above.
            pass
        exp_by_key = {}
        for e in g["expected_entries"]:
            exp_by_key[canonical_json(e)] = e
        expected_list = [exp_by_key[k] for k in sorted(exp_by_key)]
        if not expected_list:
            # all members are duplicates/none -> explicit no-member row fails
            expected_list = []
        declared_candidates = set(g["declared_values"])
        if len(declared_candidates) > 1:
            mapping_conflicts.append(_err("DECLARED_MEMBER_COUNT_CONFLICT",
                                          "revision map declares different member counts for one root",
                                          revision_root=root_key, values=sorted(declared_candidates)))
        declared = max(list(declared_candidates) + [len(expected_list), len(g["members"]), 1])
        row = {
            "schema": ROOT_SCHEMA, "type": "revision_root",
            "revision_root_sha256": root_key[len("sha256:"):],
            "declared_member_count": declared,
            "members": g["members"],
            "evidence_issue_ids": g["issue_ids"],
        }
        if g["root_alias"]:
            row["revision_root"] = g["root_alias"]
        if expected_list:
            row["expected_members"] = expected_list
        if origin == "demo":
            row["origin"] = "demo"
        rows.append(row)

    report = {
        "sealed": True, "seal_status": sealed.get("seal_status"),
        "manifest_sha256": sealed.get("manifest_sha256"),
        "manifest_pinned": bool(sealed.get("manifest_pinned")),
        "demo_markers": markers, "origin": origin,
        "issues_total": len(order), "rows": len(rows),
        "issues_without_review": without_review,
        "duplicate_issues_skipped": duplicates,
        "excluded_issues": excluded_issues,
        "unmapped_issues": unmapped_issues,
        "unmapped_reviewed_issues": [
            r for r in unmapped_issues
            if r.get("has_review") is True and r.get("origin") != "demo"
        ],
        "unreviewed_issues": unreviewed_issues,
        "data_task_false_issues": data_task_false_issues,
        "mapping_conflicts": mapping_conflicts,
    }
    return rows, report


def _load_history_rows(path):
    p = Path(path)
    if not p.is_file():
        raise ReviewCycleError("HISTORY_MISSING", f"history file not found: {path}")
    try:
        text = p.read_text(encoding="utf-8")
    except Exception as exc:
        raise ReviewCycleError("HISTORY_READ_ERROR", f"cannot read history file: {exc}") from exc
    if text == "":
        return []
    rows = []
    for i, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            raise ReviewCycleError("HISTORY_CORRUPT", f"history has a blank line at line {i}")
        try:
            obj = json.loads(line)
        except Exception as exc:
            raise ReviewCycleError("HISTORY_CORRUPT", f"history line {i} is not JSON: {exc}") from exc
        if not isinstance(obj, dict):
            raise ReviewCycleError("HISTORY_CORRUPT", f"history line {i} is not a JSON object")
        if any(str(k).startswith("_") for k in obj):
            raise ReviewCycleError("HISTORY_CORRUPT", f"history line {i} uses reserved underscore field")
        rows.append(obj)
    return rows


# ================================================================ snapshots
def _root_snapshot_projection(e):
    return {
        "revision_root": e.get("revision_root"),
        "state": e.get("state"),
        "excluded_reason": e.get("excluded_reason"),
        "sources": e.get("sources"),
        "member_count": e.get("member_count"),
        "declared_member_count": e.get("declared_member_count"),
        "expected_member_count": e.get("expected_member_count"),
        "target_count": e.get("target_count"),
        "feature_count": e.get("feature_count"),
        "years": e.get("years"),
        "levels": e.get("levels"),
        "actual_change_count": e.get("actual_change_count"),
        "trace": e.get("trace"),
    }


def _root_snapshot_events(events):
    """Deterministic per-root snapshot (detects any real member/evidence or
    state change inside coverage; independent of unrelated roots)."""
    out = {}
    for e in events:
        rk = e.get("revision_root")
        if _is_str(rk):
            out[rk] = _root_snapshot_projection(e)
    return out


def _root_snapshot_digests(events):
    snaps = _root_snapshot_events(events)
    return {rk: canonical_sha256(proj) for rk, proj in snaps.items()}, snaps


def _coverage_group_snapshot(coverage_keys, root_snapshot_by_key):
    keys = sorted(coverage_keys)
    return canonical_sha256({
        "coverage_root_keys": keys,
        "root_snapshots": {k: root_snapshot_by_key.get(k) for k in keys},
    })


# ==================================================================== ledger
def _read_ledger(ledger_path, pinned_sha=None, anchor_path=None):
    info = {"present": False, "sha256": None, "pinned": False, "pin_source": None,
            "entries": 0, "head_digest": None, "payloads": [], "trusted": False}
    errors = []
    if ledger_path is None:
        return info, errors
    p = Path(ledger_path)
    if not p.exists():
        return info, errors
    if not p.is_file():
        errors.append(_err("LEDGER_NOT_FILE", f"ledger path is not a file: {ledger_path}"))
        return info, errors
    info["present"] = True
    raw = p.read_bytes()
    info["sha256"] = sha256_bytes(raw)
    pin = pinned_sha
    if pin is None and anchor_path is not None:
        ap = Path(anchor_path)
        if ap.is_file():
            try:
                ad = json.loads(ap.read_text(encoding="utf-8"))
                maybe = ad.get("ledger_sha256")
                if is_sha256(maybe):
                    pin = maybe
                    info["pin_source"] = "anchor"
                else:
                    errors.append(_err("LEDGER_ANCHOR_CORRUPT", "anchor has no valid ledger_sha256"))
            except Exception as exc:
                errors.append(_err("LEDGER_ANCHOR_CORRUPT", f"ledger anchor unreadable: {exc}"))
        elif ap.exists():
            errors.append(_err("LEDGER_ANCHOR_NOT_FILE", f"ledger anchor is not a file: {anchor_path}"))
    elif pin is not None:
        info["pin_source"] = "cli"
    if pin is None:
        errors.append(_err("LEDGER_UNPINNED", "existing ledger needs --ledger-sha256 or --ledger-anchor pin"))
        return info, errors
    if not is_sha256(pin):
        errors.append(_err("BAD_SHA256_FIELD", "ledger pinned sha256 must be 64-hex lowercase"))
        return info, errors
    if pin != info["sha256"]:
        errors.append(_err("LEDGER_SHA256_MISMATCH", "ledger file bytes do not match pinned sha256 (tamper/truncation)",
                           actual=info["sha256"], expected=pin))
        return info, errors
    info["pinned"] = True
    try:
        entries = ChainedJsonl(p).verify()
    except ValidationError as exc:
        errors.append(_err("LEDGER_" + exc.code, exc.message))
        return info, errors
    info["entries"] = len(entries)
    info["head_digest"] = entries[-1]["sha256"] if entries else None
    info["payloads"] = [e["payload"] for e in entries]
    info["trusted"] = True
    return info, errors


def _validate_cycle_open_payload(pl, pid, claimed_roots, cycles, prev_cadence):
    errors = []
    cid = pl.get("cycle_id")
    if not _is_str(cid) or not CYCLE_ID_RE.match(cid):
        return None, [_err("LEDGER_CORRUPT", f"ledger payload {pid} has invalid cycle_id")]
    if cid in cycles:
        return None, [_err("LEDGER_CORRUPT", f"duplicate cycle_open for {cid}")]
    cov = pl.get("coverage_root_keys")
    if (not isinstance(cov, list) or not cov or not all(_is_str(x) for x in cov)
            or len(set(cov)) != len(cov)):
        return None, [_err("LEDGER_CORRUPT", f"cycle_open {cid} coverage_root_keys invalid")]
    cad = pl.get("cadence")
    if not (isinstance(cad, int) and not isinstance(cad, bool) and cad >= 1):
        return None, [_err("LEDGER_CORRUPT", f"cycle_open {cid} cadence must be int >= 1", cadence=cad)]
    if pl.get("coverage_count") != len(cov):
        return None, [_err("LEDGER_CORRUPT", f"cycle_open {cid} coverage_count mismatch")]
    if cad != len(cov):
        return None, [_err("LEDGER_CORRUPT",
                           f"cycle_open {cid} cadence {cad} must equal coverage_count {len(cov)}",
                           cadence=cad, coverage_count=len(cov))]
    if not is_sha256(pl.get("coverage_snapshot_sha256")):
        return None, [_err("LEDGER_CORRUPT", f"cycle_open {cid} coverage_snapshot_sha256 invalid")]
    if not is_sha256(pl.get("input_digest")):
        return None, [_err("LEDGER_CORRUPT", f"cycle_open {cid} input_digest invalid")]
    rs = pl.get("coverage_root_snapshots")
    if (not isinstance(rs, dict) or set(rs.keys()) != set(cov)
            or not all(is_sha256(rs.get(k)) for k in cov)):
        return None, [_err("LEDGER_CORRUPT", f"cycle_open {cid} coverage_root_snapshots invalid")]
    if _coverage_group_snapshot(cov, rs) != pl.get("coverage_snapshot_sha256"):
        return None, [_err("LEDGER_CORRUPT", f"cycle_open {cid} snapshot does not match per-root snapshots")]
    # Threshold change must be explicit with credential/effective start when
    # this ledger already has cycles under a different cadence.
    cad_chg = pl.get("cadence_change")
    if prev_cadence is None:
        if cad_chg is not None:
            return None, [_err("LEDGER_CORRUPT", f"cycle_open {cid} unexpected cadence_change on first ledger cycle")]
    elif cad == prev_cadence:
        if cad_chg is not None:
            return None, [_err("LEDGER_CORRUPT", f"cycle_open {cid} cadence_change present without threshold change")]
    else:
        if not isinstance(cad_chg, dict):
            return None, [_err("LEDGER_CORRUPT",
                               f"cycle_open {cid} changes cadence {prev_cadence}->{cad} without cadence_change proof")]
        cc_errs = []
        if cad_chg.get("old_cadence") != prev_cadence or cad_chg.get("new_cadence") != cad:
            cc_errs.append("old/new cadence mismatch")
        if cad_chg.get("effective_from_cycle_id") != cid:
            cc_errs.append("effective_from_cycle_id must equal this cycle_id")
        if cad_chg.get("effective_from_root_key") != cov[0]:
            cc_errs.append("effective_from_root_key must equal first covered root")
        if not _is_str(cad_chg.get("changed_by")) or not _is_str(cad_chg.get("reason")):
            cc_errs.append("changed_by/reason required")
        if _parse_ts(cad_chg.get("effective_at")) is None:
            cc_errs.append("effective_at must be ISO timestamp")
        for k in ("credential_sha256", "ledger_sha256_before"):
            if not is_sha256(cad_chg.get(k)):
                cc_errs.append(f"{k} must be 64-hex sha256")
        if cc_errs:
            return None, [_err("LEDGER_CORRUPT", f"cycle_open {cid} invalid cadence_change: {cc_errs}")]
    overlap = sorted(set(cov) & claimed_roots)
    if overlap:
        errors.append(_err("LEDGER_COVERAGE_ROOT_REUSED",
                           f"cycle_open {cid} reuses roots already covered by another cycle",
                           cycle_id=cid, roots=overlap[:20]))
    for r in cov:
        claimed_roots.add(r)
    c = {
        "cycle_id": cid, "opened_at": pl.get("opened_at"), "cadence": cad,
        "coverage_root_keys": list(cov), "coverage_count": len(cov),
        "coverage_snapshot_sha256": pl.get("coverage_snapshot_sha256"),
        "coverage_root_snapshots": {k: rs[k] for k in sorted(cov)},
        "input_digest": pl.get("input_digest"), "status": "open", "close": None,
        "cadence_change": cad_chg if isinstance(cad_chg, dict) else None,
        "structurally_valid": not errors,
    }
    return c, errors


def _validate_close_payload(pl, cid, c):
    """Validate a cycle_close payload structure and its binding fields."""
    errs = []
    cov = pl.get("coverage_root_keys")
    if not isinstance(cov, list) or cov != c["coverage_root_keys"]:
        return [_err("LEDGER_CORRUPT", f"cycle_close {cid} coverage does not match the opened cycle")]
    if pl.get("coverage_count") != len(cov):
        return [_err("LEDGER_CORRUPT", f"cycle_close {cid} coverage_count mismatch")]
    if not is_sha256(pl.get("coverage_snapshot_sha256")) or pl.get("coverage_snapshot_sha256") != c["coverage_snapshot_sha256"]:
        return [_err("LEDGER_CORRUPT", f"cycle_close {cid} snapshot differs from cycle_open")]
    rs = pl.get("coverage_root_snapshots")
    if not isinstance(rs, dict) or {k: rs.get(k) for k in sorted(rs)} != c["coverage_root_snapshots"]:
        return [_err("LEDGER_CORRUPT", f"cycle_close {cid} per-root snapshots differ from cycle_open")]
    if not is_sha256(pl.get("input_digest")):
        errs.append(_err("LEDGER_CORRUPT", f"cycle_close {cid} input_digest invalid"))
    if not is_sha256(pl.get("sop_before_sha256")) or not is_sha256(pl.get("sop_after_sha256")):
        errs.append(_err("LEDGER_CORRUPT", f"cycle_close {cid} SOP digests invalid"))
    if pl.get("sop_before_sha256") == pl.get("sop_after_sha256"):
        errs.append(_err("LEDGER_CORRUPT", f"cycle_close {cid} SOP version unchanged"))
    for k in ("sop_before_file", "sop_after_file"):
        if not _is_str(pl.get(k)):
            errs.append(_err("LEDGER_CORRUPT", f"cycle_close {cid} {k} missing"))
    imps = pl.get("improvements")
    if not isinstance(imps, list) or not imps or not all(_is_str(x) for x in imps):
        errs.append(_err("LEDGER_CORRUPT", f"cycle_close {cid} improvements missing/empty"))
    te = pl.get("test_evidence_sha256")
    if not isinstance(te, list) or not te or not all(is_sha256(x) for x in te):
        errs.append(_err("LEDGER_CORRUPT", f"cycle_close {cid} test_evidence_sha256 invalid"))
    te_files = pl.get("test_evidence_files")
    if (not isinstance(te_files, list) or not te_files
            or not all(isinstance(x, dict) and _is_str(x.get("file")) and is_sha256(x.get("sha256")) for x in te_files)):
        errs.append(_err("LEDGER_CORRUPT", f"cycle_close {cid} test_evidence_files invalid"))
    elif isinstance(te, list) and sorted({x.get("sha256") for x in te_files}) != sorted(set(te)):
        errs.append(_err("LEDGER_CORRUPT", f"cycle_close {cid} test_evidence_files do not bind test_evidence_sha256"))
    for k in ("reviewed_by", "reviewer_role", "review_method", "review_receipt_id"):
        if not _is_str(pl.get(k)):
            errs.append(_err("LEDGER_CORRUPT", f"cycle_close {cid} {k} missing"))
    for k in ("reviewer_workstation", "author_workstation"):
        if not isinstance(pl.get(k), str):
            errs.append(_err("LEDGER_CORRUPT", f"cycle_close {cid} {k} must be a string"))
    if _is_str(pl.get("reviewer_workstation")) and _is_str(pl.get("author_workstation")):
        if (_norm(pl["reviewer_workstation"]).replace("\\", "/").lower()
                == _norm(pl["author_workstation"]).replace("\\", "/").lower()):
            errs.append(_err("LEDGER_CORRUPT", f"cycle_close {cid} reviewer workstation equals author workstation"))
    if pl.get("review_verdict") != "PASS" or pl.get("independent_review") is not True:
        errs.append(_err("LEDGER_CORRUPT", f"cycle_close {cid} review receipt verdict/independent flag invalid"))
    if not is_sha256(pl.get("review_receipt_sha256")):
        errs.append(_err("LEDGER_CORRUPT", f"cycle_close {cid} review_receipt_sha256 invalid"))
    if not is_sha256(pl.get("sop_application_receipt_sha256")):
        errs.append(_err("LEDGER_CORRUPT", f"cycle_close {cid} SOP application receipt sha invalid"))
    for k in ("sop_application_receipt_id", "sop_application_ref", "sop_applied_by",
              "sop_version"):
        if not _is_str(pl.get(k)):
            errs.append(_err("LEDGER_CORRUPT", f"cycle_close {cid} {k} missing"))
    if pl.get("sop_application_status") not in ("applied_to_verified_derivative", "merged", "applied"):
        errs.append(_err("LEDGER_CORRUPT", f"cycle_close {cid} SOP application status invalid"))
    if not isinstance(pl.get("sop_sections"), list) or not pl["sop_sections"] or not all(_is_str(x) for x in pl["sop_sections"]):
        errs.append(_err("LEDGER_CORRUPT", f"cycle_close {cid} SOP sections invalid"))
    now_utc = dt.datetime.now(dt.timezone.utc)
    ap_ts = _parse_ts(pl.get("sop_applied_at"))
    rv_ts = _parse_ts(pl.get("reviewed_at"))
    if ap_ts is None:
        errs.append(_err("LEDGER_CORRUPT", f"cycle_close {cid} SOP applied_at invalid"))
    elif ap_ts > now_utc:
        errs.append(_err("LEDGER_CORRUPT", f"cycle_close {cid} SOP applied_at is in the future"))
    if rv_ts is None:
        errs.append(_err("LEDGER_CORRUPT", f"cycle_close {cid} reviewed_at invalid"))
    elif rv_ts > now_utc:
        errs.append(_err("LEDGER_CORRUPT", f"cycle_close {cid} reviewed_at is in the future"))
    if ap_ts is not None and rv_ts is not None and rv_ts < ap_ts:
        errs.append(_err("LEDGER_CORRUPT", f"cycle_close {cid} reviewed_at precedes SOP applied_at"))
    if not _is_str(pl.get("closed_at")):
        errs.append(_err("LEDGER_CORRUPT", f"cycle_close {cid} closed_at missing"))
    return errs


def _validate_ledger(payloads, *, verified_keys, root_snapshot_by_key, inputs_ok):
    """Validate ledger payload structure and per-cycle coverage currency.

    Coverage is judged ONLY for the roots covered by each cycle, against the
    stored per-root member/evidence snapshot; the full-input digest is never
    compared, so unrelated new revisions, replayed rows or new batches do not
    invalidate old coverage.  A closed/open cycle whose covered root was
    changed, deleted or rolled back becomes stale, raises an error, and its
    roots are not cleared; other valid cycles keep their cleared coverage.
    Returns (cycles, order, cleared, coverage_valid, stale_cycles, errors, alerts).
    """
    errors = []
    cycles = {}
    order = []
    claimed_roots = set()
    prev_cadence = None
    cadence_changes = []
    for i, pl in enumerate(payloads, start=1):
        if not isinstance(pl, dict):
            errors.append(_err("LEDGER_CORRUPT", f"ledger payload {i} is not an object"))
            continue
        if pl.get("schema") != LEDGER_SCHEMA:
            errors.append(_err("LEDGER_CORRUPT", f"ledger payload {i} has wrong schema"))
            continue
        etype = pl.get("type")
        if etype not in LEDGER_ENTRY_TYPES:
            errors.append(_err("LEDGER_CORRUPT", f"ledger payload {i} has unknown type {etype!r}"))
            continue
        cid = pl.get("cycle_id")
        if etype == "cycle_open":
            c, cerrs = _validate_cycle_open_payload(pl, i, claimed_roots, cycles, prev_cadence)
            if cerrs:
                errors.extend(cerrs)
            if c is not None:
                cycles[cid] = c
                order.append(cid)
                prev_cadence = c["cadence"]
                if c.get("cadence_change"):
                    cadence_changes.append({
                        "cycle_id": cid, "cadence": c["cadence"],
                        "cadence_change": c["cadence_change"],
                        "opened_at": c.get("opened_at"),
                    })
            continue
        # cycle_close
        if not _is_str(cid) or cid not in cycles:
            errors.append(_err("LEDGER_CORRUPT", f"cycle_close for unknown cycle {cid!r}"))
            continue
        c = cycles[cid]
        if c["status"] == "closed":
            errors.append(_err("LEDGER_CORRUPT", f"duplicate cycle_close for {cid}"))
            continue
        cerrs = _validate_close_payload(pl, cid, c)
        if cerrs:
            errors.extend(cerrs)
            c["structurally_valid"] = False
            continue
        c["status"] = "closed"
        c["close"] = pl

    structural_errors = bool(errors)
    coverage_valid = bool(inputs_ok) and not structural_errors
    cleared = []
    stale_cycles = []
    alerts = []
    # structural corruption invalidates overall coverage
    for cid in order:
        c = cycles[cid]
        if not c.get("structurally_valid", True):
            coverage_valid = False
    for cid in order:
        c = cycles[cid]
        c["coverage_valid"] = False
        c["coverage_error"] = None
        if not c.get("structurally_valid", True) or structural_errors:
            c["coverage_error"] = "STRUCTURAL"
            coverage_valid = False
            continue
        if not inputs_ok:
            c["coverage_error"] = "INPUTS_INCOMPLETE"
            coverage_valid = False
            continue
        cov = c["coverage_root_keys"]
        stored = c["coverage_root_snapshots"]
        bad_roots = []
        reasons = {}
        for r in cov:
            if r not in stored:
                bad_roots.append(r)
                reasons[r] = "NO_STORED_SNAPSHOT"
            elif r not in verified_keys:
                bad_roots.append(r)
                reasons[r] = "DELETED_ROLLED_BACK_OR_NOT_VERIFIED"
            elif r not in root_snapshot_by_key:
                bad_roots.append(r)
                reasons[r] = "MISSING_CURRENT_SNAPSHOT"
            elif stored.get(r) != root_snapshot_by_key[r]:
                bad_roots.append(r)
                reasons[r] = "EVIDENCE_OR_MEMBER_CHANGED"
        now_group = _coverage_group_snapshot(cov, root_snapshot_by_key)
        if not bad_roots and now_group != c["coverage_snapshot_sha256"]:
            # belt-and-braces if a stored mapping was tampered consistently
            bad_roots = list(cov)
            reasons = {r: "GROUP_SNAPSHOT_CHANGED" for r in cov}
        if bad_roots:
            coverage_valid = False
            c["coverage_valid"] = False
            c["coverage_error"] = "COVERAGE_ROOT_CHANGED"
            c["stale_root_keys"] = sorted(bad_roots)
            c["stale_reasons"] = {r: reasons.get(r) for r in sorted(bad_roots)}
            stale_cycles.append(cid)
            errors.append(_err(
                "LEDGER_COVERAGE_ROOT_CHANGED",
                f"cycle {cid} ({c['status']}) covered root(s) changed/deleted/rolled back: {sorted(bad_roots)}",
                cycle_id=cid, cycle_status=c["status"],
                roots=sorted(bad_roots), reasons=c["stale_reasons"],
            ))
            alerts.append({
                "code": "COVERAGE_INVALIDATED_OR_ROLLED_BACK",
                "cycle_id": cid, "cycle_status": c["status"],
                "revision_roots": sorted(bad_roots),
                "detail": "covered root evidence changed/deleted or rolled back; only this cycle is invalidated",
            })
            continue
        c["coverage_valid"] = True
        if c["status"] == "closed":
            for r in cov:
                if r not in cleared:
                    cleared.append(r)
    ledger_cadence = {
        "effective_cadence": prev_cadence,
        "has_cycles": bool(order),
        "cadence_change_count": len(cadence_changes),
        "cadence_changes": cadence_changes,
    }
    return cycles, order, cleared, coverage_valid, stale_cycles, errors, alerts, ledger_cadence


# =============================================================== close evidence
def _read_bytes_file(path, label, missing_code, empty_code=None):
    if not _is_str(path):
        raise ReviewCycleError(missing_code, f"{label} path is required")
    p = Path(path)
    if not p.is_file():
        raise ReviewCycleError(missing_code, f"{label} not found: {path}")
    try:
        data = p.read_bytes()
    except Exception as exc:
        raise ReviewCycleError(missing_code, f"cannot read {label}: {exc}") from exc
    if not data:
        raise ReviewCycleError(empty_code or missing_code, f"{label} is empty: {path}")
    return p, data


def _verify_sop_file(path, label, expected_sha256):
    code_base = label.upper()
    p, data = _read_bytes_file(path, label, f"{code_base}_FILE_MISSING", f"{code_base}_FILE_EMPTY")
    actual = sha256_bytes(data)
    if expected_sha256 is not None:
        if not is_sha256(expected_sha256):
            raise ReviewCycleError("BAD_SHA256_FIELD", f"{label} pinned sha256 must be 64-hex lowercase")
        if actual != expected_sha256:
            raise ReviewCycleError(f"{code_base}_SHA256_MISMATCH",
                                   f"{label} file bytes do not match the pinned sha256",
                                   {"actual": actual, "expected": expected_sha256})
    return p, actual, len(data)


def _verify_test_evidence_file(path, pinned_sha, sop_before_sha, sop_after_sha):
    """Verify an actual test-results artefact.

    Accepts either a JSON result object (tests_run/tests + ok or result=OK/PASS
    + zero failures; sop_after_sha256, when present, must bind the actual SOP
    after digest) or a unittest-style text log containing a truthful
    "Ran N tests" + OK summary without FAILED.  A non-passing file is rejected;
    the independent review receipt separately binds the file digest and SOP
    digests.
    """
    p, data = _read_bytes_file(path, "test evidence file",
                               "TEST_EVIDENCE_FILE_MISSING", "TEST_EVIDENCE_FILE_EMPTY")
    actual = sha256_bytes(data)
    if pinned_sha is not None:
        if not is_sha256(pinned_sha):
            raise ReviewCycleError("BAD_SHA256_FIELD", "test evidence pinned sha256 must be 64-hex lowercase")
        if actual != pinned_sha:
            raise ReviewCycleError("TEST_EVIDENCE_SHA256_MISMATCH",
                                   "test evidence file bytes do not match the pinned sha256",
                                   {"actual": actual, "expected": pinned_sha})
    text = None
    try:
        text = data.decode("utf-8")
    except Exception:
        text = None
    obj = None
    if text is not None:
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                obj = parsed
        except Exception:
            obj = None
    if obj is not None:
        schema = obj.get("schema")
        if schema is not None and schema != TEST_EVIDENCE_SCHEMA:
            raise ReviewCycleError("TEST_EVIDENCE_CORRUPT", f"unexpected test evidence schema {schema!r}")
        if obj.get("sop_after_sha256") is not None and obj.get("sop_after_sha256") != sop_after_sha:
            raise ReviewCycleError("TEST_EVIDENCE_SOP_MISMATCH",
                                   "test evidence sop_after_sha256 does not match the actual reviewed SOP after digest",
                                   {"actual_sop_after_sha256": sop_after_sha,
                                    "test_evidence_sop_after_sha256": obj.get("sop_after_sha256")})
        if obj.get("sop_before_sha256") is not None and obj.get("sop_before_sha256") != sop_before_sha:
            raise ReviewCycleError("TEST_EVIDENCE_SOP_MISMATCH",
                                   "test evidence sop_before_sha256 does not match the actual SOP before digest")
        tests_run = None
        for k in ("tests_run", "tests", "total", "tests_total"):
            v = obj.get(k)
            if isinstance(v, int) and not isinstance(v, bool) and v >= 1:
                tests_run = v
                break
        tests_passed = None
        for k in ("tests_passed", "passed"):
            v = obj.get(k)
            if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
                tests_passed = v
                break
        failed = None
        for k in ("tests_failed", "failed", "failures", "errors"):
            v = obj.get(k)
            if isinstance(v, int) and not isinstance(v, bool):
                failed = v
                break
        if failed is not None and failed != 0:
            raise ReviewCycleError("TEST_EVIDENCE_NOT_PASSING",
                                   "test evidence reports failing tests",
                                   {"tests_run": tests_run, "tests_passed": tests_passed, "failed": failed})
        ok_flag = (obj.get("ok") is True
                   or str(obj.get("result", "")).upper() in ("OK", "PASS", "PASSED")
                   or str(obj.get("status", "")).lower() in ("ok", "pass", "passed"))
        if not ok_flag:
            raise ReviewCycleError("TEST_EVIDENCE_NOT_PASSING", "test evidence must report ok=true or result=OK/PASS")
        if tests_run is None:
            if tests_passed is not None and tests_passed >= 1:
                tests_run = tests_passed
            else:
                raise ReviewCycleError("TEST_EVIDENCE_NOT_PASSING",
                                       "test evidence must report a positive tests_run/tests count")
        skipped = None
        for k in ("tests_skipped", "skipped"):
            v = obj.get(k)
            if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
                skipped = v
                break
        if skipped is not None and skipped > tests_run:
            raise ReviewCycleError("TEST_EVIDENCE_NOT_PASSING", "skipped tests exceed tests_run")
        if tests_passed is None:
            tests_passed = tests_run - (failed or 0) - (skipped or 0)
        if tests_passed < 1 or tests_passed > tests_run:
            raise ReviewCycleError("TEST_EVIDENCE_NOT_PASSING", "test evidence must report at least one actual passing test")
        if skipped is not None and tests_passed + skipped + (failed or 0) > tests_run:
            raise ReviewCycleError("TEST_EVIDENCE_NOT_PASSING", "test counts exceed tests_run")
        return {
            "file": p.name, "sha256": actual, "schema": schema or TEST_EVIDENCE_SCHEMA,
            "tests_run": tests_run, "tests_passed": tests_passed, "tests_failed": failed or 0,
            "tests_skipped": skipped,
            "ok": True,
            "sop_after_sha256": obj.get("sop_after_sha256"),
        }
    # text log fallback: unittest-style summary
    if text is None:
        raise ReviewCycleError("TEST_EVIDENCE_CORRUPT", "test evidence is not UTF-8 text/JSON")
    m = re.search(r"Ran (\d+) tests? in", text)
    ok_line = re.search(r"(?m)^OK(?:\s|$)", text)
    failed_line = re.search(r"(?m)^FAILED(?:\s|\()", text)
    if not m or int(m.group(1)) < 1 or not ok_line or failed_line:
        raise ReviewCycleError("TEST_EVIDENCE_NOT_PASSING",
                               "text test evidence must contain a passing unittest summary (Ran N tests + OK, no FAILED)")
    n = int(m.group(1))
    skip_match = re.search(r"(?i)skipped\s*=\s*(\d+)", text)
    skipped = int(skip_match.group(1)) if skip_match else 0
    if skipped >= n:
        raise ReviewCycleError("TEST_EVIDENCE_NOT_PASSING", "all tests were skipped")
    return {
        "file": p.name, "sha256": actual, "schema": "text/unittest-log",
        "tests_run": n, "tests_passed": n - skipped, "tests_failed": 0,
        "tests_skipped": skipped, "ok": True,
        "sop_after_sha256": None,
    }


def _verify_review_receipt(path, pinned_sha, *, cycle_id, coverage_root_keys, root_aliases,
                           coverage_snapshot_sha256, sop_before_sha, sop_after_sha,
                           improvements, test_evidence_sha256, sop_application_receipt_sha256,
                           reviewed_by=None, reviewed_at=None):
    """Verify a pinned independent review receipt bound to the cycle coverage.

    The out-of-band --review-receipt-sha256 pin is the trust anchor; the receipt
    must bind this cycle_id, every coverage root ID, the actual SOP before/after
    digests, the concrete improvements, the actual test evidence digests and
    (when present) the coverage snapshot.  Self-reported CLI strings alone never
    pass.
    """
    p, data = _read_bytes_file(path, "independent review receipt",
                               "REVIEW_RECEIPT_MISSING", "REVIEW_RECEIPT_EMPTY")
    actual = sha256_bytes(data)
    if pinned_sha is None:
        raise ReviewCycleError("REVIEW_RECEIPT_UNPINNED",
                               "independent review receipt needs an out-of-band --review-receipt-sha256 pin")
    if not is_sha256(pinned_sha):
        raise ReviewCycleError("BAD_SHA256_FIELD", "--review-receipt-sha256 must be 64-hex lowercase")
    if actual != pinned_sha:
        raise ReviewCycleError("REVIEW_RECEIPT_SHA256_MISMATCH",
                               "review receipt bytes do not match the pinned sha256",
                               {"actual": actual, "expected": pinned_sha})
    try:
        obj = json.loads(data.decode("utf-8"))
    except Exception as exc:
        raise ReviewCycleError("REVIEW_RECEIPT_CORRUPT", f"review receipt is not JSON: {exc}") from exc
    if not isinstance(obj, dict):
        raise ReviewCycleError("REVIEW_RECEIPT_CORRUPT", "review receipt must be a JSON object")
    schema = obj.get("schema")
    if schema is not None and not _is_str(schema):
        raise ReviewCycleError("REVIEW_RECEIPT_CORRUPT", "review receipt schema must be a non-empty string")
    verdict = obj.get("verdict", obj.get("review_verdict"))
    if verdict != "PASS":
        raise ReviewCycleError("REVIEW_RECEIPT_NOT_PASS", "review receipt verdict must be PASS")
    ind = obj.get("independent_review")
    if ind is None:
        ind = obj.get("independent")
    if ind is not True:
        raise ReviewCycleError("REVIEW_RECEIPT_NOT_INDEPENDENT",
                               "review receipt must record an independent review (independent_review=true)")
    method = obj.get("review_method", obj.get("method"))
    if method is not None and not _is_str(method):
        raise ReviewCycleError("REVIEW_RECEIPT_CORRUPT", "review receipt review_method must be a non-empty string")
    receipt_id = obj.get("receipt_id", obj.get("reviewId", obj.get("id")))
    if not _is_str(receipt_id):
        raise ReviewCycleError("REVIEW_RECEIPT_CORRUPT", "review receipt receipt_id is required")
    if obj.get("cycle_id") != cycle_id:
        raise ReviewCycleError("REVIEW_RECEIPT_CYCLE_MISMATCH",
                               "review receipt is not bound to this cycle_id",
                               {"receipt_cycle_id": obj.get("cycle_id"), "cycle_id": cycle_id})
    # coverage IDs binding: accept canonical root keys or their raw aliases
    alias_to_key = {}
    for rk in coverage_root_keys:
        alias_to_key[rk] = rk
        al = root_aliases.get(rk)
        if _is_str(al):
            alias_to_key[_norm(al)] = rk
    rc = None
    for k in ("coverage_root_keys", "covered_root_keys", "coverage_ids",
              "reviewed_coverage_ids", "coverage_root_ids"):
        if k in obj:
            rc = obj.get(k)
            break
    if not isinstance(rc, list) or not rc or not all(_is_str(x) for x in rc):
        raise ReviewCycleError("REVIEW_RECEIPT_COVERAGE_MISMATCH",
                               "review receipt must list the covered root IDs (coverage_root_keys)")
    mapped = []
    unknown = []
    for x in rc:
        key = alias_to_key.get(x) or alias_to_key.get(_norm(x))
        if key is None:
            unknown.append(x)
        else:
            mapped.append(key)
    cov_set = set(coverage_root_keys)
    if unknown or set(mapped) != cov_set or len(mapped) != len(rc):
        raise ReviewCycleError(
            "REVIEW_RECEIPT_COVERAGE_MISMATCH",
            "review receipt coverage IDs do not exactly bind this cycle's coverage",
            {"unknown": unknown[:20], "missing": sorted(cov_set - set(mapped))[:20],
             "unexpected": sorted(set(mapped) - cov_set)[:20], "receipt_count": len(rc),
             "coverage_count": len(coverage_root_keys)},
        )
    if "coverage_count" in obj and obj.get("coverage_count") != len(coverage_root_keys):
        raise ReviewCycleError("REVIEW_RECEIPT_COVERAGE_MISMATCH",
                               "review receipt coverage_count does not match the cycle coverage count",
                               {"receipt": obj.get("coverage_count"), "coverage": len(coverage_root_keys)})
    if "coverage_snapshot_sha256" in obj and obj.get("coverage_snapshot_sha256") != coverage_snapshot_sha256:
        raise ReviewCycleError("REVIEW_RECEIPT_SNAPSHOT_MISMATCH",
                               "review receipt coverage_snapshot_sha256 does not match the actual coverage snapshot",
                               {"receipt": obj.get("coverage_snapshot_sha256"),
                                "actual": coverage_snapshot_sha256})
    sb = obj.get("sop_before_sha256")
    sa = obj.get("sop_after_sha256")
    sop_obj = obj.get("sop") if isinstance(obj.get("sop"), dict) else {}
    if sb is None:
        sb = sop_obj.get("before_sha256")
    if sa is None:
        sa = sop_obj.get("after_sha256")
    if sb != sop_before_sha or sa != sop_after_sha:
        raise ReviewCycleError("REVIEW_RECEIPT_SOP_MISMATCH",
                               "review receipt SOP before/after digests do not match the actual SOP files",
                               {"receipt_before": sb, "receipt_after": sa,
                                "actual_before": sop_before_sha, "actual_after": sop_after_sha})
    if sb == sa:
        raise ReviewCycleError("SOP_VERSION_UNCHANGED", "SOP before and after digests must differ")
    r_imps = obj.get("improvements")
    norm_imps = sorted({_norm(x) for x in improvements})
    if not isinstance(r_imps, list) or not r_imps or not all(_is_str(x) for x in r_imps):
        raise ReviewCycleError("REVIEW_RECEIPT_IMPROVEMENTS_MISMATCH",
                               "review receipt must bind concrete improvements")
    if sorted({_norm(x) for x in r_imps}) != norm_imps:
        raise ReviewCycleError("REVIEW_RECEIPT_IMPROVEMENTS_MISMATCH",
                               "review receipt improvements do not match the supplied improvements",
                               {"receipt": r_imps, "supplied": list(improvements)})
    r_te = obj.get("test_evidence_sha256")
    if (not isinstance(r_te, list) or not r_te or not all(is_sha256(x) for x in r_te)
            or sorted(set(r_te)) != sorted(set(test_evidence_sha256))):
        raise ReviewCycleError("REVIEW_RECEIPT_TEST_EVIDENCE_MISMATCH",
                               "review receipt test_evidence_sha256 does not match the actual test evidence files",
                               {"receipt": r_te, "actual": sorted(set(test_evidence_sha256))})
    receipt_app_sha = None
    for k in ("sop_application_receipt_sha256", "sop_apply_receipt_sha256",
              "application_receipt_sha256"):
        if k in obj:
            receipt_app_sha = obj.get(k)
            break
    if receipt_app_sha != sop_application_receipt_sha256:
        raise ReviewCycleError("REVIEW_RECEIPT_APPLICATION_MISMATCH",
                               "independent review receipt must bind the actual SOP application receipt digest",
                               {"receipt": receipt_app_sha,
                                "actual": sop_application_receipt_sha256})
    r_by = obj.get("reviewed_by", obj.get("reviewer", obj.get("reviewer_name")))
    if not _is_str(r_by):
        raise ReviewCycleError("REVIEW_RECEIPT_CORRUPT", "review receipt reviewed_by is required")
    r_role = obj.get("reviewer_role", obj.get("reviewerRole")) or "not_recorded"
    if not _is_str(r_role):
        raise ReviewCycleError("REVIEW_RECEIPT_CORRUPT", "review receipt reviewer_role must be non-empty")
    r_ws = obj.get("reviewer_workstation", obj.get("reviewerWorkstation")) or ""
    a_ws = obj.get("author_workstation", obj.get("authorWorkstation")) or ""
    if not isinstance(r_ws, str) or not isinstance(a_ws, str):
        raise ReviewCycleError("REVIEW_RECEIPT_CORRUPT", "review receipt workstation fields must be strings")
    if r_ws and a_ws and (_norm(r_ws).replace("\\", "/").lower()
                          == _norm(a_ws).replace("\\", "/").lower()):
        raise ReviewCycleError("REVIEW_RECEIPT_NOT_INDEPENDENT",
                               "review receipt reviewer workstation must differ from the author workstation")
    r_at = obj.get("reviewed_at", obj.get("createdAt"))
    if _parse_ts(r_at) is None:
        raise ReviewCycleError("REVIEW_RECEIPT_CORRUPT", "review receipt reviewed_at must be an ISO timestamp")
    if _parse_ts(r_at) > dt.datetime.now(dt.timezone.utc):
        raise ReviewCycleError("REVIEW_RECEIPT_FUTURE_TIME", "review receipt reviewed_at is in the future")
    if reviewed_by is not None and _norm(reviewed_by) != _norm(r_by):
        raise ReviewCycleError("REVIEWED_BY_MISMATCH",
                               "--reviewed-by does not match the independent review receipt reviewed_by",
                               {"cli": reviewed_by, "receipt": r_by})
    if reviewed_at is not None:
        if _parse_ts(reviewed_at) is None or _parse_ts(reviewed_at) != _parse_ts(r_at):
            raise ReviewCycleError("REVIEWED_AT_MISMATCH",
                                   "--reviewed-at does not match the independent review receipt reviewed_at")
    return {
        "receipt_id": _norm(receipt_id), "sha256": actual,
        "schema": schema or "unspecified", "verdict": "PASS",
        "independent_review": True,
        "review_method": _norm(method) if _is_str(method) else "not_recorded",
        "reviewed_by": _norm(r_by), "reviewer_role": _norm(r_role),
        "reviewer_workstation": _norm(r_ws) if r_ws else "",
        "author_workstation": _norm(a_ws) if a_ws else "",
        "reviewed_at": r_at.strip(),
        "coverage_root_keys": sorted(coverage_root_keys),
        "coverage_count": len(coverage_root_keys),
        "coverage_snapshot_sha256": coverage_snapshot_sha256,
        "sop_before_sha256": sop_before_sha, "sop_after_sha256": sop_after_sha,
        "sop_application_receipt_sha256": sop_application_receipt_sha256,
        "improvements": [_norm(x) for x in improvements],
        "test_evidence_sha256": sorted(set(test_evidence_sha256)),
    }


SOP_APPLICATION_RECEIPT_SCHEMA = "ctamap.sop.review-cycle.sop-application-receipt.v1"


def _verify_sop_application_receipt(path, pinned_sha, *, sop_before_sha, sop_after_sha,
                                    improvements, test_evidence_sha256):
    """Verify an out-of-band pinned receipt proving the reviewed SOP/test
    improvement was actually merged or applied to a referenced local version.
    The trust anchor is the externally supplied receipt digest; the file must
    bind before/after SOP bytes, specific version/sections, change reference and
    the actual test-evidence digests.  Merely providing two temporary SOP
    files without this proof never clears a cycle.
    """
    p, data = _read_bytes_file(path, "SOP application receipt",
                               "SOP_APPLICATION_RECEIPT_MISSING", "SOP_APPLICATION_RECEIPT_EMPTY")
    actual = sha256_bytes(data)
    if pinned_sha is None:
        raise ReviewCycleError("SOP_APPLICATION_RECEIPT_UNPINNED",
                               "SOP application receipt needs an out-of-band pinned sha256")
    if not is_sha256(pinned_sha):
        raise ReviewCycleError("BAD_SHA256_FIELD", "SOP application receipt sha256 must be 64-hex lowercase")
    if actual != pinned_sha:
        raise ReviewCycleError("SOP_APPLICATION_RECEIPT_SHA256_MISMATCH",
                               "SOP application receipt bytes do not match pinned sha256",
                               {"actual": actual, "expected": pinned_sha})
    try:
        obj = json.loads(data.decode("utf-8"))
    except Exception as exc:
        raise ReviewCycleError("SOP_APPLICATION_RECEIPT_CORRUPT", f"invalid SOP application receipt JSON: {exc}") from exc
    allowed_app_schemas = {SOP_APPLICATION_RECEIPT_SCHEMA,
                           "ctamap.sop.review-cycle.sop-apply-receipt.v1"}
    if not isinstance(obj, dict) or obj.get("schema") not in allowed_app_schemas:
        raise ReviewCycleError("SOP_APPLICATION_RECEIPT_CORRUPT",
                               "SOP application receipt schema is not supported")
    if not _is_str(obj.get("receipt_id", obj.get("id"))):
        raise ReviewCycleError("SOP_APPLICATION_RECEIPT_CORRUPT", "receipt_id is required")
    app_status = obj.get("application_status", obj.get("status"))
    if app_status not in ("applied_to_verified_derivative", "merged", "applied"):
        raise ReviewCycleError("SOP_APPLICATION_NOT_APPLIED",
                               "SOP/test improvement must be recorded as applied_to_verified_derivative, merged or applied")
    app_ref = obj.get("application_ref", obj.get("apply_ref", obj.get("merge_ref", obj.get("commit"))))
    app_by = obj.get("applied_by", obj.get("changed_by", obj.get("merged_by")))
    sop_version = obj.get("sop_version", obj.get("version"))
    for label, val in (("application_ref", app_ref), ("applied_by", app_by), ("sop_version", sop_version)):
        if not _is_str(val):
            raise ReviewCycleError("SOP_APPLICATION_RECEIPT_CORRUPT", f"{label} is required")
    sections = obj.get("sop_sections")
    if sections is None and _is_str(obj.get("sop_section")):
        sections = [obj.get("sop_section")]
    if sections is None and _is_str(obj.get("section")):
        sections = [obj.get("section")]
    if not isinstance(sections, list) or not sections or not all(_is_str(x) for x in sections):
        raise ReviewCycleError("SOP_APPLICATION_RECEIPT_CORRUPT", "sop_sections must be a non-empty string list")
    if obj.get("sop_before_sha256") != sop_before_sha or obj.get("sop_after_sha256") != sop_after_sha:
        raise ReviewCycleError("SOP_APPLICATION_RECEIPT_SOP_MISMATCH",
                               "SOP application receipt before/after digests do not match the actual files")
    r_imps = obj.get("improvements")
    if (not isinstance(r_imps, list) or not r_imps or not all(_is_str(x) for x in r_imps)
            or sorted({_norm(x) for x in r_imps}) != sorted({_norm(x) for x in improvements})):
        raise ReviewCycleError("SOP_APPLICATION_RECEIPT_IMPROVEMENTS_MISMATCH",
                               "SOP application receipt must bind concrete improvements")
    r_te = obj.get("test_evidence_sha256")
    if (not isinstance(r_te, list) or not r_te or not all(is_sha256(x) for x in r_te)
            or sorted(set(r_te)) != sorted(set(test_evidence_sha256))):
        raise ReviewCycleError("SOP_APPLICATION_RECEIPT_TEST_MISMATCH",
                               "SOP application receipt must bind actual test evidence digests")
    at = obj.get("applied_at", obj.get("recorded_at", obj.get("created_at")))
    parsed = _parse_ts(at)
    if parsed is None:
        raise ReviewCycleError("SOP_APPLICATION_RECEIPT_CORRUPT", "applied_at must be an ISO timestamp")
    if parsed > dt.datetime.now(dt.timezone.utc):
        raise ReviewCycleError("SOP_APPLICATION_FUTURE_TIME", "SOP application applied_at is in the future")
    return {
        "receipt_id": _norm(obj.get("receipt_id", obj.get("id"))), "sha256": actual,
        "application_status": app_status,
        "application_ref": _norm(app_ref),
        "applied_by": _norm(app_by), "applied_at": at.strip(),
        "sop_version": _norm(sop_version),
        "sop_sections": [_norm(x) for x in sections],
        "sop_before_sha256": sop_before_sha, "sop_after_sha256": sop_after_sha,
        "improvements": [_norm(x) for x in improvements],
        "test_evidence_sha256": sorted(set(test_evidence_sha256)),
        "test_improvement_ref": (_norm(obj.get("test_improvement_ref"))
                                 if _is_str(obj.get("test_improvement_ref")) else None),
    }


def _verify_close_evidence(*, cycle_id, coverage_root_keys, root_aliases,
                           coverage_snapshot_sha256, sop_before_file, sop_after_file,
                           sop_before_sha256=None, sop_after_sha256=None,
                           improvements=None, test_evidence_files=None,
                           test_evidence_sha256=None,
                           sop_application_receipt_file=None, sop_application_receipt_sha256=None,
                           review_receipt_file=None, review_receipt_sha256=None,
                           reviewed_by=None, reviewed_at=None):
    imps = [x.strip() for x in (improvements or []) if _is_str(x)]
    if not imps:
        raise ReviewCycleError("IMPROVEMENTS_REQUIRED",
                               "at least one concrete improvement is required to clear a cycle")
    # 1) actual SOP before/after files (read-only; never edited)
    before_path, before_actual, before_bytes = _verify_sop_file(
        sop_before_file, "sop_before", sop_before_sha256)
    after_path, after_actual, after_bytes = _verify_sop_file(
        sop_after_file, "sop_after", sop_after_sha256)
    if before_actual == after_actual:
        raise ReviewCycleError("SOP_VERSION_UNCHANGED",
                               "actual SOP before and after file bytes are identical; no reviewed change")
    if before_path.resolve() == after_path.resolve():
        raise ReviewCycleError("SOP_VERSION_UNCHANGED", "SOP before and after must be different files")
    # 2) actual test-results files demonstrating a passing run against new SOP
    files = []
    if test_evidence_files is None or (isinstance(test_evidence_files, (list, tuple)) and len(test_evidence_files) == 0):
        raise ReviewCycleError("TEST_EVIDENCE_REQUIRED",
                               "at least one passing test-results file (--test-evidence-file) is required")
    if isinstance(test_evidence_files, str):
        test_evidence_files = [test_evidence_files]
    pins = list(test_evidence_sha256 or [])
    if any(not is_sha256(x) for x in pins):
        raise ReviewCycleError("BAD_SHA256_FIELD", "test evidence pinned sha256 must be 64-hex lowercase")
    pin_index = {p: None for p in pins}
    seen_paths = set()
    for fp in test_evidence_files:
        if not _is_str(fp):
            raise ReviewCycleError("TEST_EVIDENCE_REQUIRED", "test evidence file path must be non-empty")
        rp = Path(fp).resolve()
        if rp in seen_paths:
            raise ReviewCycleError("TEST_EVIDENCE_DUPLICATE", f"duplicate test evidence file path: {fp}")
        seen_paths.add(rp)
        entry = _verify_test_evidence_file(
            fp, None, before_actual, after_actual
        )
        files.append(entry)
    actual_shas = [f["sha256"] for f in files]
    if pins:
        if sorted(set(actual_shas)) != sorted(set(pins)):
            raise ReviewCycleError("TEST_EVIDENCE_SHA256_MISMATCH",
                                   "test evidence pinned sha256 list does not match the actual files",
                                   {"actual": sorted(set(actual_shas)), "pinned": sorted(set(pins))})
    # 3) independently pinned proof of actual SOP/test improvement application
    app_receipt = _verify_sop_application_receipt(
        sop_application_receipt_file, sop_application_receipt_sha256,
        sop_before_sha=before_actual, sop_after_sha=after_actual,
        improvements=imps, test_evidence_sha256=actual_shas,
    )
    # 4) trusted independent review receipt must bind the application receipt
    receipt = _verify_review_receipt(
        review_receipt_file, review_receipt_sha256,
        cycle_id=cycle_id, coverage_root_keys=coverage_root_keys,
        root_aliases=root_aliases,
        coverage_snapshot_sha256=coverage_snapshot_sha256,
        sop_before_sha=before_actual, sop_after_sha=after_actual,
        improvements=imps, test_evidence_sha256=actual_shas,
        sop_application_receipt_sha256=app_receipt["sha256"],
        reviewed_by=reviewed_by, reviewed_at=reviewed_at,
    )
    # 5) review must not predate the actual SOP application it reviews
    app_ts = _parse_ts(app_receipt["applied_at"])
    rev_ts = _parse_ts(receipt["reviewed_at"])
    if app_ts is None or rev_ts is None:
        raise ReviewCycleError("REVIEW_RECEIPT_CORRUPT",
                               "applied_at/reviewed_at could not be parsed for ordering check")
    if rev_ts < app_ts:
        raise ReviewCycleError(
            "REVIEW_RECEIPT_BEFORE_APPLICATION",
            "independent review reviewed_at must not precede SOP application applied_at",
            {"reviewed_at": receipt["reviewed_at"],
             "applied_at": app_receipt["applied_at"],
             "review_receipt_id": receipt["receipt_id"],
             "sop_application_receipt_id": app_receipt["receipt_id"]},
        )
    return {
        "sop_before_sha256": before_actual, "sop_after_sha256": after_actual,
        "sop_before_file": before_path.name, "sop_after_file": after_path.name,
        "sop_before_bytes": before_bytes, "sop_after_bytes": after_bytes,
        "improvements": imps,
        "test_evidence_sha256": sorted(set(actual_shas)),
        "test_evidence_files": sorted(files, key=lambda x: (x["file"], x["sha256"])),
        "application_receipt": app_receipt,
        "receipt": receipt,
    }


# ============================================================== ledger append
def _precheck_anchor_out(anchor_out, ledger_path=None):
    """Validate the anchor output BEFORE any ledger append."""
    if anchor_out is None:
        return None
    ap = Path(anchor_out)
    if ledger_path is not None:
        try:
            if ap.resolve() == Path(ledger_path).resolve():
                raise ReviewCycleError("ANCHOR_SAME_AS_LEDGER",
                                       "anchor_out must not be the ledger file itself")
        except OSError:
            pass
    try:
        check_writable_root(ap.parent.resolve())
    except BoundaryError as exc:
        raise ReviewCycleError("ANCHOR_ROOT_REJECTED", str(exc),
                               {"anchor_out": ap.name, "appended": False}) from exc
    try:
        safe_join(ap.parent, ap.name)
    except Exception as exc:
        raise ReviewCycleError("ANCHOR_PATH_REJECTED", f"invalid anchor path: {exc}",
                               {"anchor_out": ap.name, "appended": False}) from exc
    if ap.exists():
        raise ReviewCycleError("ANCHOR_EXISTS",
                               f"anchor file already exists (precheck failed before append): {anchor_out}",
                               {"anchor_out": ap.name, "appended": False, "ledger_unchanged": True})
    if ap.parent.exists() and not ap.parent.is_dir():
        raise ReviewCycleError("ANCHOR_PARENT_NOT_DIR", "anchor parent exists but is not a directory",
                               {"anchor_out": ap.name, "appended": False})
    try:
        ensure_dir(ap.parent)
    except OSError as exc:
        raise ReviewCycleError("ANCHOR_PARENT_UNWRITABLE", f"cannot prepare anchor directory: {exc}",
                               {"anchor_out": ap.name, "appended": False}) from exc
    return ap


def _prepare_ledger(ledger_path, pinned_sha=None, anchor_path=None):
    if ledger_path is None:
        raise ReviewCycleError("LEDGER_REQUIRED", "an existing or new --ledger path is required for this command")
    p = Path(ledger_path)
    try:
        check_writable_root(p.parent.resolve())
    except BoundaryError as exc:
        raise ReviewCycleError("LEDGER_ROOT_REJECTED", str(exc)) from exc
    if p.exists():
        if not p.is_file():
            raise ReviewCycleError("LEDGER_NOT_FILE", f"ledger path is not a file: {ledger_path}")
        info, errs = _read_ledger(p, pinned_sha=pinned_sha, anchor_path=anchor_path)
        if errs:
            raise ReviewCycleError(errs[0]["code"], errs[0]["message"], {"errors": errs})
        if not info["trusted"]:
            raise ReviewCycleError("LEDGER_UNTRUSTED", "existing ledger is not pinned/verified")
        return p, info
    return p, {"present": False, "entries": 0, "head_digest": None, "trusted": False}


def _append_ledger(ledger_path, payload, pinned_sha=None, anchor_path=None, anchor_out=None):
    p, _info = _prepare_ledger(ledger_path, pinned_sha, anchor_path)
    # Anchor output precheck happens strictly before the append so a known
    # collision/permission/path problem never leaves an unconfirmed entry.
    ap = _precheck_anchor_out(anchor_out, ledger_path=p)
    try:
        ensure_dir(p.parent)
        env = ChainedJsonl(p).append(payload)
        raw = p.read_bytes()
    except ValidationError as exc:
        raise ReviewCycleError("LEDGER_" + exc.code, exc.message) from exc
    sha_after = sha256_bytes(raw)
    result = {
        "entry_seq": env["seq"], "entry_sha256": env["sha256"],
        "ledger_sha256_after": sha_after, "ledger_head_digest": env["sha256"],
        "ledger_entries": env["seq"], "ledger_sha256_before": _info.get("sha256"),
        "anchor": None,
    }
    if ap is not None:
        data = (json.dumps({
            "schema": ANCHOR_SCHEMA, "ledger": p.name, "ledger_sha256": sha_after,
            "head_digest": env["sha256"], "entries": env["seq"], "updated_at": now_iso(),
        }, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
        try:
            write_new_file(ap.parent, ap.name, data)
        except Exception as exc:
            # The append is committed; return an explicit recoverable result
            # rather than losing which ledger state was written.
            result["anchor_error"] = {
                "code": "ANCHOR_WRITE_FAILED_AFTER_APPEND",
                "message": f"ledger append committed but anchor write failed: {type(exc).__name__}: {exc}",
            }
            result["recoverable"] = True
            result["recovery"] = {
                "appended": True,
                "entry_seq": env["seq"],
                "entry_sha256": env["sha256"],
                "ledger_sha256_after": sha_after,
                "ledger_head_digest": env["sha256"],
                "next_pin": sha_after,
                "action": "reuse --ledger-sha256 " + sha_after
                          + " (or a new --anchor-out path) for subsequent commands; the ledger entry is already durable",
            }
        else:
            result["anchor"] = {"path": ap.name, "sha256": sha256_bytes(data),
                                "ledger_sha256": sha_after}
    return result


CADENCE_CHANGE_RECEIPT_SCHEMA = "ctamap.sop.review-cycle.cadence-change-receipt.v1"


def _verify_cadence_change_receipt(path, pinned_sha, *, old_cadence, new_cadence,
                                   cycle_id, ledger_sha256_before, effective_from_root_key):
    """Verify a pinned threshold-change credential effective from this cycle.

    It binds old/new cadence, effective cycle ID and the ledger digest before
    the change; the unclosed pending tail remains in first-seen order.
    """
    p, data = _read_bytes_file(path, "cadence change receipt",
                               "CADENCE_CHANGE_RECEIPT_MISSING", "CADENCE_CHANGE_RECEIPT_EMPTY")
    actual = sha256_bytes(data)
    if pinned_sha is None:
        raise ReviewCycleError("CADENCE_CHANGE_RECEIPT_UNPINNED",
                               "cadence change receipt needs an out-of-band pinned sha256")
    if not is_sha256(pinned_sha):
        raise ReviewCycleError("BAD_SHA256_FIELD", "cadence change receipt sha256 must be 64-hex lowercase")
    if actual != pinned_sha:
        raise ReviewCycleError("CADENCE_CHANGE_RECEIPT_SHA256_MISMATCH",
                               "cadence change receipt bytes do not match pinned sha256",
                               {"actual": actual, "expected": pinned_sha})
    try:
        obj = json.loads(data.decode("utf-8"))
    except Exception as exc:
        raise ReviewCycleError("CADENCE_CHANGE_RECEIPT_CORRUPT", f"invalid JSON: {exc}") from exc
    if not isinstance(obj, dict) or obj.get("schema") != CADENCE_CHANGE_RECEIPT_SCHEMA:
        raise ReviewCycleError("CADENCE_CHANGE_RECEIPT_CORRUPT",
                               f"schema must be {CADENCE_CHANGE_RECEIPT_SCHEMA}")
    if obj.get("old_cadence") != old_cadence or obj.get("new_cadence") != new_cadence:
        raise ReviewCycleError("CADENCE_CHANGE_RECEIPT_MISMATCH", "old/new cadence do not match current request")
    if obj.get("effective_from_cycle_id") != cycle_id:
        raise ReviewCycleError("CADENCE_CHANGE_RECEIPT_MISMATCH", "effective_from_cycle_id must equal new cycle_id")
    if obj.get("effective_from_root_key") != effective_from_root_key:
        raise ReviewCycleError("CADENCE_CHANGE_RECEIPT_MISMATCH", "effective_from_root_key must equal the first pending root")
    if not is_sha256(ledger_sha256_before) or obj.get("ledger_sha256_before") != ledger_sha256_before:
        raise ReviewCycleError("CADENCE_CHANGE_RECEIPT_MISMATCH", "ledger_sha256_before does not match pinned ledger")
    if obj.get("verdict") != "PASS" or obj.get("reviewed") is not True:
        raise ReviewCycleError("CADENCE_CHANGE_RECEIPT_NOT_APPROVED", "cadence change must have reviewed=true and verdict=PASS")
    if not _is_str(obj.get("changed_by")) or not _is_str(obj.get("reason")):
        raise ReviewCycleError("CADENCE_CHANGE_RECEIPT_CORRUPT", "changed_by and reason are required")
    at = obj.get("effective_at")
    parsed = _parse_ts(at)
    if parsed is None or parsed > dt.datetime.now(dt.timezone.utc):
        raise ReviewCycleError("CADENCE_CHANGE_RECEIPT_CORRUPT", "effective_at must be a non-future ISO timestamp")
    return {
        "old_cadence": old_cadence, "new_cadence": new_cadence,
        "effective_from_cycle_id": cycle_id, "effective_from_root_key": effective_from_root_key,
        "effective_at": at.strip(), "ledger_sha256_before": ledger_sha256_before,
        "credential_sha256": actual,
        "changed_by": _norm(obj["changed_by"]), "reason": _norm(obj["reason"]),
    }


def _next_cycle_id(status):
    ts = now_iso().replace("-", "").replace(":", "").replace("+", "p").replace("T", "-")
    return f"CYCLE-{ts}-{status['cycles']['cycles_completed'] + 1:03d}"


def open_cycle(ledger_path, *, evidence_root=None, evidence_manifest=None,
               evidence_manifest_sha256=None, history=None, history_sha256=None,
               revision_map=None, revision_map_sha256=None,
               ledger_sha256=None, ledger_anchor=None, cadence=DEFAULT_CADENCE,
               require=("history", "evidence"), note="", cycle_id=None, anchor_out=None,
               cadence_change_file=None, cadence_change_sha256=None):
    """Append a cycle_open entry for the next cadence block of pending verified roots."""
    _precheck_anchor_out(anchor_out, ledger_path=ledger_path)
    _p, ledger_before = _prepare_ledger(ledger_path, pinned_sha=ledger_sha256, anchor_path=ledger_anchor)
    status = _compute_status(
        evidence_root=evidence_root, evidence_manifest=evidence_manifest,
        evidence_manifest_sha256=evidence_manifest_sha256, history=history,
        history_sha256=history_sha256, revision_map=revision_map,
        revision_map_sha256=revision_map_sha256, ledger=ledger_path,
        ledger_sha256=ledger_sha256, ledger_anchor=ledger_anchor, cadence=cadence,
        require=require,
    )
    if not status["ok"]:
        raise ReviewCycleError("STATUS_NOT_OK", "cannot open cycle: status is not ok/complete",
                               {"errors": status["errors"], "missing_inputs": status["missing_inputs"]})
    open_cycles = [c for c in status["ledger_cycles"] if c["status"] == "open"]
    if open_cycles:
        raise ReviewCycleError("CYCLE_ALREADY_OPEN",
                               "an open cycle already exists; close it before opening another",
                               {"cycle_ids": [c["cycle_id"] for c in open_cycles]})
    cid = cycle_id or _next_cycle_id(status)
    if not _is_str(cid) or not CYCLE_ID_RE.match(cid):
        raise ReviewCycleError("BAD_CYCLE_ID", f"invalid cycle_id {cid!r}")
    existing_ids = {c["cycle_id"] for c in status["ledger_cycles"]}
    if cid in existing_ids:
        raise ReviewCycleError("CYCLE_ID_EXISTS", f"cycle_id already exists: {cid}")
    prior_cadence = status.get("effective_cadence") if status.get("ledger_cycles") else None
    cadence_change = None
    if prior_cadence is not None and cadence != prior_cadence:
        cadence_change = _verify_cadence_change_receipt(
            cadence_change_file, cadence_change_sha256,
            old_cadence=prior_cadence, new_cadence=cadence,
            cycle_id=cid, ledger_sha256_before=ledger_before.get("sha256"),
            effective_from_root_key=(status["pending_review_root_keys"][0]
                                     if status["pending_review_root_keys"] else None),
        )
    elif cadence_change_file is not None or cadence_change_sha256 is not None:
        raise ReviewCycleError("CADENCE_CHANGE_NOT_REQUIRED",
                               "cadence change receipt supplied but no cadence change is needed")
    if status["pending_review_root_count"] < cadence:
        raise ReviewCycleError("NO_CYCLE_DUE", "no review cycle is due at requested cadence",
                               {"pending": status["pending_review_root_count"], "cadence": cadence})
    # Keep pinned first-seen order in the stored coverage IDs; only the
    # snapshot function sorts internally after group membership is selected.
    coverage = status["pending_review_root_keys"][:cadence]
    if not coverage:
        raise ReviewCycleError("NO_PENDING_COVERAGE", "no pending verified roots to cover")
    root_snap_by_key, _snaps = _root_snapshot_digests(status["root_events"])
    missing_snap = [r for r in coverage if r not in root_snap_by_key]
    if missing_snap:
        raise ReviewCycleError("COVERAGE_SNAPSHOT_MISSING",
                               "pending verified roots lack a snapshot", {"roots": missing_snap[:20]})
    root_snaps = {r: root_snap_by_key[r] for r in coverage}
    snap_sha = _coverage_group_snapshot(coverage, root_snaps)
    payload = {
        "schema": LEDGER_SCHEMA, "type": "cycle_open", "cycle_id": cid,
        "opened_at": now_iso(), "cadence": cadence,
        "coverage_root_keys": coverage, "coverage_count": len(coverage),
        "coverage_snapshot_sha256": snap_sha,
        "coverage_root_snapshots": root_snaps,
        "input_digest": status["input_digest"],
        "status_sha256": status["status_sha256"], "note": note,
        "cadence_change": cadence_change,
        "coverage_order_basis": "pinned source first-qualified row order (history then evidence); not event time",
    }
    append = _append_ledger(ledger_path, payload, pinned_sha=ledger_sha256,
                            anchor_path=ledger_anchor, anchor_out=anchor_out)
    res = {"ok": True, "cycle_id": cid, "coverage_root_keys": coverage,
           "coverage_count": len(coverage), "coverage_snapshot_sha256": snap_sha,
           "input_digest": status["input_digest"],
           "status_sha256": status["status_sha256"], "entry": payload, **append}
    if append.get("anchor_error"):
        res["anchor_ok"] = False
        res["anchor_warning"] = "ledger append committed; anchor was not written (see recoverable/recovery)"
    else:
        res["anchor_ok"] = True
    return res


def close_cycle(ledger_path, *, cycle_id,
                sop_before_file, sop_after_file, improvements,
                test_evidence_files,
                review_receipt_file, review_receipt_sha256,
                sop_application_receipt_file=None, sop_application_receipt_sha256=None,
                sop_before_sha256=None, sop_after_sha256=None,
                test_evidence_sha256=None, reviewed_by=None, reviewed_at=None,
                evidence_root=None, evidence_manifest=None,
                evidence_manifest_sha256=None, history=None, history_sha256=None,
                revision_map=None, revision_map_sha256=None,
                ledger_sha256=None, ledger_anchor=None, cadence=DEFAULT_CADENCE,
                require=("history", "evidence"), anchor_out=None):
    """Append cycle_close (clear) after re-verifying inputs and coverage and
    verifying actual SOP files, actual passing test results, and a pinned
    independent review receipt binding the coverage IDs."""
    if not _is_str(cycle_id) or not CYCLE_ID_RE.match(cycle_id):
        raise ReviewCycleError("BAD_CYCLE_ID", "cycle_id is required and must match CYCLE-...")
    _precheck_anchor_out(anchor_out, ledger_path=ledger_path)
    _prepare_ledger(ledger_path, pinned_sha=ledger_sha256, anchor_path=ledger_anchor)
    status = _compute_status(
        evidence_root=evidence_root, evidence_manifest=evidence_manifest,
        evidence_manifest_sha256=evidence_manifest_sha256, history=history,
        history_sha256=history_sha256, revision_map=revision_map,
        revision_map_sha256=revision_map_sha256, ledger=ledger_path,
        ledger_sha256=ledger_sha256, ledger_anchor=ledger_anchor, cadence=cadence,
        require=require,
    )
    if not status["ok"]:
        raise ReviewCycleError("STATUS_NOT_OK", "cannot close cycle: status is not ok/complete",
                               {"errors": status["errors"], "missing_inputs": status["missing_inputs"]})
    cycles = {c["cycle_id"]: c for c in status["ledger_cycles"]}
    if cycle_id not in cycles:
        raise ReviewCycleError("UNKNOWN_CYCLE", f"cycle not found in ledger: {cycle_id}")
    c = cycles[cycle_id]
    if c["status"] == "closed":
        raise ReviewCycleError("CYCLE_ALREADY_CLOSED", f"cycle {cycle_id} is already closed")
    if c.get("coverage_valid") is not True:
        raise ReviewCycleError("COVERAGE_NOT_VALID",
                               "cycle coverage is not valid against current verified evidence",
                               {"cycle_id": cycle_id, "coverage_error": c.get("coverage_error"),
                                "stale_root_keys": c.get("stale_root_keys")})
    cov = c["coverage_root_keys"]
    verified = {e["revision_root"] for e in status["root_events"] if e["state"] == "verified"}
    not_verified = [r for r in cov if r not in verified]
    if not_verified:
        raise ReviewCycleError("COVERAGE_ROOT_NOT_VERIFIED",
                               "some covered roots are no longer verified", {"roots": not_verified[:20]})
    already = set(status["reviewed_coverage"]["covered_root_keys"])
    overlap = [r for r in cov if r in already]
    if overlap:
        raise ReviewCycleError("COVERAGE_ALREADY_CLEARED",
                               "some covered roots were already cleared by another cycle",
                               {"roots": overlap[:20]})
    root_snap_by_key, _snaps = _root_snapshot_digests(status["root_events"])
    opened_snaps = c.get("coverage_root_snapshots") or {}
    changed = [r for r in cov if opened_snaps.get(r) != root_snap_by_key.get(r)]
    if changed:
        raise ReviewCycleError(
            "COVERAGE_SNAPSHOT_MISMATCH",
            "coverage root evidence/member snapshot no longer matches the opened cycle",
            {"changed_roots": changed[:20]},
        )
    snap_now = _coverage_group_snapshot(cov, root_snap_by_key)
    if snap_now != c["coverage_snapshot_sha256"]:
        raise ReviewCycleError("COVERAGE_SNAPSHOT_MISMATCH",
                               "coverage snapshot no longer matches the opened cycle",
                               {"opened": c["coverage_snapshot_sha256"], "current": snap_now})
    aliases = {e["revision_root"]: e.get("revision_root_alias")
               for e in status["root_events"] if e["revision_root"] in set(cov)}
    ev = _verify_close_evidence(
        cycle_id=cycle_id, coverage_root_keys=cov, root_aliases=aliases,
        coverage_snapshot_sha256=snap_now,
        sop_before_file=sop_before_file, sop_after_file=sop_after_file,
        sop_before_sha256=sop_before_sha256, sop_after_sha256=sop_after_sha256,
        improvements=improvements, test_evidence_files=test_evidence_files,
        test_evidence_sha256=test_evidence_sha256,
        sop_application_receipt_file=sop_application_receipt_file,
        sop_application_receipt_sha256=sop_application_receipt_sha256,
        review_receipt_file=review_receipt_file,
        review_receipt_sha256=review_receipt_sha256,
        reviewed_by=reviewed_by, reviewed_at=reviewed_at,
    )
    receipt = ev["receipt"]
    app_receipt = ev["application_receipt"]
    payload = {
        "schema": LEDGER_SCHEMA, "type": "cycle_close", "cycle_id": cycle_id,
        "closed_at": now_iso(),
        "reviewed_at": receipt["reviewed_at"], "reviewed_by": receipt["reviewed_by"],
        "reviewer_role": receipt["reviewer_role"],
        "reviewer_workstation": receipt["reviewer_workstation"],
        "author_workstation": receipt["author_workstation"],
        "review_method": receipt["review_method"],
        "review_receipt_id": receipt["receipt_id"],
        "review_receipt_sha256": receipt["sha256"],
        "review_receipt_schema": receipt["schema"],
        "review_verdict": receipt["verdict"],
        "independent_review": receipt["independent_review"],
        "sop_before_sha256": ev["sop_before_sha256"],
        "sop_after_sha256": ev["sop_after_sha256"],
        "sop_before_file": ev["sop_before_file"], "sop_after_file": ev["sop_after_file"],
        "sop_before_bytes": ev["sop_before_bytes"], "sop_after_bytes": ev["sop_after_bytes"],
        "improvements": ev["improvements"],
        "test_evidence_sha256": ev["test_evidence_sha256"],
        "test_evidence_files": ev["test_evidence_files"],
        "sop_application_receipt_sha256": app_receipt["sha256"],
        "sop_application_receipt_id": app_receipt["receipt_id"],
        "sop_application_status": app_receipt["application_status"],
        "sop_application_ref": app_receipt["application_ref"],
        "sop_applied_by": app_receipt["applied_by"],
        "sop_applied_at": app_receipt["applied_at"],
        "sop_version": app_receipt["sop_version"],
        "sop_sections": app_receipt["sop_sections"],
        "test_improvement_ref": app_receipt["test_improvement_ref"],
        "coverage_root_keys": list(cov), "coverage_count": len(cov),
        "coverage_selection_order": [{"root_key": r, "root_alias": aliases.get(r)} for r in cov],
        "coverage_snapshot_sha256": snap_now,
        "coverage_root_snapshots": {r: root_snap_by_key[r] for r in sorted(cov)},
        "input_digest": status["input_digest"],
        "status_sha256": status["status_sha256"],
        "note": "ledger-only clear record; SOP files were read and hashed, never edited by this tool",
    }
    append = _append_ledger(ledger_path, payload, pinned_sha=ledger_sha256,
                            anchor_path=ledger_anchor, anchor_out=anchor_out)
    res = {"ok": True, "cycle_id": cycle_id, "coverage_count": len(cov),
           "coverage_root_keys": list(cov),
           "sop_before_sha256": ev["sop_before_sha256"],
           "sop_after_sha256": ev["sop_after_sha256"],
           "reviewed_by": receipt["reviewed_by"], "reviewed_at": receipt["reviewed_at"],
           "review_receipt_sha256": receipt["sha256"],
           "sop_application_receipt_sha256": app_receipt["sha256"],
           "test_evidence_sha256": ev["test_evidence_sha256"],
           "entry": payload, **append}
    if append.get("anchor_error"):
        res["anchor_ok"] = False
        res["anchor_warning"] = "ledger append committed; anchor was not written (see recoverable/recovery)"
    else:
        res["anchor_ok"] = True
    return res


# =================================================================== metrics
def _median(vals):
    vals = sorted(vals)
    n = len(vals)
    if not n:
        return None
    mid = n // 2
    return float(vals[mid]) if n % 2 == 1 else (vals[mid - 1] + vals[mid]) / 2.0


def _p90(vals):
    vals = sorted(vals)
    n = len(vals)
    if not n:
        return None
    idx = max(0, min(n - 1, int(math.ceil(0.9 * n)) - 1))
    return float(vals[idx])


def _metrics(status_events, closed_cycles):
    verified = [e for e in status_events if e["state"] == "verified"]
    valid_closed = [c for c in closed_cycles if c.get("coverage_valid") is True]
    counts = [c["coverage_count"] for c in valid_closed]
    if counts:
        cycle_counts = {"samples": len(counts), "values": counts,
                        "median": _median(counts), "p90": _p90(counts),
                        "total_closed_cycles": len(closed_cycles),
                        "available_samples": len(counts), "missing_samples": 0,
                        "status": "available", "reason": None}
    else:
        cycle_counts = {"samples": 0, "values": [], "median": None, "p90": None,
                        "total_closed_cycles": len(closed_cycles),
                        "available_samples": 0, "missing_samples": len(closed_cycles),
                        "status": "unavailable", "reason": "no_valid_closed_cycles"}
    durs = [e["duration_seconds"] for e in verified if e.get("duration_seconds") is not None]
    no_dur = sum(1 for e in verified if e.get("duration_seconds") is None)
    if not verified:
        dur = {"samples": 0, "median": None, "p90": None, "status": "unavailable",
               "reason": "no_verified_roots", "roots_without_duration": 0,
               "total_verified_roots": 0, "available_samples": 0, "missing_samples": 0}
    elif not durs:
        dur = {"samples": 0, "median": None, "p90": None, "status": "unavailable",
               "reason": "real_timestamp_missing", "roots_without_duration": no_dur,
               "total_verified_roots": len(verified), "available_samples": 0,
               "missing_samples": no_dur}
    else:
        dur = {"samples": len(durs), "median": _median(durs), "p90": _p90(durs),
               "status": "available" if no_dur == 0 else "partial",
               "reason": None if no_dur == 0 else "some_roots_lack_real_timestamps",
               "roots_without_duration": no_dur, "total_verified_roots": len(verified),
               "available_samples": len(durs), "missing_samples": no_dur}
    known_fp = [e for e in verified if isinstance(e.get("first_pass"), bool)]
    missing_fp = len(verified) - len(known_fp)
    if not verified:
        fpr = {"samples": 0, "passed": 0, "rate": None, "status": "unavailable",
               "reason": "no_verified_roots", "roots_without_first_pass": 0,
               "total_verified_roots": 0, "available_samples": 0, "missing_samples": 0}
    elif not known_fp:
        fpr = {"samples": 0, "passed": 0, "rate": None, "status": "unavailable",
               "reason": "first_pass_data_missing", "roots_without_first_pass": missing_fp,
               "total_verified_roots": len(verified), "available_samples": 0,
               "missing_samples": missing_fp}
    else:
        k = sum(1 for e in known_fp if e.get("first_pass") is True)
        fpr = {"samples": len(known_fp), "passed": k, "rate": round(k / len(known_fp), 6),
               "status": "available" if missing_fp == 0 else "partial",
               "reason": None if missing_fp == 0 else "some_roots_lack_first_pass_data",
               "roots_without_first_pass": missing_fp, "total_verified_roots": len(verified),
               "available_samples": len(known_fp), "missing_samples": missing_fp}
    rework = {}
    missed = {}
    for e in verified:
        for r in e.get("rework_reasons", []):
            rework[r] = rework.get(r, 0) + 1
        for r in e.get("missed_check_reasons", []):
            missed[r] = missed.get(r, 0) + 1
    wr = sum(1 for e in verified if e.get("records_without_reason"))
    rework_recorded = any(e.get("rework_reasons_recorded") for e in verified)
    missed_recorded = any(e.get("missed_check_reasons_recorded") for e in verified)
    if not verified:
        rework_metric = {"status": "unavailable", "reason": "no_verified_roots", "items": [],
                         "records_without_reason": 0, "affected_scope": None,
                         "data_rework": {"status": "unavailable", "root_count": None, "recorded_root_count": 0, "affected_scope": None},
                         "acceptance_script_rework": {"status": "unavailable", "root_count": None, "recorded_root_count": 0, "affected_scope": None}}
        missed_metric = {"status": "unavailable", "reason": "no_verified_roots", "items": [],
                         "affected_scope": None}
    else:
        rw_roots = [e for e in verified if e.get("rework_reasons")]
        ms_roots = [e for e in verified if e.get("missed_check_reasons")]
        def _reason_scope(roots):
            return {
                "root_count": len(roots),
                "years": sorted({y for e in roots for y in e.get("years", [])}),
                "levels": sorted({l for e in roots for l in e.get("levels", [])}),
                "root_keys": [e["revision_root"] for e in roots],
            }
        data_recorded_roots = [e for e in verified if e.get("data_rework_recorded")]
        verifier_recorded_roots = [e for e in verified if e.get("verifier_script_rework_recorded")]
        data_roots = [e for e in data_recorded_roots if e.get("data_rework_root")]
        verifier_roots = [e for e in verifier_recorded_roots if e.get("verifier_script_rework_root")]
        rework_metric = {
            "status": "available" if rework_recorded else "unavailable",
            "reason": None if rework_recorded else "rework_reason_not_recorded_in_inputs",
            "items": [{"reason": k, "count": v} for k, v in sorted(rework.items())],
            "records_without_reason": wr,
            "affected_scope": _reason_scope(rw_roots) if rework_recorded else None,
            "data_rework": {
                "status": "available" if data_recorded_roots else "unavailable",
                "root_count": len(data_roots) if data_recorded_roots else None,
                "recorded_root_count": len(data_recorded_roots),
                "affected_scope": _reason_scope(data_roots) if data_recorded_roots else None,
            },
            "acceptance_script_rework": {
                "status": "available" if verifier_recorded_roots else "unavailable",
                "root_count": len(verifier_roots) if verifier_recorded_roots else None,
                "recorded_root_count": len(verifier_recorded_roots),
                "affected_scope": _reason_scope(verifier_roots) if verifier_recorded_roots else None,
            },
            "note": "only reasons recorded in verified members; data and verifier-script rework are separate",
        }
        missed_metric = {
            "status": "available" if missed_recorded else "unavailable",
            "reason": None if missed_recorded else "missed_check_reason_not_recorded_in_inputs",
            "items": [{"reason": k, "count": v} for k, v in sorted(missed.items())],
            "affected_scope": _reason_scope(ms_roots) if missed_recorded else None,
            "note": "only missed_check_reason(s) recorded in verified members; none invented",
        }
    scope = {
        "years": sorted({y for e in verified for y in e.get("years", [])}),
        "levels": sorted({l for e in verified for l in e.get("levels", [])}),
        "root_count": len(verified),
        "member_count": sum(e.get("member_count", 0) for e in verified),
        "target_count": sum(e.get("target_count", 0) for e in verified),
        "feature_count": sum(e.get("feature_count", 0) for e in verified),
        "feature_count_note": "only legacy unspecified identities or explicit map-feature namespaces; roster/crosswalk identities are members, not map features",
        "identity_namespace_counts": {
            ns: sum((e.get("identity_namespace_counts") or {}).get(ns, 0) for e in verified)
            for ns in sorted({ns for e in verified for ns in (e.get("identity_namespace_counts") or {})})
        },
        "members_without_identity_namespace": sum(e.get("members_without_identity_namespace", 0) for e in verified),
        "actual_change_count_total": sum(e.get("actual_change_count", 0) for e in verified),
        "status": "available" if verified else "unavailable",
    }
    return {
        "cycle_counts": cycle_counts,
        "root_durations_seconds": dur,
        "first_pass_rate": fpr,
        "rework_reasons": rework_metric,
        "missed_check_reasons": missed_metric,
        "affected_scope": scope,
    }


# ==================================================================== compute
def _compute_status(*, evidence_root=None, evidence_manifest=None, evidence_manifest_sha256=None,
                    history=None, history_sha256=None, revision_map=None,
                    revision_map_sha256=None, ledger=None, ledger_sha256=None,
                    ledger_anchor=None, cadence=DEFAULT_CADENCE,
                    require=("history", "evidence")):
    if not (isinstance(cadence, int) and not isinstance(cadence, bool) and cadence >= 1):
        raise ReviewCycleError("BAD_CADENCE", "cadence must be int >= 1")
    require_set = {x.strip() for x in (require or ()) if x.strip()}
    errors = []
    missing_inputs = []

    hist_info = {"present": False, "path": None, "sha256": None, "pinned": False, "trusted": False}
    hist_rows = None
    if history is not None:
        hp = Path(history)
        hist_info["path"] = hp.name
        if not hp.is_file():
            missing_inputs.append("history:missing")
        else:
            hist_info["present"] = True
            actual = sha256_file(hp)
            hist_info["sha256"] = actual
            if history_sha256 is None:
                errors.append(_err("HISTORY_UNPINNED", "history file provided without pinned --history-sha256"))
                missing_inputs.append("history:unpinned")
            elif not is_sha256(history_sha256):
                errors.append(_err("BAD_SHA256_FIELD", "--history-sha256 must be 64-hex lowercase"))
                missing_inputs.append("history:badpin")
            elif actual != history_sha256:
                errors.append(_err("HISTORY_SHA256_MISMATCH", "history file bytes do not match pinned sha256",
                                   actual=actual, expected=history_sha256))
                missing_inputs.append("history:pin_mismatch")
            else:
                hist_info["pinned"] = True
                try:
                    hist_rows = _load_history_rows(hp)
                    hist_info["trusted"] = True
                except ReviewCycleError as exc:
                    errors.append(exc.as_dict())
                    missing_inputs.append("history:parse_error")
    elif "history" in require_set:
        missing_inputs.append("history:not_provided")

    map_info = {"present": False, "path": None, "sha256": None, "pinned": False,
                "trusted": False, "entries": 0}
    rev_map = None
    if revision_map is not None:
        mp = Path(revision_map)
        map_info["path"] = mp.name
        if not mp.is_file():
            missing_inputs.append("revision_map:missing")
        else:
            map_info["present"] = True
            map_info["sha256"] = sha256_file(mp)
            try:
                rev_map = _load_revision_map(mp, revision_map_sha256)
                map_info.update({"pinned": True, "trusted": True,
                                 "sha256": rev_map["sha256"], "entries": rev_map["entry_count"]})
            except ReviewCycleError as exc:
                errors.append(exc.as_dict())
                missing_inputs.append("revision_map:" + exc.code.lower())
    elif revision_map_sha256 is not None:
        errors.append(_err("REVISION_MAP_MISSING", "--revision-map-sha256 supplied without --revision-map"))
        missing_inputs.append("revision_map:not_provided")

    ev_info = {"present": False, "manifest_path": None, "manifest_sha256": None, "sealed": False,
               "seal_status": None, "manifest_pinned": False, "trusted": False, "origin": None,
               "demo_markers": [], "issues_without_review": 0, "duplicate_issues_skipped": 0,
               "issues_total": 0, "excluded_issues": [], "unmapped_issues": [],
               "data_task_false_issues": [], "unreviewed_issues": [], "edges": None}
    ev_rows = None
    ev_report = None
    if evidence_root is not None:
        er = Path(evidence_root)
        ev_info["present"] = er.is_dir()
        if not er.is_dir():
            missing_inputs.append("evidence:missing")
        elif evidence_manifest is None or evidence_manifest_sha256 is None:
            errors.append(_err("EVIDENCE_UNPINNED", "evidence root needs --evidence-manifest and --evidence-manifest-sha256"))
            missing_inputs.append("evidence:unpinned")
        elif not is_sha256(evidence_manifest_sha256):
            errors.append(_err("BAD_SHA256_FIELD", "--evidence-manifest-sha256 must be 64-hex lowercase"))
            missing_inputs.append("evidence:badpin")
        else:
            try:
                cs = CandidateSystem(er)
            except (BoundaryError, ValidationError) as exc:
                errors.append(_err("EVIDENCE_ROOT_REJECTED", str(exc)))
                missing_inputs.append("evidence:rejected")
                cs = None
            if cs is not None:
                try:
                    ev_rows, rep = _evidence_rows(cs, evidence_manifest, evidence_manifest_sha256, rev_map)
                    ev_report = rep
                    ev_info.update({
                        "manifest_path": Path(evidence_manifest).name,
                        "manifest_sha256": rep["manifest_sha256"],
                        "sealed": True, "seal_status": rep["seal_status"],
                        "manifest_pinned": bool(rep["manifest_pinned"]),
                        "trusted": bool(rep["sealed"] and rep["manifest_pinned"]),
                        "origin": rep["origin"], "demo_markers": rep["demo_markers"],
                        "issues_without_review": rep["issues_without_review"],
                        "duplicate_issues_skipped": rep["duplicate_issues_skipped"],
                        "issues_total": rep["issues_total"],
                        "excluded_issues": rep["excluded_issues"],
                        "unmapped_issues": rep["unmapped_issues"],
                        "data_task_false_issues": rep["data_task_false_issues"],
                        "unreviewed_issues": rep["unreviewed_issues"],
                    })
                    if rep.get("mapping_conflicts"):
                        errors.extend(rep["mapping_conflicts"])
                        missing_inputs.append("evidence:mapping_conflict")
                    if rep.get("unmapped_reviewed_issues"):
                        ids = [r.get("issue_id") for r in rep["unmapped_reviewed_issues"]]
                        errors.append(_err(
                            "EVIDENCE_ISSUE_UNMAPPED_REVISION_ROOT",
                            "reviewed evidence issue(s) have no trusted revision_root mapping; "
                            "they are excluded (never substituted with evidence-issue:{iid}) and status is incomplete",
                            issue_ids=ids[:50],
                        ))
                        missing_inputs.append("evidence:unmapped_reviewed_issue")
                except ReviewCycleError as exc:
                    errors.append(exc.as_dict())
                    missing_inputs.append("evidence:verify_failed")
                except Exception as exc:
                    errors.append(_err("EVIDENCE_EXTRACT_ERROR", f"evidence extraction failed: {exc}"))
                    missing_inputs.append("evidence:extract_error")
    elif "evidence" in require_set:
        missing_inputs.append("evidence:not_provided")

    # ingest per-source roots
    views_by_source = {}
    record_errors = []
    duplicates_skipped = 0
    if hist_rows is not None:
        v, errs, dups = _ingest_rows(hist_rows, "history", source_rank=0)
        views_by_source["history"] = v
        record_errors.extend(errs)
        duplicates_skipped += dups
    if ev_rows is not None:
        v, errs, dups = _ingest_rows(ev_rows, "evidence", source_rank=1)
        views_by_source["evidence"] = v
        record_errors.extend(errs)
        duplicates_skipped += dups
    errors.extend(record_errors)
    events = _classify_roots(views_by_source) if views_by_source else []
    events = _apply_cross_root_lifecycle(events)
    ambiguous = [e for e in events if e.get("excluded_reason") == "CROSS_ROOT_DUPLICATE_AMBIGUOUS"]
    if ambiguous:
        errors.append(_err("CROSS_ROOT_DUPLICATE_AMBIGUOUS",
                           "physical revision overlap across roots lacks retirement/current proof; ambiguous roots excluded",
                           roots=[e["revision_root"] for e in ambiguous]))
    verified_events = [e for e in events if e["state"] == "verified"]
    excluded_events = [e for e in events if e["state"] == "excluded"]
    verified_keys = {e["revision_root"] for e in verified_events}
    root_snap_sha, _root_snaps = _root_snapshot_digests(events)

    alerts = []
    seen = set()
    for e in events:
        for a in e.get("alerts", []):
            k = (a.get("code"), a.get("kind"), a.get("revision_root"))
            if k not in seen:
                seen.add(k)
                alerts.append(a)

    # inputs_ok means the supplied pinned inputs were complete and internally
    # usable before consulting the ledger.
    inputs_ok = (len(missing_inputs) == 0) and (len(errors) == 0)

    # ledger
    ledger_info, ledger_errors = _read_ledger(ledger, ledger_sha256, ledger_anchor)
    errors.extend(ledger_errors)
    cycles, order = {}, []
    cleared = []
    coverage_valid = bool(inputs_ok)
    stale_cycles = []
    ledger_cadence = {"effective_cadence": None, "has_cycles": False,
                      "cadence_change_count": 0, "cadence_changes": []}
    if ledger_info["trusted"]:
        cycles, order, cleared, coverage_valid, stale_cycles, lerrs, lalerts, ledger_cadence = _validate_ledger(
            ledger_info["payloads"], verified_keys=verified_keys,
            root_snapshot_by_key=root_snap_sha, inputs_ok=inputs_ok,
        )
        errors.extend(lerrs)
        alerts.extend(lalerts)
    elif ledger_info["present"] or ledger_errors:
        coverage_valid = False
        cleared = []
    if not inputs_ok:
        coverage_valid = False
        cleared = []
    if ledger_info["present"]:
        ledger_ok = ledger_info["trusted"] and coverage_valid
    else:
        ledger_ok = not ledger_errors
    complete = bool(inputs_ok and ledger_ok)
    cleared_set = set(cleared) if (coverage_valid or (not ledger_info["present"] and inputs_ok)) else set()
    if not coverage_valid and stale_cycles:
        # keep valid cycles' cleared roots even if another cycle is stale
        cleared_set = set(cleared)
    pending_keys = [e["revision_root"] for e in verified_events if e["revision_root"] not in cleared_set]
    closed_cycles = [cycles[cid] for cid in order if cycles[cid]["status"] == "closed"]
    open_cycles = [cycles[cid] for cid in order if cycles[cid]["status"] == "open"]

    # excluded key detail (roots + evidence issue-level exclusions)
    excluded_by_reason = {}
    for e in excluded_events:
        r = e.get("excluded_reason") or "UNKNOWN"
        excluded_by_reason[r] = excluded_by_reason.get(r, 0) + 1
    excluded_issue_records = list(ev_report.get("excluded_issues", [])) if ev_report else []
    for rec in excluded_issue_records:
        r = rec.get("reason") or "UNKNOWN"
        excluded_by_reason[r] = excluded_by_reason.get(r, 0) + 1

    distinct_review_ids = sorted({rid for e in verified_events for rid in e.get("review_ids", [])})
    distinct_application_batch_ids = sorted({bid for e in verified_events for bid in e.get("application_batch_ids", [])})
    missing_application_batch_roots = sum(1 for e in verified_events if not e.get("application_batch_ids"))
    app_batch_count = len(distinct_application_batch_ids) if verified_events and missing_application_batch_roots == 0 else None
    ns_counts = {}
    for e in verified_events:
        for ns, n in (e.get("identity_namespace_counts") or {}).items():
            ns_counts[ns] = ns_counts.get(ns, 0) + n
    scale = {
        "verified_root_count": len(verified_events),
        "independent_repair_order_count": len(verified_events),
        "independent_matter_count": len(verified_events),
        "verified_batch_count": len(distinct_review_ids),
        "review_batch_count": len(distinct_review_ids),
        "distinct_review_batch_count": len(distinct_review_ids),
        "review_batch_count_basis": "distinct review_id in verified roots; shared review_id counted once",
        "distinct_application_batch_count": app_batch_count,
        "application_batch_count": app_batch_count,
        "application_batch_count_status": "available" if app_batch_count is not None else "unavailable",
        "application_batch_count_reason": None if app_batch_count is not None else "actual application_batch_id absent on one or more verified roots",
        "application_batch_roots_without_id": missing_application_batch_roots,
        "verified_member_count": sum(e.get("member_count", 0) for e in verified_events),
        "identity_namespace_counts": ns_counts,
        "members_without_identity_namespace": sum(e.get("members_without_identity_namespace", 0) for e in verified_events),
        "target_count": sum(e.get("target_count", 0) for e in verified_events),
        "feature_count": sum(e.get("feature_count", 0) for e in verified_events),
        "feature_count_note": "legacy identity count; unlabelled identities are not established map features",
        "map_feature_count": None if any(e.get("members_without_identity_namespace", 0) for e in verified_events) else sum(e.get("feature_count", 0) for e in verified_events),
        "map_feature_count_status": "unavailable" if any(e.get("members_without_identity_namespace", 0) for e in verified_events) else "available",
        "actual_change_count_total": sum(e.get("actual_change_count", 0) for e in verified_events),
        "multi_target_roots": sum(1 for e in verified_events if e.get("member_count", 1) > 1),
        "multi_year_roots": sum(1 for e in verified_events if len(e.get("years", [])) > 1),
        "multi_level_roots": sum(1 for e in verified_events if len(e.get("levels", [])) > 1),
        "years": sorted({y for e in verified_events for y in e.get("years", [])}),
        "levels": sorted({l for e in verified_events for l in e.get("levels", [])}),
    }

    review_items = []
    for e in verified_events:
        if e["revision_root"] in cleared_set:
            continue
        review_items.append({
            "revision_root": e["revision_root"],
            "revision_root_alias": e.get("revision_root_alias"),
            "sources": e.get("sources"),
            "member_count": e.get("member_count"),
            "target_count": e.get("target_count"),
            "feature_count": e.get("feature_count"),
            "years": e.get("years"),
            "levels": e.get("levels"),
            "actual_change_count": e.get("actual_change_count"),
            "batch_count": e.get("batch_count"),
            "trace": e.get("trace"),
        })

    root_events_out = []
    for e in events:
        out = {k: e.get(k) for k in (
            "revision_root", "revision_root_alias", "first_seen_order", "sources", "state", "excluded_reason", "message", "diagnostics",
            "member_count", "declared_member_count", "expected_member_count",
            "target_count", "feature_count", "identity_namespace_counts", "members_without_identity_namespace",
            "years", "levels", "actual_change_count",
            "batch_count", "review_ids", "application_batch_ids", "physical_revision_fingerprints",
            "retired", "supersedes", "superseded_by",
            "first_pass", "verified_at", "submitted_at", "duration_seconds",
            "data_rework_root", "data_rework_recorded", "verifier_script_rework_root", "verifier_script_rework_recorded",
            "alerts", "origin_flags", "rollback_refs", "trace",
        )}
        out["trace_ids"] = [{
            "review_id": t.get("review_id"), "round": t.get("round"), "verdict": t.get("verdict"),
            "verified_at": t.get("verified_at"), "year": t.get("year"), "level": t.get("level"),
            "feature_id": t.get("feature_id"), "entity_id": t.get("entity_id"),
            "modification_class": t.get("modification_class"),
        } for t in e.get("trace", [])]
        root_events_out.append(out)

    closed_summaries = []
    for c in [cycles[cid] for cid in order]:
        cl = c.get("close") or {}
        closed_summaries.append({
            "cycle_id": c["cycle_id"], "status": c["status"], "opened_at": c.get("opened_at"),
            "cadence": c.get("cadence"), "cadence_change": c.get("cadence_change"),
            "closed_at": cl.get("closed_at"), "coverage_count": c["coverage_count"],
            "coverage_root_keys": c["coverage_root_keys"],
            "coverage_snapshot_sha256": c["coverage_snapshot_sha256"],
            "coverage_root_snapshots": c["coverage_root_snapshots"],
            "input_digest": c["input_digest"],
            "coverage_valid": c.get("coverage_valid"),
            "coverage_error": c.get("coverage_error"),
            "stale_root_keys": c.get("stale_root_keys", []),
            "sop_before_sha256": cl.get("sop_before_sha256"),
            "sop_after_sha256": cl.get("sop_after_sha256"),
            "improvements": cl.get("improvements"),
            "test_evidence_sha256": cl.get("test_evidence_sha256"),
            "reviewed_by": cl.get("reviewed_by"),
            "reviewed_at": cl.get("reviewed_at"),
            "review_receipt_sha256": cl.get("review_receipt_sha256"),
            "sop_application_receipt_sha256": cl.get("sop_application_receipt_sha256"),
            "sop_version": cl.get("sop_version"), "sop_sections": cl.get("sop_sections"),
            "sop_application_ref": cl.get("sop_application_ref"),
        })

    valid_closed = [c for c in closed_summaries if c["status"] == "closed" and c.get("coverage_valid")]
    ledger_present = bool(ledger_info["present"])
    reviewed_valid = bool(
        inputs_ok and coverage_valid
        and (not ledger_present or (ledger_info["trusted"] and ledger_ok))
        and (not ledger_errors)
    )
    pending_n = len(pending_keys)
    ledger_effective_cadence = ledger_cadence.get("effective_cadence")
    # Existing ledger cycles establish the active threshold. A caller's
    # different --cadence is a preview only until a pinned cadence-change
    # credential is attached to the next newly opened cycle.  Closed/open
    # cycles and the pending tail are never retroactively rewritten.
    effective_cadence = ledger_effective_cadence or cadence
    cadence_change_required = bool(ledger_effective_cadence is not None and cadence != ledger_effective_cadence)
    # Frozen closed/open groups keep their original sizes. Only unassigned
    # pending roots are projected against the requested cadence; changing a
    # threshold never re-divides historical groups or the open group.
    open_cov_count = sum(c["coverage_count"] for c in open_cycles)
    unassigned_n = max(0, pending_n - open_cov_count)
    due_groups = len(open_cycles) + (unassigned_n // cadence)
    boundaries_reached = len(valid_closed) + len(open_cycles) + (unassigned_n // cadence)
    carry = unassigned_n % cadence
    next_unreached_threshold = len(verified_events) + (cadence - carry)
    status = {
        "schema": STATUS_SCHEMA,
        "generated_at": now_iso(),
        "read_only": True,
        "entrypoints": {"status": "read_only", "open-cycle": "append_only_local_ledger",
                        "close-cycle": "append_only_local_ledger"},
        "complete": complete,
        "ok": complete,
        "errors": errors,
        "missing_inputs": missing_inputs,
        "record_errors": record_errors,
        "cadence": cadence,
        "effective_cadence": effective_cadence,
        "cadence_change_required_for_open": cadence_change_required,
        "cadence_change_history": ledger_cadence.get("cadence_changes", []),
        "require": sorted(require_set),
        "inputs": {
            "history": {k: hist_info.get(k) for k in ("present", "path", "sha256", "pinned", "trusted")},
            "revision_map": {k: map_info.get(k) for k in ("present", "path", "sha256", "pinned", "trusted", "entries")},
            "evidence": {k: ev_info.get(k) for k in (
                "present", "manifest_path", "manifest_sha256", "sealed", "seal_status",
                "manifest_pinned", "trusted", "origin", "demo_markers",
                "issues_without_review", "duplicate_issues_skipped", "issues_total")},
            "ledger": {k: ledger_info.get(k) for k in (
                "present", "sha256", "pinned", "pin_source", "entries", "head_digest", "trusted")},
        },
        "input_digest": canonical_sha256({
            "history_sha256": hist_info["sha256"] if (hist_info["trusted"] and is_sha256(hist_info["sha256"])) else None,
            "evidence_manifest_sha256": ev_info["manifest_sha256"] if (ev_info["trusted"] and is_sha256(ev_info["manifest_sha256"])) else None,
            "revision_map_sha256": map_info["sha256"] if (map_info["trusted"] and is_sha256(map_info["sha256"])) else None,
        }),
        "verified_root_count": len(verified_events),
        "independent_repair_order_count": len(verified_events),
        "independent_matter_count": len(verified_events),
        "verified_batch_count": scale["verified_batch_count"],
        "review_batch_count": scale["verified_batch_count"],
        "distinct_review_batch_count": scale["distinct_review_batch_count"],
        "distinct_application_batch_count": scale["distinct_application_batch_count"],
        "application_batch_count": scale["distinct_application_batch_count"],
        "application_batch_count_status": scale["application_batch_count_status"],
        "application_batch_count_reason": scale["application_batch_count_reason"],
        "actual_change_scale": scale,
        "pending_review_root_count": len(pending_keys),
        "pending_review_root_keys": pending_keys,
        "reviewed_coverage": {
            "valid": reviewed_valid,
            "covered_root_keys": sorted(cleared_set),
            "covered_count": len(cleared_set),
            "stale_cycles": stale_cycles,
            "stale_details": [
                {
                    "cycle_id": cid, "status": cycles[cid]["status"],
                    "stale_root_keys": cycles[cid].get("stale_root_keys", []),
                    "reasons": cycles[cid].get("stale_reasons"),
                    "coverage_error": cycles[cid].get("coverage_error"),
                }
                for cid in stale_cycles if cid in cycles
            ],
        },
        "cycles": {
            "boundaries_reached": boundaries_reached,
            "cycles_completed": len(valid_closed),
            "cycles_due": due_groups,
            "pending_uncleared_verified_roots": pending_n,
            "cleared_root_count": len(cleared_set),
            "next_boundary_at_verified_count": next_unreached_threshold,
            "next_unreached_boundary_at_verified_count": next_unreached_threshold,
            "next_due_group_start_at_verified_count": len(cleared_set) + 1 if due_groups else None,
            "carry_over_from_previous_boundary": carry,
            "effective_cadence": effective_cadence,
            "effective_cadence_start": (ledger_cadence.get("cadence_changes") or [{}])[-1].get("cadence_change", {}).get("effective_from_cycle_id") if ledger_cadence.get("cadence_changes") else None,
            "historical_closed_group_sizes": [c["coverage_count"] for c in valid_closed],
            "open_group_sizes": [c["coverage_count"] for c in open_cycles],
            "requested_cadence": cadence,
            "cadence_change_required_for_open": cadence_change_required,
            "cadence_change_history": ledger_cadence.get("cadence_changes", []),
            "pending_root_order_basis": "pinned source first-qualified row order (history then evidence); not event time",
            "open_cycles": [c["cycle_id"] for c in open_cycles],
            "closed_cycles": [c["cycle_id"] for c in valid_closed],
        },
        "alerts": alerts,
        "review_items": review_items,
        "root_events": root_events_out,
        "excluded": {
            "root_count": len(excluded_events),
            "by_reason": excluded_by_reason,
            "issues": excluded_issue_records,
            "unmapped_evidence_issue_count": len(ev_report.get("unmapped_issues", [])) if ev_report else 0,
            "duplicate_evidence_issue_count": sum(
                1 for x in excluded_issue_records if x.get("is_duplicate") is True),
            "data_task_false_excluded_count": sum(
                1 for x in excluded_issue_records if x.get("data_task") is False),
            "duplicates_skipped": duplicates_skipped,
        },
        "ledger_cycles": closed_summaries,
        "metrics": _metrics(events, closed_cycles),
    }
    status["status_sha256"] = canonical_sha256({k: v for k, v in status.items() if k not in ("status_sha256", "generated_at")})
    return status


def compute_status(**kwargs):
    """Public read-only status API (all keyword arguments of _compute_status)."""
    return _compute_status(**kwargs)


# ======================================================================= CLI
def _add_inputs(p, with_ledger=True):
    p.add_argument("--evidence-root", default=None)
    p.add_argument("--evidence-manifest", default=None)
    p.add_argument("--evidence-manifest-sha256", default=None)
    p.add_argument("--history", default=None)
    p.add_argument("--history-sha256", default=None)
    p.add_argument("--revision-map", default=None,
                   help="pinned JSON mapping evidence issue_id/dedupe_key -> revision_root + group declarations")
    p.add_argument("--revision-map-sha256", default=None)
    p.add_argument("--ledger", default=None)
    p.add_argument("--ledger-sha256", default=None)
    p.add_argument("--ledger-anchor", default=None)
    p.add_argument("--cadence", type=int, default=DEFAULT_CADENCE)
    p.add_argument("--require", default="history,evidence",
                   help="comma list of required inputs (default history,evidence)")


def _require_tuple(s):
    return tuple(x.strip() for x in (s or "").split(",") if x.strip())


def main(argv=None):
    # Isolated mode ignores PYTHONIOENCODING; emit portable UTF-8 JSON on
    # Windows consoles/redirected subprocesses instead of locale cp1252.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="strict")
            except (ValueError, OSError):
                pass
    parser = argparse.ArgumentParser(
        description="Local SOP review-cadence status and append-only review ledger. "
                    "status is read-only; open-cycle/close-cycle only append to a local ledger; no SOP document is ever edited.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_status = sub.add_parser("status", help="read-only: recompute from pinned history + sealed evidence + pinned ledger")
    _add_inputs(p_status)
    p_status.add_argument("--status-out", default=None,
                          help="optional new file to write the status snapshot (informational only, never an input)")

    p_open = sub.add_parser("open-cycle", help="append cycle_open covering the next cadence block of pending verified roots")
    _add_inputs(p_open)
    p_open.add_argument("--cycle-id", default=None)
    p_open.add_argument("--note", default="")
    p_open.add_argument("--anchor-out", default=None)
    p_open.add_argument("--cadence-change-file", "--cadence-change-receipt-file", dest="cadence_change_file", default=None,
                        help="externally pinned reviewed cadence-change receipt (required for threshold change on existing ledger)")
    p_open.add_argument("--cadence-change-sha256", "--cadence-change-receipt-sha256", dest="cadence_change_sha256", default=None)

    p_close = sub.add_parser("close-cycle", help="append cycle_close (clear) only after re-verifying inputs, coverage and real evidence")
    _add_inputs(p_close)
    p_close.add_argument("--cycle-id", required=True)
    p_close.add_argument("--sop-before-file", required=True)
    p_close.add_argument("--sop-before-sha256", default=None, help="optional pinned digest; must match the actual file")
    p_close.add_argument("--sop-after-file", required=True)
    p_close.add_argument("--sop-after-sha256", default=None, help="optional pinned digest; must match the actual file")
    p_close.add_argument("--improvement", action="append", default=[])
    p_close.add_argument("--test-evidence-file", action="append", default=[],
                         help="passing JSON test-results file bound to the reviewed SOP (repeatable)")
    p_close.add_argument("--test-evidence-sha256", action="append", default=[],
                         help="optional pinned digests; must match the actual test evidence files")
    p_close.add_argument("--review-receipt-file", required=True)
    p_close.add_argument("--review-receipt-sha256", required=True)
    p_close.add_argument("--sop-application-receipt-file", "--sop-apply-receipt-file",
                         dest="sop_application_receipt_file", required=True)
    p_close.add_argument("--sop-application-receipt-sha256", "--sop-apply-receipt-sha256",
                         dest="sop_application_receipt_sha256", required=True)
    p_close.add_argument("--reviewed-by", default=None)
    p_close.add_argument("--reviewed-at", default=None)
    p_close.add_argument("--anchor-out", default=None)

    args = parser.parse_args(argv)
    req = _require_tuple(args.require)

    def common():
        return dict(evidence_root=args.evidence_root, evidence_manifest=args.evidence_manifest,
                    evidence_manifest_sha256=args.evidence_manifest_sha256, history=args.history,
                    history_sha256=args.history_sha256, revision_map=args.revision_map,
                    revision_map_sha256=args.revision_map_sha256,
                    ledger_sha256=args.ledger_sha256, ledger_anchor=args.ledger_anchor,
                    cadence=args.cadence, require=req)

    try:
        if args.cmd == "status":
            status = _compute_status(ledger=args.ledger, **common())
            out = json.dumps(status, ensure_ascii=False, indent=2)
            print(out)
            if args.status_out:
                so = Path(args.status_out)
                try:
                    check_writable_root(so.parent.resolve())
                    write_new_file(so.parent, so.name, (out + "\n").encode("utf-8"))
                except FileExistsError as exc:
                    raise ReviewCycleError("STATUS_OUT_EXISTS", f"status-out already exists: {args.status_out}") from exc
                except BoundaryError as exc:
                    raise ReviewCycleError("STATUS_OUT_ROOT_REJECTED", str(exc)) from exc
            return 0 if status["ok"] else 2
        if args.cmd == "open-cycle":
            res = open_cycle(ledger_path=args.ledger, note=args.note, cycle_id=args.cycle_id,
                             anchor_out=args.anchor_out,
                             cadence_change_file=args.cadence_change_file,
                             cadence_change_sha256=args.cadence_change_sha256, **common())
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 2 if (args.anchor_out and res.get("anchor_error")) else 0
        if args.cmd == "close-cycle":
            res = close_cycle(
                ledger_path=args.ledger, cycle_id=args.cycle_id,
                sop_before_file=args.sop_before_file, sop_after_file=args.sop_after_file,
                sop_before_sha256=args.sop_before_sha256, sop_after_sha256=args.sop_after_sha256,
                improvements=args.improvement,
                test_evidence_files=args.test_evidence_file,
                test_evidence_sha256=args.test_evidence_sha256,
                review_receipt_file=args.review_receipt_file,
                review_receipt_sha256=args.review_receipt_sha256,
                sop_application_receipt_file=args.sop_application_receipt_file,
                sop_application_receipt_sha256=args.sop_application_receipt_sha256,
                reviewed_by=args.reviewed_by, reviewed_at=args.reviewed_at,
                anchor_out=args.anchor_out, **common(),
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 2 if (args.anchor_out and res.get("anchor_error")) else 0
        return 2
    except ReviewCycleError as exc:
        print(json.dumps({"ok": False, "error": exc.as_dict()}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 2
    except ValidationError as exc:
        print(json.dumps({"ok": False, "error": {"code": exc.code, "message": exc.message, "details": exc.details}},
                         ensure_ascii=False, default=str, indent=2), file=sys.stderr)
        return 2
    except BoundaryError as exc:
        print(json.dumps({"ok": False, "error": {"code": "BOUNDARY_REJECTED", "message": str(exc)}},
                         ensure_ascii=False, indent=2), file=sys.stderr)
        return 2
    except Exception as exc:
        print(json.dumps({"ok": False, "error": {"code": "UNEXPECTED_ERROR",
                                                  "message": f"{type(exc).__name__}: {exc}"}},
                         ensure_ascii=False, indent=2), file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
