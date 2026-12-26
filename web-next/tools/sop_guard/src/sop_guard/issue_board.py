"""IssueBoard: append-only issue registry with dedupe, round continuity and
fail-closed status/verification rules (SOP 2.1, 2.6, 3.1, 3.2, 4.1, 4.2, 4.3).

Records are appended to ``issue-board.jsonl`` as hash-chained envelopes; the
issue payload itself is immutable.  State is reconstructed by replaying the
chain.  There is no update or delete API.

Policy summary (all fail-closed):
- ``issue_id`` is unique and auto-generated as ``ISS-<YYYYMMDD>-<NNN>``.
- ``dedupe_key = sha256(canonical_json({route, viewport, normalized_locator,
  target_identity, normalized_symptom, severity}))`` (SOP 3.2).
- Active issue with same dedupe_key -> the new record is a duplicate
  (``duplicate_of`` points at the original) and creates no second data task.
- Active issue with same ``target_identity + modification_class`` -> duplicate
  unless the new report has stronger evidence and declares a sub-issue
  relation (SOP 4.2).
- ``round`` starts at >= 1, never resets, and advances only by +1; within a
  round multiple observations are allowed.
- A data-modification class (geometry/attribute/parent/source) requires an
  evidence_class in the four "data" classes of SOP 3.3 and a resolved identity
  and usable source pins before reaching ``candidate``.
- Verification requires four-way separated before/after digests
  (geometry/attributes/parent/source), class-consistent invariants, and
  identical non-target digests plus non-target protection flags.
- Independent review cannot be self-signed; SEV-1/2 PASS needs E3/E4, two
  independent source groups and green non-target checks.
- Status changes cannot skip steps; published requires a publication receipt
  SHA and dual-domain readback; closing SEV-1/2 requires published state.
"""
from __future__ import annotations

import re
from pathlib import Path

from .jsonl_store import AppendOnlyStore
from .util import (
    ValidationError,
    canonical_json,
    canonical_sha256,
    check_required,
    is_commit40,
    is_sha256,
    normalize_text,
    now_iso,
    sha256_bytes,
)

SEVERITIES = ("SEV-1", "SEV-2", "SEV-3", "INFO", "HOLD")
STATUSES = (
    "open",
    "triaged",
    "candidate",
    "local_verified",
    "independent_pass",
    "merged",
    "published",
    "rejected",
    "blocked",
    "deferred",
    "rolled_back",
    "closed",
)
EVIDENCE_CLASSES = (
    "display_only",
    "cache/propagation",
    "public_field_mismatch",
    "source_geometry_error",
    "source_attribute_error",
    "parent_relation_error",
    "unknown",
)
DATA_EVIDENCE_CLASSES = (
    "public_field_mismatch",
    "source_geometry_error",
    "source_attribute_error",
    "parent_relation_error",
)
MODIFICATION_CLASSES = (
    "geometry",
    "public_attribute",
    "internal_attribute",
    "parent",
    "parent_code",
    "parent_link",
    "source",
    "none",
    "unknown",
)
REFINED_MODIFICATION_CLASSES = (
    "geometry",
    "public_attribute",
    "internal_attribute",
    "parent",
    "parent_code",
    "parent_link",
    "source",
)
UNRESOLVED_CLASSES = ("none", "unknown")
EVIDENCE_STRENGTHS = (
    "E0_none",
    "E1_self_observation",
    "E2_single_authoritative_source",
    "E3_cross_source_or_official_chain",
    "E4_independent_reverification",
)
STRENGTH_RANK = {name: i for i, name in enumerate(EVIDENCE_STRENGTHS)}
FORWARD_CHAIN = (
    "open",
    "triaged",
    "candidate",
    "local_verified",
    "independent_pass",
    "merged",
    "published",
    "closed",
)
FORWARD_RANK = {name: i for i, name in enumerate(FORWARD_CHAIN)}

ACTIVE_DUPLICATE_STATUSES = {
    "open",
    "triaged",
    "candidate",
    "local_verified",
    "independent_pass",
    "merged",
    "published",
    "blocked",
}

ISSUE_ID_RE = re.compile(r"^ISS-\d{8}-\d{3,}$")
REVIEW_ID_RE = re.compile(r"^IRV-[A-Za-z0-9._-]{3,80}$")
GATE_ID_RE = re.compile(r"^GATE-[A-Za-z0-9._-]{3,80}$")
SOURCE_ID_RE = re.compile(r"^SRC-[A-Za-z0-9._-]{3,80}$")

NONTARGET_CHECK_KEYS = (
    "nonselectedUnchanged",
    "outerBoundaryUnchanged",
    "maritimeUnchanged",
    "publicFieldsUnchanged",
)
DIGEST_KEYS = ("geometry", "attributes", "parent", "source")


def derived_independent_groups(pins) -> dict:
    """Compute independent source groups from cited usable pins.

    Pins are merged when they share the same source sha256 (copies of the same
    original) or the same ``same_source_group`` (same source family).  The
    number of resulting equivalence classes is the only trusted group count.
    """
    n = len(pins)
    parent = list(range(n))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(i, j):
        ri, rj = find(i), find(j)
        if ri != rj:
            parent[rj] = ri

    by_sha = {}
    by_group = {}
    for i, pin in enumerate(pins):
        sha = pin.get("sha256")
        grp = pin.get("same_source_group")
        if sha:
            if sha in by_sha:
                union(i, by_sha[sha])
            else:
                by_sha[sha] = i
        if grp:
            if grp in by_group:
                union(i, by_group[grp])
            else:
                by_group[grp] = i
    roots = {find(i) for i in range(n)}
    return {
        "derived_groups_count": len(roots),
        "unique_source_ids": sorted({p.get("source_id") for p in pins}),
        "unique_sha256": sorted({p.get("sha256") for p in pins if p.get("sha256")}),
        "unique_same_source_groups": sorted({p.get("same_source_group") for p in pins if p.get("same_source_group")}),
    }


def target_identity(target: dict) -> str:
    entity = target.get("entity_id") or "UNKNOWN"
    return f"{target.get('year')}|{target.get('level')}|{target.get('feature_id')}|{entity}"


def compute_dedupe_key(
    *,
    page_route: str,
    viewport: str,
    locator: str,
    target: dict,
    symptom: str,
    severity: str,
) -> str:
    """SOP 3.2 dedupe formula over canonical JSON."""
    payload = {
        "route": normalize_text(page_route),
        "viewport": normalize_text(viewport),
        "normalized_locator": normalize_text(locator),
        "target_identity": target_identity(target),
        "symptom": normalize_text(symptom),
        "severity": normalize_text(severity),
    }
    return sha256_bytes(canonical_json(payload).encode("utf-8"))


def _validate_digest_map(obj, label: str, code: str = "BAD_DIGEST_FIELD") -> dict:
    if not isinstance(obj, dict):
        raise ValidationError(code, f"{label} must be an object with keys {DIGEST_KEYS}")
    check_required(obj, DIGEST_KEYS, label, code=code)
    for key in DIGEST_KEYS:
        if not is_sha256(obj[key]):
            raise ValidationError(code, f"{label}.{key} must be a lowercase 64-hex sha256")
    extra = set(obj.keys()) - set(DIGEST_KEYS)
    if extra:
        raise ValidationError(code, f"{label} has unexpected digest keys: {sorted(extra)}")
    return {key: obj[key] for key in DIGEST_KEYS}


def _validate_nontarget(obj, label: str = "nontarget"):
    if not isinstance(obj, dict):
        raise ValidationError("BAD_NONTARGET", "nontarget must be an object with before/after/checks")
    check_required(obj, ("before", "after", "checks"), label, code="BAD_NONTARGET")
    for key in ("before", "after"):
        if not is_sha256(obj[key]):
            raise ValidationError("BAD_NONTARGET", f"{label}.{key} must be a 64-hex sha256")
    if obj["before"] != obj["after"]:
        raise ValidationError(
            "NON_TARGET_CHANGED",
            f"non-target digest changed in {label}: before={obj['before']} after={obj['after']}",
        )
    checks = obj["checks"]
    if not isinstance(checks, dict):
        raise ValidationError("BAD_NONTARGET", f"{label}.checks must be an object")
    check_required(checks, NONTARGET_CHECK_KEYS, f"{label}.checks", code="BAD_NONTARGET")
    for key in NONTARGET_CHECK_KEYS:
        if not isinstance(checks[key], bool):
            raise ValidationError("BAD_NONTARGET", f"{label}.checks.{key} must be boolean")
        if checks[key] is not True:
            raise ValidationError(
                "NONTARGET_CHECK_FAILED",
                f"{label}.checks.{key} is not true",
                {"check": key},
            )
    return obj


def validate_before_after(before, after, nontarget, modification_class: str) -> dict:
    """Validate four-way separated before/after digests and non-target protection.

    Returns derived flat digests used by SOP 2.6 fields
    ``before_sha``/``after_sha``/``nontarget_sha``.
    """
    if modification_class not in REFINED_MODIFICATION_CLASSES:
        raise ValidationError(
            "MIXED_CLASS_FORBIDDEN",
            "verification requires a refined modification_class "
            "(geometry/public_attribute/internal_attribute/parent*/source); split 'mixed' issues",
        )
    b = _validate_digest_map(before, "before")
    a = _validate_digest_map(after, "after")
    nt = _validate_nontarget(nontarget)

    changed = {key for key in DIGEST_KEYS if b[key] != a[key]}

    if modification_class == "geometry":
        allowed = {"geometry"}
    elif modification_class in ("internal_attribute", "public_attribute"):
        allowed = {"attributes"}
    elif modification_class in ("parent", "parent_code", "parent_link"):
        allowed = {"parent"}
    elif modification_class == "source":
        allowed = {"source"}
    else:  # pragma: no cover - guarded above
        raise ValidationError("BAD_CLASS", f"unsupported modification_class {modification_class!r}")

    unexpected = changed - allowed
    if unexpected:
        raise ValidationError(
            "CLASS_DIGEST_INVARIANT",
            f"modification_class={modification_class} may not change {sorted(unexpected)}",
            {"changed": sorted(changed), "allowed": sorted(allowed)},
        )
    if not changed:
        raise ValidationError(
            "CLASS_NOT_CHANGED",
            f"modification_class={modification_class} but no target digest changed",
        )
    if "publicFieldsUnchanged" in nt["checks"] and modification_class == "public_attribute":
        # public_attribute is the approved path for the 8 public fields; the
        # publicFieldsUnchanged protection flag does not apply to the changed
        # public fields themselves.  Kept for symmetry, not enforced here.
        pass

    return {
        "before": b,
        "after": a,
        "nontarget": nt,
        "before_sha": canonical_sha256(b),
        "after_sha": canonical_sha256(a),
        "nontarget_sha": nt["before"],
        "changed_digest_keys": sorted(changed),
    }


class IssueBoard(AppendOnlyStore):
    LOGICAL_PATH = "issue-board.jsonl"

    def __init__(self, root, pin_registry=None):
        super().__init__(root)
        self.pin_registry = pin_registry

    # ------------------------------------------------------------------ replay
    def _replay(self):
        issues = {}
        order = []
        for payload in self._payloads():
            ptype = payload.get("type")
            if ptype == "issue":
                iid = payload["issue_id"]
                if iid in issues:
                    raise ValidationError("ISSUE_ID_DUPLICATE", f"duplicate issue record {iid}")
                state = {
                    "issue": dict(payload),
                    "rounds": [payload["round"]],
                    "round_events": [payload],
                    "status_events": [],
                    "verifications": [],
                    "reviews": [],
                    "gates": [],
                    "resolutions": [],
                    "publications": [],
                    "rollbacks": [],
                    "merge_events": [],
                    "seq": 0,
                    "verification_seqs": [],
                    "review_seqs": [],
                    "resolution_seqs": [],
                    "round_advance_seqs": [],
                }
                state["status"] = payload["status"]
                state["blocked_from"] = payload.get("blocked_from")
                issues[iid] = state
                order.append(iid)
            elif ptype in (
                "round",
                "status",
                "verification",
                "independent_review",
                "manual_gate",
                "resolution",
                "publication",
                "rollback",
                "merge",
            ):
                iid = payload.get("issue_id")
                if iid not in issues:
                    raise ValidationError("UNKNOWN_ISSUE", f"{ptype} references unknown issue {iid}")
                st = issues[iid]
                st["seq"] += 1
                seq = st["seq"]
                if ptype == "round":
                    if payload["round"] > max(st["rounds"]):
                        st["round_advance_seqs"].append(seq)
                    st["round_events"].append(payload)
                    if payload["round"] not in st["rounds"]:
                        st["rounds"].append(payload["round"])
                    st["rounds"].sort()
                elif ptype == "status":
                    st["status_events"].append(payload)
                    st["status"] = payload["to"]
                    if payload["to"] == "blocked":
                        st["blocked_from"] = payload.get("from")
                elif ptype == "verification":
                    st["verifications"].append(payload)
                    st["verification_seqs"].append(seq)
                elif ptype == "independent_review":
                    st["reviews"].append(payload)
                    st["review_seqs"].append(seq)
                elif ptype == "manual_gate":
                    st["gates"].append(payload)
                elif ptype == "resolution":
                    st["resolutions"].append(payload)
                    st["resolution_seqs"].append(seq)
                    if "target" in payload:
                        st["issue"]["target"] = payload["target"]
                    if payload.get("modification_class"):
                        st["issue"]["modification_class"] = payload["modification_class"]
                        if not st["issue"].get("is_duplicate"):
                            st["issue"]["data_task"] = payload["modification_class"] not in UNRESOLVED_CLASSES
                    if payload.get("evidence_class"):
                        st["issue"]["evidence_class"] = payload["evidence_class"]
                    if payload.get("severity_after_triage"):
                        st["issue"]["severity_after_triage"] = payload["severity_after_triage"]
                    if payload.get("dedupe_key"):
                        st["issue"]["dedupe_key"] = payload["dedupe_key"]
                    if payload.get("evidence_strength"):
                        st["issue"]["evidence_strength"] = payload["evidence_strength"]
                elif ptype == "publication":
                    st["publications"].append(payload)
                elif ptype == "rollback":
                    st["rollbacks"].append(payload)
                elif ptype == "merge":
                    st["merge_events"].append(payload)
            else:
                raise ValidationError("ISSUE_LOG_CORRUPT", f"unknown payload type {ptype!r}")
        return issues, order

    def _view(self, state):
        issue = dict(state["issue"])
        issue["status"] = state["status"]
        issue["round"] = max(state["rounds"])
        issue["rounds"] = sorted(state["rounds"])
        issue["latest_verification"] = state["verifications"][-1] if state["verifications"] else None
        issue["latest_review"] = state["reviews"][-1] if state["reviews"] else None
        valid_pass, _reason = self._latest_valid_pass_review(state, issue)
        issue["latest_valid_pass_review"] = valid_pass
        # Only a currently valid PASS counts; stale/overridden PASSes are not exposed here.
        issue["latest_passing_review"] = valid_pass
        issue["manual_gate"] = state["gates"][-1] if state["gates"] else issue.get("manual_gate")
        issue["latest_publication"] = state["publications"][-1] if state["publications"] else None
        issue["latest_rollback"] = state["rollbacks"][-1] if state["rollbacks"] else None
        issue["history_counts"] = {
            "round_events": len(state["round_events"]),
            "status_events": len(state["status_events"]),
            "verifications": len(state["verifications"]),
            "reviews": len(state["reviews"]),
            "gates": len(state["gates"]),
        }
        if state["verifications"]:
            v = state["verifications"][-1]
            issue["before_sha"] = v["before_sha"]
            issue["after_sha"] = v["after_sha"]
            issue["nontarget_sha"] = v["nontarget_sha"]
        if state["merge_events"]:
            issue["merge_commit"] = state["merge_events"][-1]["merge_commit"]
        if state["publications"]:
            issue["publication_receipt_sha256"] = state["publications"][-1]["publication_receipt_sha256"]
        if state["rollbacks"]:
            issue["rollback_ref"] = state["rollbacks"][-1]["rollback_ref"]
        return issue

    def get_issue(self, issue_id: str) -> dict:
        issues, _ = self._replay()
        if issue_id not in issues:
            raise ValidationError("UNKNOWN_ISSUE", f"issue not found: {issue_id}")
        return self._view(issues[issue_id])

    def list_issues(self):
        issues, order = self._replay()
        return [self._view(issues[i]) for i in order]

    def existing_ids(self):
        issues, _ = self._replay()
        return list(issues.keys())

    def next_issue_id(self, date_compact: str) -> str:
        prefix = f"ISS-{date_compact}-"
        nums = [int(i.rsplit("-", 1)[1]) for i in self.existing_ids() if i.startswith(prefix)]
        seq = (max(nums) + 1) if nums else 1
        return f"{prefix}{seq:03d}"

    # ------------------------------------------------------------ validation
    def _validate_pin_refs(self, pin_ids, require_usable: bool):
        if pin_ids is None:
            pin_ids = []
        if not isinstance(pin_ids, list):
            raise ValidationError("BAD_SOURCE_PINS", "source_pin_ids must be a list")
        for sid in pin_ids:
            if not isinstance(sid, str) or not SOURCE_ID_RE.match(sid):
                raise ValidationError("BAD_SOURCE_ID", f"invalid source pin id {sid!r}")
        if self.pin_registry is not None and pin_ids and require_usable:
            self.pin_registry.require_usable(pin_ids)

    def cite_usable_pins(self, source_pin_ids, round_: int = 1):
        """Public helper: assert that source pins exist and are usable."""
        self._validate_pin_refs(source_pin_ids, require_usable=True)
        return True

    def _validate_core_fields(self, record: dict, *, check_pins: bool = True):
        roles = (
            "reported_at",
            "reporter_role",
            "round",
            "page_route",
            "viewport",
            "locale",
            "timezone",
            "locator",
            "expected_match",
            "actual_observed",
            "symptom",
            "dom_text_diff",
            "console_errors",
            "network_errors",
            "severity_initial",
            "evidence_class",
            "evidence_strength",
            "target",
            "modification_class",
            "source_pin_ids",
            "dedupe_key",
        )
        check_required(record, roles, "issue", code="MISSING_FIELD")
        if not isinstance(record["round"], int) or record["round"] < 1:
            raise ValidationError("ROUND_NOT_POSITIVE", f"round must be int >= 1, got {record['round']!r}")
        if record["severity_initial"] not in SEVERITIES:
            raise ValidationError("BAD_SEVERITY", f"unknown severity {record['severity_initial']!r}")
        if record["evidence_class"] not in EVIDENCE_CLASSES:
            raise ValidationError("BAD_EVIDENCE_CLASS", f"unknown evidence_class {record['evidence_class']!r}")
        if record["evidence_strength"] not in EVIDENCE_STRENGTHS:
            raise ValidationError(
                "BAD_EVIDENCE_STRENGTH", f"unknown evidence_strength {record['evidence_strength']!r}"
            )
        if record["modification_class"] == "mixed":
            raise ValidationError(
                "MIXED_CLASS_FORBIDDEN",
                "modification_class 'mixed' is not allowed; split into separate issues (SOP 4.1)",
            )
        if record["modification_class"] not in MODIFICATION_CLASSES:
            raise ValidationError(
                "BAD_MODIFICATION_CLASS", f"unknown modification_class {record['modification_class']!r}"
            )
        cls = record["modification_class"]
        if cls in REFINED_MODIFICATION_CLASSES and record["evidence_class"] not in DATA_EVIDENCE_CLASSES:
            raise ValidationError(
                "DATA_CHANGE_NOT_ALLOWED_FOR_EVIDENCE_CLASS",
                f"evidence_class={record['evidence_class']} cannot enter the data modification chain "
                f"(only {list(DATA_EVIDENCE_CLASSES)})",
            )
        target = record["target"]
        if not isinstance(target, dict):
            raise ValidationError("BAD_TARGET", "target must be an object")
        check_required(target, ("year", "level", "feature_id", "entity_id"), "target", code="BAD_TARGET")
        if not isinstance(target["year"], int):
            raise ValidationError("BAD_TARGET", "target.year must be int")
        if not isinstance(target["level"], str) or not target["level"]:
            raise ValidationError("BAD_TARGET", "target.level must be non-empty string")
        if not isinstance(target["feature_id"], str) or not target["feature_id"]:
            raise ValidationError("BAD_TARGET", "target.feature_id must be non-empty string")
        if target["entity_id"] is not None and (
            not isinstance(target["entity_id"], str) or not target["entity_id"]
        ):
            raise ValidationError("BAD_TARGET", "target.entity_id must be null or non-empty string")
        # Before/after/nontarget SHA fields: optional strings on the issue
        # record, must be valid 64-hex when present.
        for key in ("before_sha", "after_sha", "nontarget_sha"):
            if record.get(key) is not None and not is_sha256(record[key]):
                raise ValidationError("BAD_SHA256_FIELD", f"{key} must be 64-hex lowercase sha256")
        if record.get("before_sha") is not None and record.get("after_sha") is not None:
            if record["before_sha"] == record["after_sha"] and cls not in UNRESOLVED_CLASSES:
                raise ValidationError("BAD_SHA256_FIELD", "before_sha and after_sha must differ")
        if record.get("nontarget_sha") is not None and not is_sha256(record["nontarget_sha"]):
            raise ValidationError("BAD_SHA256_FIELD", "nontarget_sha must be 64-hex lowercase sha256")
        if not isinstance(record["source_pin_ids"], list):
            raise ValidationError("BAD_SOURCE_PINS", "source_pin_ids must be a list")
        self._validate_pin_refs(record["source_pin_ids"], require_usable=False)
        computed = compute_dedupe_key(
            page_route=record["page_route"],
            viewport=record["viewport"],
            locator=record["locator"],
            target=target,
            symptom=record["symptom"],
            severity=record["severity_initial"],
        )
        if record.get("dedupe_key") != computed:
            raise ValidationError(
                "DEDUPE_KEY_MISMATCH",
                "dedupe_key does not match SOP 3.2 formula over the supplied fields",
                {"expected": computed, "got": record.get("dedupe_key")},
            )

    def _active_duplicates(self, issues, *, dedupe_key, target_id, modification_class):
        matches = []
        for iid, st in issues.items():
            if st["status"] not in ACTIVE_DUPLICATE_STATUSES:
                continue
            if st["issue"].get("is_duplicate"):
                # duplicates never become the canonical target of another dup
                continue
            if st["issue"].get("dedupe_key") == dedupe_key:
                matches.append((iid, st, "dedupe_key"))
            elif (
                target_identity(st["issue"]["target"]) == target_id
                and st["issue"].get("modification_class") == modification_class
            ):
                matches.append((iid, st, "target_class"))
        return matches

    def _prepare_create(
        self,
        *,
        issue_id: str,
        reported_at: str,
        reporter_role: str,
        round_: int,
        page_route: str,
        viewport: str,
        locale: str,
        timezone: str,
        locator: str,
        expected_match: str,
        actual_observed: str,
        symptom: str,
        dom_text_diff,
        console_errors,
        network_errors,
        severity_initial: str,
        evidence_class: str,
        evidence_strength: str,
        target: dict,
        modification_class: str,
        source_pin_ids,
        status: str | None = None,
        duplicate_of: str | None = None,
        manual_gate=None,
        before_sha=None,
        after_sha=None,
        nontarget_sha=None,
        evidence_rank_hint: str | None = None,
        relation_note: str | None = None,
        author_slot: str = "slot-candidate",
        author_workstation: str = "WS-candidate",
        extra: dict | None = None,
    ):
        if not isinstance(issue_id, str) or not ISSUE_ID_RE.match(issue_id):
            raise ValidationError("BAD_ISSUE_ID", f"invalid issue_id {issue_id!r}")
        issues, _ = self._replay()
        if issue_id in issues:
            raise ValidationError("ISSUE_ID_EXISTS", f"issue_id already exists: {issue_id}")
        dedupe = compute_dedupe_key(
            page_route=page_route,
            viewport=viewport,
            locator=locator,
            target=target,
            symptom=symptom,
            severity=severity_initial,
        )
        record = {
            "type": "issue",
            "issue_id": issue_id,
            "reported_at": reported_at,
            "reporter_role": reporter_role,
            "round": round_,
            "page_route": page_route,
            "viewport": viewport,
            "locale": locale,
            "timezone": timezone,
            "locator": locator,
            "expected_match": expected_match,
            "actual_observed": actual_observed,
            "symptom": symptom,
            "dom_text_diff": dom_text_diff,
            "console_errors": console_errors,
            "network_errors": network_errors,
            "severity_initial": severity_initial,
            "severity_after_triage": None,
            "evidence_class": evidence_class,
            "evidence_strength": evidence_strength,
            "target": target,
            "modification_class": modification_class,
            "source_pin_ids": list(source_pin_ids or []),
            "dedupe_key": dedupe,
            "duplicate_of": None,
            "manual_gate": manual_gate,
            "before_sha": before_sha,
            "after_sha": after_sha,
            "nontarget_sha": nontarget_sha,
            "independent_review_id": None,
            "merge_commit": None,
            "rollback_ref": None,
            "author_slot": author_slot,
            "author_workstation": author_workstation,
            "is_duplicate": False,
            "data_task": modification_class not in UNRESOLVED_CLASSES,
            "created_at": now_iso(),
        }
        for key, val in {
            "screenshot_sha256": None,
            "screenshot_bytes": None,
            "screenshot_path_logical": None,
        }.items():
            record[key] = val
        if extra:
            for k, v in extra.items():
                if k in record and k not in ("type", "dedupe_key"):
                    raise ValidationError("BAD_EXTRA", f"extra field may not override {k}")
                record[k] = v

        self._validate_core_fields(record)

        # ---- dedupe (SOP 3.2 / 4.2)
        target_id = target_identity(target)
        dup_of = duplicate_of
        is_duplicate = False
        relation = None
        if dup_of is not None:
            if dup_of not in issues:
                raise ValidationError("DUPLICATE_TARGET_UNKNOWN", f"duplicate_of unknown issue: {dup_of}")
            if dup_of == issue_id:
                raise ValidationError("DUPLICATE_SELF", "duplicate_of cannot reference itself")
            if not (isinstance(relation_note, str) and relation_note.strip()):
                raise ValidationError(
                    "DUPLICATE_RELATION_REQUIRED",
                    "an explicit relation_note is required when duplicate_of is provided",
                )
            is_duplicate = True
            relation = relation_note.strip()
        else:
            matches = self._active_duplicates(
                issues, dedupe_key=dedupe, target_id=target_id, modification_class=modification_class
            )
            if matches:
                # prefer exact dedupe_key match, then earliest
                matches.sort(key=lambda m: (0 if m[2] == "dedupe_key" else 1, m[0]))
                orig_id, orig_st, why = matches[0]
                orig_rank = STRENGTH_RANK[orig_st["issue"]["evidence_strength"]]
                new_rank = STRENGTH_RANK[evidence_strength]
                stronger = new_rank > orig_rank
                if why == "dedupe_key":
                    # same phenomenon: always duplicate, never a second data task
                    dup_of = orig_id
                    is_duplicate = True
                    relation = (
                        relation_note.strip()
                        if isinstance(relation_note, str) and relation_note.strip()
                        else "same_dedupe_key"
                    )
                else:
                    # same target + class but different symptom/viewport
                    if stronger and isinstance(relation_note, str) and relation_note.strip():
                        dup_of = orig_id
                        relation = f"STRONGER_EVIDENCE_SUBISSUE: {relation_note.strip()}"
                        is_duplicate = False
                        # separate sub-issue, keeps original untouched
                    else:
                        dup_of = orig_id
                        is_duplicate = True
                        relation = relation_note.strip() if isinstance(relation_note, str) and relation_note.strip() else "same_target_and_class"

        record["duplicate_of"] = dup_of
        record["dedupe_relation"] = relation
        record["is_duplicate"] = is_duplicate
        if is_duplicate:
            record["data_task"] = False

        # ---- initial status derivation
        if status is None:
            unresolved = (
                target.get("entity_id") is None
                or modification_class in UNRESOLVED_CLASSES
                or evidence_class == "unknown"
            )
            if is_duplicate:
                # A duplicate is triaged (as duplicate) and never creates a data task.
                status = "triaged"
            elif severity_initial == "HOLD":
                status = "deferred"
            elif unresolved:
                status = "triaged"
            else:
                status = "open"
        if status not in STATUSES:
            raise ValidationError("BAD_STATUS", f"invalid initial status {status!r}")
        record["status"] = status

        # A duplicate keeps its own contiguous round sequence (>= 1) and points
        # at the original via duplicate_of; it never overwrites the original.
        return record

    # ---------------------------------------------------------------- create
    def preflight_create(self, **kwargs) -> dict:
        return self._prepare_create(**kwargs)

    def create_issue(
        self,
        *,
        issue_id: str,
        reported_at: str | None = None,
        reporter_role: str,
        round_: int,
        page_route: str,
        viewport: str,
        locale: str,
        timezone: str,
        locator: str,
        expected_match: str,
        actual_observed: str,
        symptom: str,
        dom_text_diff=None,
        console_errors=None,
        network_errors=None,
        severity_initial: str,
        evidence_class: str,
        evidence_strength: str,
        target: dict,
        modification_class: str,
        source_pin_ids=None,
        screenshot_sha256: str | None = None,
        screenshot_bytes: int | None = None,
        screenshot_path_logical: str | None = None,
        status: str | None = None,
        duplicate_of: str | None = None,
        manual_gate=None,
        before_sha=None,
        after_sha=None,
        nontarget_sha=None,
        relation_note: str | None = None,
        author_slot: str = "slot-candidate",
        author_workstation: str = "WS-candidate",
        extra: dict | None = None,
    ) -> dict:
        if reported_at is None:
            reported_at = now_iso()
        if screenshot_sha256 is not None and not is_sha256(screenshot_sha256):
            raise ValidationError("BAD_SHA256_FIELD", "screenshot_sha256 must be 64-hex lowercase sha256")
        if screenshot_bytes is not None and not (
            isinstance(screenshot_bytes, int) and screenshot_bytes > 0
        ):
            raise ValidationError("BAD_SCREENSHOT_BYTES", "screenshot_bytes must be positive int")
        record = self._prepare_create(
            issue_id=issue_id,
            reported_at=reported_at,
            reporter_role=reporter_role,
            round_=round_,
            page_route=page_route,
            viewport=viewport,
            locale=locale,
            timezone=timezone,
            locator=locator,
            expected_match=expected_match,
            actual_observed=actual_observed,
            symptom=symptom,
            dom_text_diff=dom_text_diff,
            console_errors=console_errors,
            network_errors=network_errors,
            severity_initial=severity_initial,
            evidence_class=evidence_class,
            evidence_strength=evidence_strength,
            target=target,
            modification_class=modification_class,
            source_pin_ids=source_pin_ids,
            status=status,
            duplicate_of=duplicate_of,
            manual_gate=manual_gate,
            before_sha=before_sha,
            after_sha=after_sha,
            nontarget_sha=nontarget_sha,
            relation_note=relation_note,
            author_slot=author_slot,
            author_workstation=author_workstation,
            extra=extra,
        )
        record["screenshot_sha256"] = screenshot_sha256
        record["screenshot_bytes"] = screenshot_bytes
        record["screenshot_path_logical"] = screenshot_path_logical
        self.append_payload(record)
        return self.get_issue(issue_id)

    # ----------------------------------------------------------- round/events
    def preflight_round(self, issue_id: str, round_: int):
        issues, _ = self._replay()
        if issue_id not in issues:
            raise ValidationError("UNKNOWN_ISSUE", f"issue not found: {issue_id}")
        st = issues[issue_id]
        if st["status"] in ("closed", "rejected"):
            raise ValidationError(
                "ISSUE_NOT_ACTIVE_FOR_ROUND",
                f"issue {issue_id} is {st['status']}; open a new issue or reopen before adding rounds",
            )
        return self._check_round_value(issue_id, st, round_)

    def _check_round_value(self, issue_id: str, st: dict, round_: int):
        if not isinstance(round_, int) or isinstance(round_, bool) or round_ < 1:
            raise ValidationError("ROUND_NOT_POSITIVE", f"round must be int >= 1, got {round_!r}")
        if round_ == 0:
            raise ValidationError("ROUND_NOT_POSITIVE", "round must not reset to 0")
        last = max(st["rounds"])
        if round_ < last:
            raise ValidationError(
                "ROUND_NOT_MONOTONIC", f"round {round_} is earlier than last round {last} for {issue_id}"
            )
        if round_ > last + 1:
            raise ValidationError(
                "ROUND_GAP", f"round {round_} skips from {last} for {issue_id}; rounds must be contiguous"
            )
        return last

    def append_round(
        self,
        *,
        issue_id: str,
        round_: int,
        page_route: str | None = None,
        viewport: str | None = None,
        locale: str | None = None,
        timezone: str | None = None,
        locator: str | None = None,
        expected_match: str | None = None,
        actual_observed: str | None = None,
        dom_text_diff=None,
        console_errors=None,
        network_errors=None,
        screenshot_sha256: str | None = None,
        screenshot_bytes: int | None = None,
        screenshot_path_logical: str | None = None,
        evidence_strength: str | None = None,
        reporter_role: str | None = None,
        browser_build: str | None = None,
        captured_at: str | None = None,
    ) -> dict:
        issues, _ = self._replay()
        if issue_id not in issues:
            raise ValidationError("UNKNOWN_ISSUE", f"issue not found: {issue_id}")
        st = issues[issue_id]
        if st["status"] in ("closed", "rejected"):
            raise ValidationError(
                "ISSUE_NOT_ACTIVE_FOR_ROUND",
                f"issue {issue_id} is {st['status']}; open a new issue or reopen before adding rounds",
            )
        last = self._check_round_value(issue_id, st, round_)
        if screenshot_sha256 is not None:
            if not is_sha256(screenshot_sha256):
                raise ValidationError("BAD_SHA256_FIELD", "screenshot_sha256 must be 64-hex sha256")
            if screenshot_bytes is not None and not (
                isinstance(screenshot_bytes, int) and screenshot_bytes > 0
            ):
                raise ValidationError("BAD_SCREENSHOT_BYTES", "screenshot_bytes must be positive int")
        if evidence_strength is not None and evidence_strength not in EVIDENCE_STRENGTHS:
            raise ValidationError("BAD_EVIDENCE_STRENGTH", f"unknown evidence_strength {evidence_strength!r}")
        if last == round_ and screenshot_sha256 is None and actual_observed is None:
            raise ValidationError(
                "EMPTY_ROUND_EVENT", "a same-round event needs an observation or a new screenshot"
            )
        payload = {
            "type": "round",
            "issue_id": issue_id,
            "round": round_,
            "recorded_at": now_iso(),
            "captured_at": captured_at,
            "reporter_role": reporter_role,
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
            "screenshot_sha256": screenshot_sha256,
            "screenshot_bytes": screenshot_bytes,
            "screenshot_path_logical": screenshot_path_logical,
            "evidence_strength": evidence_strength,
            "browser_build": browser_build,
        }
        self.append_payload(payload)
        return self.get_issue(issue_id)

    # -------------------------------------------------------------- resolution
    def resolve_target(
        self,
        *,
        issue_id: str,
        round_: int,
        target: dict,
        entity_id: str,
        modification_class: str,
        evidence_class: str | None = None,
        severity_after_triage: str | None = None,
        evidence_strength: str | None = None,
        actor_slot: str = "slot-candidate",
        reason: str = "",
    ) -> dict:
        state = self._state_or_raise(issue_id)
        self._check_round_value(issue_id, state, round_)
        if state["status"] not in ("open", "triaged", "blocked"):
            raise ValidationError(
                "RESOLUTION_NOT_ALLOWED",
                f"target resolution only allowed while open/triaged/blocked, not {state['status']}",
            )
        if not isinstance(entity_id, str) or not entity_id.strip():
            raise ValidationError("BAD_TARGET", "entity_id must be a non-empty string to resolve identity")
        if modification_class == "mixed":
            raise ValidationError("MIXED_CLASS_FORBIDDEN", "split mixed modifications into separate issues")
        if modification_class not in MODIFICATION_CLASSES:
            raise ValidationError("BAD_MODIFICATION_CLASS", f"unknown modification_class {modification_class!r}")
        new_target = dict(target)
        new_target["entity_id"] = entity_id.strip()
        if new_target.get("entity_id") != target.get("entity_id") and target.get("entity_id") is not None:
            raise ValidationError("TARGET_ENTITY_MISMATCH", "entity_id must match target.entity_id")
        class_mod = modification_class or state["issue"]["modification_class"]
        ev_class = evidence_class or state["issue"]["evidence_class"]
        if ev_class not in EVIDENCE_CLASSES:
            raise ValidationError("BAD_EVIDENCE_CLASS", f"unknown evidence_class {ev_class!r}")
        if class_mod in REFINED_MODIFICATION_CLASSES and ev_class not in DATA_EVIDENCE_CLASSES:
            raise ValidationError(
                "DATA_CHANGE_NOT_ALLOWED_FOR_EVIDENCE_CLASS",
                f"evidence_class={ev_class} cannot enter the data modification chain",
            )
        if severity_after_triage is not None and severity_after_triage not in SEVERITIES:
            raise ValidationError("BAD_SEVERITY", f"unknown severity_after_triage {severity_after_triage!r}")
        if evidence_strength is not None and evidence_strength not in EVIDENCE_STRENGTHS:
            raise ValidationError("BAD_EVIDENCE_STRENGTH", f"unknown evidence_strength {evidence_strength!r}")
        new_strength = evidence_strength or state["issue"]["evidence_strength"]
        iid = state["issue"]
        new_dedupe = compute_dedupe_key(
            page_route=iid["page_route"],
            viewport=iid["viewport"],
            locator=iid["locator"],
            target=new_target,
            symptom=iid["symptom"],
            severity=iid["severity_initial"],
        )
        # Dedupe re-check on the resolved identity against other active issues.
        issues, _ = self._replay()
        for other_id, other_st in issues.items():
            if other_id == issue_id or other_st["status"] not in ACTIVE_DUPLICATE_STATUSES:
                continue
            if other_st["issue"].get("is_duplicate"):
                continue
            if other_st["issue"]["dedupe_key"] == new_dedupe:
                raise ValidationError(
                    "DEDUPE_CONFLICT",
                    f"resolved identity+dedupe_key collides with active issue {other_id}; "
                    "register as duplicate_of that issue instead",
                )
        payload = {
            "type": "resolution",
            "issue_id": issue_id,
            "round": round_,
            "recorded_at": now_iso(),
            "actor_slot": actor_slot,
            "reason": reason,
            "target": new_target,
            "modification_class": class_mod,
            "evidence_class": ev_class,
            "evidence_strength": new_strength,
            "severity_after_triage": severity_after_triage,
            "dedupe_key": new_dedupe,
        }
        self.append_payload(payload)
        st = self._state_or_raise(issue_id)
        st["issue"]["target"] = new_target
        return self.get_issue(issue_id)

    def _state_or_raise(self, issue_id: str):
        issues, _ = self._replay()
        if issue_id not in issues:
            raise ValidationError("UNKNOWN_ISSUE", f"issue not found: {issue_id}")
        return issues[issue_id]

    @staticmethod
    def _latest_valid_pass_review(state, issue):
        """Return (review, reason) if the latest review is a PASS that still
        matches the latest verification, current target and current round.

        A later FAIL, a newer verification, a changed target/resolution or a
        new round makes any earlier PASS stale and returns (None, reason).
        """
        reviews = state["reviews"]
        if not reviews:
            return None, "NO_REVIEW"
        latest = reviews[-1]
        if latest.get("verdict") != "PASS":
            return None, "LATEST_REVIEW_NOT_PASS"
        latest_v = state["verifications"][-1] if state["verifications"] else None
        if latest_v is None:
            return None, "NO_VERIFICATION"
        latest_round = max(state["rounds"])
        if latest.get("round") != latest_round:
            return None, "REVIEW_ROUND_NOT_LATEST"
        if latest_v.get("round") != latest_round:
            return None, "VERIFICATION_ROUND_NOT_LATEST"
        # A verification recorded after the review invalidates it.
        if state["verification_seqs"] and state["review_seqs"]:
            if state["verification_seqs"][-1] > state["review_seqs"][-1]:
                return None, "VERIFICATION_AFTER_REVIEW"
        refs = latest.get("before_after_refs") or {}
        if (
            refs.get("before_sha") != latest_v.get("before_sha")
            or refs.get("after_sha") != latest_v.get("after_sha")
            or refs.get("nontarget_sha") != latest_v.get("nontarget_sha")
        ):
            return None, "REVIEW_EVIDENCE_STALE"
        # A target resolution after the review invalidates it.
        if state["resolution_seqs"] and state["review_seqs"]:
            if state["resolution_seqs"][-1] > state["review_seqs"][-1]:
                return None, "TARGET_RESOLVED_AFTER_REVIEW"
        # A new round advance after the review invalidates it.
        if state["round_advance_seqs"] and state["review_seqs"]:
            if state["round_advance_seqs"][-1] > state["review_seqs"][-1]:
                return None, "ROUND_ADVANCED_AFTER_REVIEW"
        if latest.get("target_identity") != target_identity(issue["target"]):
            return None, "TARGET_CHANGED_AFTER_REVIEW"
        if latest.get("modification_class") != issue.get("modification_class"):
            return None, "MODIFICATION_CLASS_CHANGED_AFTER_REVIEW"
        effective = issue.get("severity_after_triage") or issue.get("severity_initial")
        if effective in ("SEV-1", "SEV-2"):
            derived = latest.get("derived_groups_count")
            if not (isinstance(derived, int) and derived >= 2):
                return None, "INSUFFICIENT_INDEPENDENT_GROUPS"
            if derived != latest.get("independent_groups_count"):
                return None, "INDEPENDENT_GROUPS_MISMATCH"
        return latest, "OK"

    # ------------------------------------------------------------ verification
    def record_verification(
        self,
        *,
        issue_id: str,
        round_: int,
        before: dict,
        after: dict,
        nontarget: dict,
        modification_class: str | None = None,
        actor_slot: str = "slot-candidate",
        note: str = "",
    ) -> dict:
        state = self._state_or_raise(issue_id)
        self._check_round_value(issue_id, state, round_)
        cls = modification_class or state["issue"]["modification_class"]
        derived = validate_before_after(before, after, nontarget, cls)
        payload = {
            "type": "verification",
            "issue_id": issue_id,
            "round": round_,
            "recorded_at": now_iso(),
            "actor_slot": actor_slot,
            "modification_class": cls,
            "note": note,
            "before": derived["before"],
            "after": derived["after"],
            "nontarget": derived["nontarget"],
            "before_sha": derived["before_sha"],
            "after_sha": derived["after_sha"],
            "nontarget_sha": derived["nontarget_sha"],
            "changed_digest_keys": derived["changed_digest_keys"],
        }
        self.append_payload(payload)
        return self.get_issue(issue_id)

    # ---------------------------------------------------------- independent review
    def record_independent_review(
        self,
        *,
        issue_id: str,
        round_: int,
        review_id: str,
        reviewer_role: str,
        reviewer_workstation: str,
        reviewer_slot: str,
        verdict: str,
        evidence_strength: str,
        independent_groups_count: int,
        same_source_crosscheck: bool,
        source_pin_ids,
        before_after_refs: dict,
        non_target_protection: dict,
        decision: str,
        failures,
        input_manifest_sha256: str,
        reproduced_screenshot_sha256: str | None = None,
    ) -> dict:
        state = self._state_or_raise(issue_id)
        self._check_round_value(issue_id, state, round_)
        issue = state["issue"]
        if not isinstance(review_id, str) or not REVIEW_ID_RE.match(review_id):
            raise ValidationError("BAD_REVIEW_ID", f"invalid review_id {review_id!r}")
        for r in state["reviews"]:
            if r["reviewId"] == review_id:
                raise ValidationError("REVIEW_ID_DUPLICATE", f"review_id already recorded: {review_id}")
        if verdict not in ("PASS", "FAIL"):
            raise ValidationError("BAD_REVIEW_VERDICT", f"verdict must be PASS or FAIL, got {verdict!r}")
        if not reviewer_role or not reviewer_workstation or not reviewer_slot:
            raise ValidationError("MISSING_FIELD", "reviewer_role/workstation/slot are required")
        if (
            reviewer_workstation == issue.get("author_workstation")
            or reviewer_slot == issue.get("author_slot")
        ):
            raise ValidationError(
                "SELF_REVIEW_FORBIDDEN",
                "independent review must come from a different workstation and slot than the author",
            )
        if evidence_strength not in EVIDENCE_STRENGTHS:
            raise ValidationError("BAD_EVIDENCE_STRENGTH", f"unknown evidence_strength {evidence_strength!r}")
        if not (isinstance(independent_groups_count, int) and independent_groups_count >= 0):
            raise ValidationError("BAD_REVIEW_FIELD", "independent_groups_count must be int >= 0")
        if not isinstance(same_source_crosscheck, bool):
            raise ValidationError("BAD_REVIEW_FIELD", "same_source_crosscheck must be bool")
        if not isinstance(failures, list):
            raise ValidationError("BAD_REVIEW_FIELD", "failures must be a list")
        if not isinstance(decision, str) or not decision.strip():
            raise ValidationError("BAD_REVIEW_FIELD", "decision must be non-empty")
        if not is_sha256(input_manifest_sha256):
            raise ValidationError("BAD_SHA256_FIELD", "input_manifest_sha256 must be 64-hex sha256")
        if reproduced_screenshot_sha256 is not None and not is_sha256(reproduced_screenshot_sha256):
            raise ValidationError("BAD_SHA256_FIELD", "reproduced_screenshot_sha256 must be 64-hex sha256")
        if not isinstance(source_pin_ids, list) or not source_pin_ids:
            raise ValidationError("SOURCE_PIN_REQUIRED", "review must cite source_pin_ids")
        self._validate_pin_refs(source_pin_ids, require_usable=True)
        for sid in source_pin_ids:
            if sid not in issue.get("source_pin_ids", []):
                raise ValidationError(
                    "REVIEW_PIN_MISMATCH", f"review cites pin {sid} not registered on issue"
                )
        if len(set(source_pin_ids)) != len(source_pin_ids):
            raise ValidationError(
                "REVIEW_PIN_DUPLICATE", "review source_pin_ids must not repeat the same pin id"
            )
        if self.pin_registry is None:
            raise ValidationError(
                "PIN_REGISTRY_REQUIRED",
                "independent review needs a pin registry to derive independent source groups",
            )
        cited_pins = self.pin_registry.require_usable(source_pin_ids)
        derived = derived_independent_groups(cited_pins)
        if independent_groups_count != derived["derived_groups_count"]:
            raise ValidationError(
                "INDEPENDENT_GROUPS_MISMATCH",
                "declared independent_groups_count does not match groups derived from cited usable pins "
                "(same sha256 or same same_source_group are one group)",
                {
                    "declared": independent_groups_count,
                    "derived": derived["derived_groups_count"],
                    "source_pin_ids": source_pin_ids,
                    "unique_sha256": derived["unique_sha256"],
                    "unique_same_source_groups": derived["unique_same_source_groups"],
                },
            )
        if not isinstance(before_after_refs, dict):
            raise ValidationError("BAD_REVIEW_FIELD", "before_after_refs must be an object")
        check_required(
            before_after_refs,
            ("before_sha", "after_sha", "nontarget_sha"),
            "before_after_refs",
            code="BAD_REVIEW_FIELD",
        )
        for k in ("before_sha", "after_sha", "nontarget_sha"):
            if not is_sha256(before_after_refs[k]):
                raise ValidationError("BAD_SHA256_FIELD", f"before_after_refs.{k} must be 64-hex sha256")
        if not isinstance(non_target_protection, dict):
            raise ValidationError("BAD_REVIEW_FIELD", "non_target_protection must be an object")
        check_required(
            non_target_protection, NONTARGET_CHECK_KEYS, "non_target_protection", code="BAD_REVIEW_FIELD"
        )
        for k in NONTARGET_CHECK_KEYS:
            if not isinstance(non_target_protection[k], bool):
                raise ValidationError("BAD_REVIEW_FIELD", f"non_target_protection.{k} must be boolean")

        latest_v = state["verifications"][-1] if state["verifications"] else None
        if verdict == "PASS":
            if latest_v is None:
                raise ValidationError(
                    "REVIEW_EVIDENCE_MISSING", "PASS review requires a recorded before/after verification"
                )
            if failures:
                raise ValidationError("REVIEW_FAILURES_NOT_EMPTY", "PASS review cannot list failures")
            if any(non_target_protection[k] is not True for k in NONTARGET_CHECK_KEYS):
                raise ValidationError(
                    "REVIEW_NONTARGET_NOT_GREEN", "PASS review requires all non-target protections true"
                )
            if before_after_refs["before_sha"] != latest_v["before_sha"]:
                raise ValidationError("REVIEW_EVIDENCE_MISMATCH", "before_sha does not match latest verification")
            if before_after_refs["after_sha"] != latest_v["after_sha"]:
                raise ValidationError("REVIEW_EVIDENCE_MISMATCH", "after_sha does not match latest verification")
            if before_after_refs["nontarget_sha"] != latest_v["nontarget_sha"]:
                raise ValidationError("REVIEW_EVIDENCE_MISMATCH", "nontarget_sha does not match latest verification")
            effective = issue.get("severity_after_triage") or issue.get("severity_initial")
            if effective in ("SEV-1", "SEV-2"):
                if evidence_strength not in ("E3_cross_source_or_official_chain", "E4_independent_reverification"):
                    raise ValidationError(
                        "INSUFFICIENT_EVIDENCE_FOR_REVIEW",
                        f"SEV-1/2 PASS review requires E3/E4, got {evidence_strength}",
                    )
                if derived["derived_groups_count"] < 2:
                    raise ValidationError(
                        "INSUFFICIENT_EVIDENCE_FOR_REVIEW",
                        "SEV-1/2 PASS review requires at least 2 independent source groups "
                        "derived from cited usable pins (copies of one original count once)",
                        {"derived_groups_count": derived["derived_groups_count"]},
                    )
                if same_source_crosscheck is True:
                    raise ValidationError(
                        "SAME_SOURCE_CONFLICT",
                        "SEV-1/2 review reports same-source crosscheck conflict; hold for manual gate",
                    )
            if STRENGTH_RANK[evidence_strength] < STRENGTH_RANK[issue["evidence_strength"]]:
                raise ValidationError(
                    "REVIEW_STRENGTH_MISMATCH",
                    "review evidence_strength is weaker than the issue evidence_strength",
                )

        payload = {
            "type": "independent_review",
            "issue_id": issue_id,
            "round": round_,
            "recorded_at": now_iso(),
            "reviewId": review_id,
            "reviewer_role": reviewer_role,
            "reviewerWorkstation": reviewer_workstation,
            "reviewerSlot": reviewer_slot,
            "verdict": verdict,
            "evidence_strength": evidence_strength,
            "independent_groups_count": independent_groups_count,
            "derived_groups_count": derived["derived_groups_count"],
            "unique_source_sha256": derived["unique_sha256"],
            "unique_same_source_groups": derived["unique_same_source_groups"],
            "target_identity": target_identity(issue["target"]),
            "modification_class": issue.get("modification_class"),
            "same_source_crosscheck": same_source_crosscheck,
            "source_pin_ids": source_pin_ids,
            "before_after_refs": before_after_refs,
            "non_target_protection": non_target_protection,
            "reproduced_screenshot_sha256": reproduced_screenshot_sha256,
            "decision": decision,
            "failures": failures,
            "input_manifest_sha256": input_manifest_sha256,
        }
        self.append_payload(payload)
        view = self.get_issue(issue_id)
        return {"issue": view, "review": payload}

    # -------------------------------------------------------------- manual gate
    def record_manual_gate(
        self,
        *,
        issue_id: str,
        round_: int,
        gate_id: str,
        reason: str,
        evidence,
        role: str,
        allowed_next,
        forbidden_claim: str,
        decision: str,
        decided_by: str | None = None,
        valid_scope: str = "",
        expires_at: str | None = None,
    ) -> dict:
        state = self._state_or_raise(issue_id)
        self._check_round_value(issue_id, state, round_)
        if not isinstance(gate_id, str) or not GATE_ID_RE.match(gate_id):
            raise ValidationError("BAD_GATE_ID", f"invalid gateId {gate_id!r}")
        if decision not in ("APPROVED", "REJECTED", "CONFIRMED_CONDITIONAL", "PENDING"):
            raise ValidationError("BAD_GATE_DECISION", f"unknown gate decision {decision!r}")
        if not reason or not role or not forbidden_claim or not isinstance(allowed_next, list) or not allowed_next:
            raise ValidationError(
                "BAD_GATE", "gate requires reason, role, allowed_next, forbidden_claim"
            )
        if decision != "PENDING" and (not decided_by or not str(decided_by).strip()):
            raise ValidationError("BAD_GATE", "decided_by is required for a non-pending decision")
        if not valid_scope:
            raise ValidationError("BAD_GATE", "valid_scope is required")
        payload = {
            "type": "manual_gate",
            "issue_id": issue_id,
            "round": round_,
            "recorded_at": now_iso(),
            "gateId": gate_id,
            "reason": reason,
            "evidence": evidence,
            "role": role,
            "allowedNext": allowed_next,
            "forbiddenClaim": forbidden_claim,
            "decision": decision,
            "decidedBy": decided_by,
            "validScope": valid_scope,
            "expiresAt": expires_at,
            "required": True,
        }
        self.append_payload(payload)
        return self.get_issue(issue_id)

    # ------------------------------------------------------------- publication
    def record_publication(
        self,
        *,
        issue_id: str,
        round_: int,
        publication_receipt_sha256: str,
        dual_domain_readback,
        version_sha256: str | None = None,
        generation: int | None = None,
        current_etag_before: str | None = None,
        current_etag_after: str | None = None,
    ) -> dict:
        state = self._state_or_raise(issue_id)
        self._check_round_value(issue_id, state, round_)
        if not is_sha256(publication_receipt_sha256):
            raise ValidationError("BAD_SHA256_FIELD", "publication_receipt_sha256 must be 64-hex sha256")
        dual = dual_domain_readback
        if isinstance(dual, bool):
            if not dual:
                raise ValidationError(
                    "PUBLISH_WITHOUT_READBACK", "dual_domain_readback must be true or both domains true"
                )
        elif isinstance(dual, dict):
            if len(dual) < 2 or not all(bool(v) for v in dual.values()):
                raise ValidationError(
                    "PUBLISH_WITHOUT_READBACK", "dual_domain_readback requires two truthy domains"
                )
        else:
            raise ValidationError("PUBLISH_WITHOUT_READBACK", "dual_domain_readback must be bool or object")
        if version_sha256 is not None and not is_sha256(version_sha256):
            raise ValidationError("BAD_SHA256_FIELD", "version_sha256 must be 64-hex sha256")
        payload = {
            "type": "publication",
            "issue_id": issue_id,
            "round": round_,
            "recorded_at": now_iso(),
            "publication_receipt_sha256": publication_receipt_sha256,
            "dual_domain_readback": dual,
            "version_sha256": version_sha256,
            "generation": generation,
            "current_etag_before": current_etag_before,
            "current_etag_after": current_etag_after,
        }
        self.append_payload(payload)
        return self.get_issue(issue_id)

    # ---------------------------------------------------------------- statuses
    def preflight_transition(self, issue_id: str, round_: int, to_status: str, **extra) -> dict:
        state = self._state_or_raise(issue_id)
        self._check_transition(state, issue_id, round_, to_status, extra)
        return self._view(state)

    def transition(
        self,
        *,
        issue_id: str,
        round_: int,
        to_status: str,
        actor_slot: str = "slot-candidate",
        reason: str = "",
        merge_commit: str | None = None,
        rollback_ref: str | None = None,
        publication_receipt_sha256: str | None = None,
        dual_domain_readback=None,
        version_sha256: str | None = None,
        generation: int | None = None,
    ) -> dict:
        state = self._state_or_raise(issue_id)
        extra = {
            "reason": reason,
            "merge_commit": merge_commit,
            "rollback_ref": rollback_ref,
            "publication_receipt_sha256": publication_receipt_sha256,
            "dual_domain_readback": dual_domain_readback,
            "version_sha256": version_sha256,
            "generation": generation,
        }
        self._check_transition(state, issue_id, round_, to_status, extra)

        if merge_commit is not None:
            self.append_payload(
                {
                    "type": "merge",
                    "issue_id": issue_id,
                    "round": round_,
                    "recorded_at": now_iso(),
                    "merge_commit": merge_commit,
                    "actor_slot": actor_slot,
                    "reason": reason,
                }
            )
        if to_status == "published" and publication_receipt_sha256 is not None:
            self.append_payload(
                {
                    "type": "publication",
                    "issue_id": issue_id,
                    "round": round_,
                    "recorded_at": now_iso(),
                    "publication_receipt_sha256": publication_receipt_sha256,
                    "dual_domain_readback": dual_domain_readback,
                    "version_sha256": version_sha256,
                    "generation": generation,
                }
            )
        if to_status == "rolled_back":
            self.append_payload(
                {
                    "type": "rollback",
                    "issue_id": issue_id,
                    "round": round_,
                    "recorded_at": now_iso(),
                    "rollback_ref": rollback_ref,
                    "actor_slot": actor_slot,
                    "reason": reason,
                }
            )
        payload = {
            "type": "status",
            "issue_id": issue_id,
            "round": round_,
            "recorded_at": now_iso(),
            "from": state["status"],
            "to": to_status,
            "blocked_from": state["status"] if to_status == "blocked" else None,
            "actor_slot": actor_slot,
            "reason": reason,
            "refs": {
                "merge_commit": merge_commit,
                "rollback_ref": rollback_ref,
                "publication_receipt_sha256": publication_receipt_sha256,
                "version_sha256": version_sha256,
                "generation": generation,
            },
        }
        self.append_payload(payload)
        return self.get_issue(issue_id)

    def _check_transition(self, state, issue_id, round_, to_status, extra):
        issue = state["issue"]
        current = state["status"]
        if to_status not in STATUSES:
            raise ValidationError("BAD_STATUS", f"invalid target status {to_status!r}")
        self._check_round_value(issue_id, state, round_)
        # Round must be an already registered round (no silent advance).
        if round_ not in state["rounds"]:
            raise ValidationError(
                "ROUND_NOT_REGISTERED",
                f"round {round_} has no registered observation for {issue_id}; add_round first",
            )
        effective = issue.get("severity_after_triage") or issue.get("severity_initial")
        if current == to_status:
            raise ValidationError("STATUS_UNCHANGED", f"issue {issue_id} is already {to_status}")

        is_dup = bool(issue.get("is_duplicate"))
        if is_dup and to_status not in ("triaged", "blocked", "rejected", "deferred"):
            raise ValidationError(
                "DUPLICATE_NOT_A_DATA_TASK",
                f"issue {issue_id} is a duplicate of {issue.get('duplicate_of')}; it cannot advance as a data task",
            )

        # --- source conflict / manual gate pending blocks progress
        gates = state["gates"]
        gate = gates[-1] if gates else None
        gate_required = bool(issue.get("manual_gate") and isinstance(issue.get("manual_gate"), dict) and issue["manual_gate"].get("required"))
        if gate_required and gate is None and to_status not in ("blocked", "rejected", "deferred"):
            raise ValidationError(
                "MANUAL_GATE_PENDING", "a manual gate is required on this issue before it can advance"
            )
        if gate_required and gate is not None and gate.get("decision") == "PENDING" and to_status not in (
            "blocked",
            "rejected",
            "deferred",
        ):
            raise ValidationError("MANUAL_GATE_PENDING", "manual gate decision is still PENDING")

        # --- special states
        if to_status == "blocked":
            if not (isinstance(extra.get("reason"), str) and extra["reason"].strip()):
                raise ValidationError("REASON_REQUIRED", "blocked requires a non-empty reason")
            if current == "closed":
                raise ValidationError("STATUS_TRANSITION_FORBIDDEN", "cannot block a closed issue; reopen first")
            return

        if to_status == "deferred":
            if effective not in ("HOLD", "INFO"):
                raise ValidationError(
                    "DEFER_NOT_ALLOWED", f"deferred is only allowed for HOLD/INFO, not {effective}"
                )
            if current == "closed":
                raise ValidationError("STATUS_TRANSITION_FORBIDDEN", "closed issue cannot be deferred")
            return

        if to_status == "rejected":
            if not (isinstance(extra.get("reason"), str) and extra["reason"].strip()):
                raise ValidationError("REASON_REQUIRED", "rejected requires a non-empty reason")
            if current == "closed":
                raise ValidationError("STATUS_TRANSITION_FORBIDDEN", "closed issue cannot be rejected")
            if effective == "HOLD" and current in ("open", "triaged", "deferred") and (
                gate is None or gate.get("decision") != "APPROVED"
            ):
                raise ValidationError("HOLD_BLOCKED", "HOLD issues need an approved manual gate to leave deferred")
            return

        if to_status == "rolled_back":
            if current not in ("local_verified", "merged", "published", "independent_pass"):
                raise ValidationError(
                    "STATUS_TRANSITION_FORBIDDEN",
                    f"rolled_back requires local_verified/merged/published, current={current}",
                )
            if not extra.get("rollback_ref"):
                raise ValidationError("ROLLBACK_REF_REQUIRED", "rolled_back requires rollback_ref")
            return

        # --- reopen paths
        if current == "blocked":
            # going forward from blocked must resume at triaged (or stay in
            # blocked/rejected/deferred handled above)
            if to_status not in ("triaged",):
                if to_status == "rejected":
                    return
                if not (FORWARD_RANK.get(to_status, -1) >= 0):
                    raise ValidationError("STATUS_TRANSITION_FORBIDDEN", f"blocked cannot go to {to_status}")
                # allow returning only to the pre-block status
                if to_status != state.get("blocked_from"):
                    raise ValidationError(
                        "STATUS_TRANSITION_FORBIDDEN",
                        f"blocked issue {issue_id} may only resume to its pre-block status "
                        f"{state.get('blocked_from')} or triaged",
                    )
        elif current == "rejected":
            if to_status not in ("open", "triaged"):
                raise ValidationError(
                    "STATUS_TRANSITION_FORBIDDEN", f"rejected issue may only reopen to open/triaged, not {to_status}"
                )
        elif current == "rolled_back":
            if to_status not in ("triaged",):
                raise ValidationError(
                    "STATUS_TRANSITION_FORBIDDEN", f"rolled_back issue may only go to triaged, not {to_status}"
                )
        elif current == "deferred":
            if to_status not in ("triaged", "open", "rejected"):
                raise ValidationError(
                    "STATUS_TRANSITION_FORBIDDEN", f"deferred issue may only go to open/triaged, not {to_status}"
                )
            if effective == "HOLD" and to_status != "rejected":
                raise ValidationError(
                    "HOLD_BLOCKED",
                    "HOLD issues cannot leave deferred into the repair queue without manual re-triage",
                )
        elif current == "published":
            if to_status != "closed":
                raise ValidationError(
                    "STATUS_TRANSITION_FORBIDDEN", f"published issue may only move to closed, not {to_status}"
                )
        elif current == "closed":
            raise ValidationError("STATUS_TRANSITION_FORBIDDEN", "closed issue cannot transition")
        else:
            # Forward chain cannot skip steps, with two documented shortcuts:
            # - open -> candidate: an issue created already structured (identity
            #   resolved, class/evidence set) does not need a separate triage stop;
            # - local_verified -> closed for SEV-3: SOP 1.2 only requires a
            #   re-verification receipt for SEV-3 closure.
            cur_rank = FORWARD_RANK[current]
            to_rank = FORWARD_RANK[to_status]
            allowed_shortcuts = set()
            if current == "open":
                allowed_shortcuts.add("candidate")
            if current == "local_verified" and effective == "SEV-3":
                allowed_shortcuts.add("closed")
            if to_rank < 0:
                raise ValidationError("STATUS_TRANSITION_FORBIDDEN", f"unsupported transition {current}->{to_status}")
            if to_status in allowed_shortcuts:
                pass
            elif to_rank != cur_rank + 1:
                if to_rank > cur_rank + 1:
                    raise ValidationError(
                        "STEP_SKIPPED",
                        f"cannot skip from {current} to {to_status}; next is {FORWARD_CHAIN[cur_rank + 1]}",
                    )
                raise ValidationError(
                    "STATUS_TRANSITION_FORBIDDEN", f"cannot move backward from {current} to {to_status}"
                )

        # --- severity gates
        if effective == "HOLD" and to_status not in ("deferred", "rejected", "triaged", "open"):
            raise ValidationError("HOLD_BLOCKED", "HOLD issue cannot enter repair/merge queue")
        if effective == "INFO":
            if to_status in ("candidate", "local_verified", "independent_pass", "merged", "published", "closed"):
                if gate is None or gate.get("decision") not in ("APPROVED", "CONFIRMED_CONDITIONAL"):
                    raise ValidationError(
                        "MANUAL_GATE_PENDING", "INFO issue needs an approving manual gate before action"
                    )
                if gate.get("decision") == "CONFIRMED_CONDITIONAL" and to_status in ("merged", "published"):
                    raise ValidationError(
                        "MANUAL_GATE_PENDING", "conditional gate does not permit merge/publish"
                    )
        if effective == "SEV-1":
            if to_status in ("candidate", "local_verified", "independent_pass", "merged", "published", "closed"):
                if gate is None or gate.get("decision") != "APPROVED":
                    raise ValidationError(
                        "MANUAL_GATE_PENDING", "SEV-1 requires an APPROVED manual gate before advancing"
                    )
        if gate_required and gate is not None and gate.get("decision") == "REJECTED" and to_status not in (
            "rejected",
            "blocked",
            "deferred",
        ):
            raise ValidationError("MANUAL_GATE_REJECTED", "manual gate rejected further progress")

        # --- evidence strength ceilings (SOP 4.3: E0/E1 candidate/triage only)
        if to_status in ("local_verified", "independent_pass", "merged", "published", "closed"):
            if issue["evidence_strength"] in ("E0_none", "E1_self_observation"):
                raise ValidationError(
                    "INSUFFICIENT_EVIDENCE_STRENGTH",
                    f"{issue['evidence_strength']} only supports candidate/triage; cannot reach {to_status}",
                )

        # --- target/identity resolution
        if to_status in ("candidate", "local_verified", "independent_pass", "merged", "published", "closed"):
            target = issue["target"]
            if target.get("entity_id") is None:
                raise ValidationError(
                    "TARGET_UNRESOLVED", "entity_id is missing; resolve target (triaged) before repair work"
                )
            if issue.get("modification_class") in UNRESOLVED_CLASSES:
                raise ValidationError(
                    "TARGET_UNRESOLVED", "modification_class is unresolved; cannot advance"
                )
            if to_status == "candidate" and current == "triaged":
                # direct triaged -> candidate only after identity+class resolved
                pass
            if issue.get("evidence_class") not in DATA_EVIDENCE_CLASSES:
                raise ValidationError(
                    "DATA_CHANGE_NOT_ALLOWED_FOR_EVIDENCE_CLASS",
                    f"evidence_class={issue.get('evidence_class')} cannot enter the data modification chain",
                )
            if not issue.get("data_task", True):
                raise ValidationError("DUPLICATE_NOT_A_DATA_TASK", "duplicate records create no data task")
            if not issue.get("source_pin_ids"):
                raise ValidationError("SOURCE_PIN_REQUIRED", "usable source_pin_ids required before candidate")
            self._validate_pin_refs(issue.get("source_pin_ids") or [], require_usable=True)

        # --- per-status preconditions
        if to_status == "candidate":
            return

        if to_status == "local_verified":
            if not state["verifications"]:
                raise ValidationError(
                    "VERIFICATION_REQUIRED", "local_verified requires recorded before/after/nontarget verification"
                )
            return

        if to_status == "independent_pass":
            if not state["verifications"]:
                raise ValidationError("VERIFICATION_REQUIRED", "independent_pass requires verification")
            valid_pass, reason = self._latest_valid_pass_review(state, issue)
            if effective in ("SEV-1", "SEV-2") and valid_pass is None:
                raise ValidationError(
                    "INDEPENDENT_REVIEW_REQUIRED",
                    f"SEV-1/2 independent_pass requires a current PASS review ({reason})",
                    {"reason": reason},
                )
            return

        if to_status == "merged":
            if not state["verifications"]:
                raise ValidationError("VERIFICATION_REQUIRED", "merged requires verification")
            valid_pass, reason = self._latest_valid_pass_review(state, issue)
            if valid_pass is None:
                raise ValidationError(
                    "INDEPENDENT_REVIEW_REQUIRED",
                    f"merged requires a current PASS review matching latest verification, target and round ({reason})",
                    {"reason": reason},
                )
            mc = extra.get("merge_commit")
            if not is_commit40(mc):
                raise ValidationError("MERGE_COMMIT_REQUIRED", "merged requires a 40-hex merge_commit")
            if effective in ("SEV-1", "SEV-2"):
                if issue["evidence_strength"] not in ("E3_cross_source_or_official_chain", "E4_independent_reverification"):
                    raise ValidationError(
                        "INSUFFICIENT_EVIDENCE_STRENGTH",
                        f"SEV-1/2 merge requires E3/E4, got {issue['evidence_strength']}",
                    )
            return

        if to_status == "published":
            valid_pass, reason = self._latest_valid_pass_review(state, issue)
            if effective in ("SEV-1", "SEV-2") and valid_pass is None:
                raise ValidationError(
                    "INDEPENDENT_REVIEW_REQUIRED",
                    f"SEV-1/2 published requires a current PASS review ({reason})",
                    {"reason": reason},
                )
            receipt = extra.get("publication_receipt_sha256")
            if not is_sha256(receipt):
                raise ValidationError(
                    "PUBLISH_WITHOUT_READBACK", "published requires a 64-hex publication receipt sha256"
                )
            dual = extra.get("dual_domain_readback")
            if isinstance(dual, bool):
                if not dual:
                    raise ValidationError("PUBLISH_WITHOUT_READBACK", "dual_domain_readback is false")
            elif isinstance(dual, dict):
                if len(dual) < 2 or not all(bool(v) for v in dual.values()):
                    raise ValidationError("PUBLISH_WITHOUT_READBACK", "dual-domain readback incomplete")
            else:
                raise ValidationError("PUBLISH_WITHOUT_READBACK", "dual_domain_readback missing")
            if effective in ("SEV-1", "SEV-2") and issue["evidence_strength"] not in (
                "E3_cross_source_or_official_chain",
                "E4_independent_reverification",
            ):
                raise ValidationError(
                    "INSUFFICIENT_EVIDENCE_STRENGTH",
                    f"SEV-1/2 publish requires E3/E4, got {issue['evidence_strength']}",
                )
            return

        if to_status == "closed":
            if effective in ("SEV-1", "SEV-2"):
                valid_pass, reason = self._latest_valid_pass_review(state, issue)
                if valid_pass is None:
                    raise ValidationError(
                        "CLOSE_NOT_ALLOWED",
                        f"SEV-1/2 close requires a current PASS review matching latest verification, target and round ({reason})",
                        {"reason": reason},
                    )
                if not state["verifications"]:
                    raise ValidationError("CLOSE_NOT_ALLOWED", "SEV-1/2 close requires verified before/after")
                if not state["publications"]:
                    raise ValidationError(
                        "CLOSE_NOT_ALLOWED", "SEV-1/2 close requires publication receipt and dual-domain readback"
                    )
                if current != "published":
                    raise ValidationError("CLOSE_NOT_ALLOWED", "SEV-1/2 close requires published state first")
                if gate is None or gate.get("decision") not in ("APPROVED", "CONFIRMED_CONDITIONAL"):
                    raise ValidationError("MANUAL_GATE_PENDING", "SEV-1/2 close requires a manual gate decision")
                return
            if effective == "SEV-3":
                if not state["verifications"]:
                    raise ValidationError("CLOSE_NOT_ALLOWED", "SEV-3 close requires a re-verification receipt")
                if gate is not None and gate.get("decision") == "REJECTED":
                    raise ValidationError("CLOSE_NOT_ALLOWED", "manual gate rejected closure")
                if gate is not None and gate.get("decision") == "CONFIRMED_CONDITIONAL":
                    if not gate.get("decidedBy"):
                        raise ValidationError("CLOSE_NOT_ALLOWED", "conditional pass needs sign-off")
                return
            if effective == "INFO":
                if gate is None:
                    raise ValidationError("CLOSE_NOT_ALLOWED", "INFO close requires a manual decision")
                if gate.get("decision") not in ("APPROVED", "REJECTED", "CONFIRMED_CONDITIONAL"):
                    raise ValidationError("CLOSE_NOT_ALLOWED", "INFO close requires a decided manual gate")
                return
            raise ValidationError("CLOSE_NOT_ALLOWED", f"{effective} issues cannot be closed as completed")
