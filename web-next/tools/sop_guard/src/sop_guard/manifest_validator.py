"""Batch manifest validator (SOP 4.2 dedupe + 7.1/7.2 batch manifest).

Fail-closed rules:
- Schema/field/invariant checks with stable machine-readable codes.
- Identity entries: every bundle carries ``items`` (per-feature repair
  identities).  Duplicate ``(batchId, year, level, featureId)`` anywhere in the
  batch is rejected with ``DUPLICATE_IDENTITY`` -- identical intent is NOT
  silently merged here; the caller must dedupe before validating (see
  ``dedupe_report`` which reports duplicates without writing anything).
- ``dedupe.conflictPolicy`` must be ``"reject"``.
- Non-target protection must be all green (with the single documented
  exception of ``publicFieldsUnchanged`` for an approved ``public_attribute``
  batch that carries an APPROVED manual gate).
- Preview must be isolated; test binding commit/tree must be full 40-hex.
- ``check_against_history`` detects already-applied repairs (DUPLICATE_REPAIR,
  skipped with ``already_applied_ref``) and conflicting repairs
  (CONFLICTING_REPAIR, fail-closed).

This validator performs validation only.  It never writes, never applies
patches and never fans out lineage.
"""
from __future__ import annotations

import re

from .issue_board import (
    ISSUE_ID_RE,
    MODIFICATION_CLASSES,
    DATA_EVIDENCE_CLASSES,
    compute_dedupe_key,
)
from .util import (
    ValidationError,
    canonical_sha256,
    check_required,
    is_commit40,
    is_sha256,
)

MANIFEST_SCHEMA = "ctamap.repair-batch.manifest.v1"
BATCH_ID_RE = re.compile(r"^batch-\d{8}-\d{3,}$")
RULE_ID_RE = re.compile(r"^RULE-[A-Za-z0-9._-]{2,80}$")
REFINED_CLASSES = (
    "geometry",
    "public_attribute",
    "internal_attribute",
    "parent",
    "parent_code",
    "parent_link",
    "source",
)
MANIFEST_STATUSES = (
    "candidate",
    "local_verified",
    "independent_pass",
    "merged",
    "published",
    "blocked",
    "rolled_back",
)
NONTARGET_REQUIRED = (
    "closureVerified",
    "nonselectedUnchanged",
    "outerBoundaryUnchanged",
    "maritimeUnchanged",
)

REQUIRED_TOP = (
    "schema",
    "batchId",
    "issueIds",
    "createdAt",
    "authorSlot",
    "scope",
    "modificationClass",
    "entityIds",
    "lineageSha256",
    "closureSha256",
    "sourcePins",
    "rules",
    "bundles",
    "dedupe",
    "nonTargetProtection",
    "base",
    "preview",
    "testBinding",
    "status",
    "limitations",
    "manualGate",
)
IDENTITY_KEYS = ("year", "level", "featureId", "entityId", "ruleId", "sourceIssueId", "patchParentVersion")


def _identity_key(item):
    return (item["year"], item["level"], item["featureId"])


def _all_identities(manifest):
    out = []
    for bi, bundle in enumerate(manifest.get("bundles", [])):
        if not isinstance(bundle, dict):
            raise ValidationError("BAD_BUNDLE", f"bundles[{bi}] must be an object")
        items = bundle.get("items")
        if not isinstance(items, list) or not items:
            raise ValidationError(
                "MISSING_IDENTITY",
                f"bundles[{bi}] must carry a non-empty 'items' list of repair identities",
            )
        for ii, item in enumerate(items):
            if not isinstance(item, dict):
                raise ValidationError("BAD_IDENTITY", f"bundles[{bi}].items[{ii}] must be an object")
            check_required(item, IDENTITY_KEYS, f"bundles[{bi}].items[{ii}]", code="MISSING_IDENTITY_FIELD")
            out.append((bi, ii, bundle, item))
    return out


def _validate_scope(scope):
    if not isinstance(scope, dict):
        raise ValidationError("BAD_SCOPE", "scope must be an object")
    check_required(scope, ("years", "levels", "provinces"), "scope", code="BAD_SCOPE")
    if not isinstance(scope["years"], list) or not scope["years"]:
        raise ValidationError("BAD_SCOPE", "scope.years must be a non-empty list")
    for y in scope["years"]:
        if not isinstance(y, int) or isinstance(y, bool) or y < 1900 or y > 2200:
            raise ValidationError("BAD_SCOPE", f"scope.years entry invalid: {y!r}")
    if len(set(scope["years"])) != len(scope["years"]):
        raise ValidationError("BAD_SCOPE", "scope.years contains duplicates")
    if not isinstance(scope["levels"], list) or not scope["levels"]:
        raise ValidationError("BAD_SCOPE", "scope.levels must be a non-empty list")
    if not all(isinstance(x, str) and x for x in scope["levels"]):
        raise ValidationError("BAD_SCOPE", "scope.levels entries must be non-empty strings")
    if not isinstance(scope["provinces"], list) or not all(isinstance(x, str) for x in scope["provinces"]):
        raise ValidationError("BAD_SCOPE", "scope.provinces must be a list of strings")
    return set(scope["years"]), set(scope["levels"])


def validate_manifest(manifest: dict) -> dict:
    """Validate a batch manifest fail-closed.  Returns a small validation summary."""
    if not isinstance(manifest, dict):
        raise ValidationError("BAD_MANIFEST", "manifest must be a JSON object")
    check_required(manifest, REQUIRED_TOP, "manifest", code="MISSING_FIELD")
    if manifest["schema"] != MANIFEST_SCHEMA:
        raise ValidationError(
            "BAD_SCHEMA", f"manifest schema must be {MANIFEST_SCHEMA!r}, got {manifest['schema']!r}"
        )
    batch_id = manifest["batchId"]
    if not isinstance(batch_id, str) or not BATCH_ID_RE.match(batch_id):
        raise ValidationError("BAD_BATCH_ID", f"invalid batchId {batch_id!r}")
    issue_ids = manifest["issueIds"]
    if not isinstance(issue_ids, list) or not issue_ids:
        raise ValidationError("BAD_ISSUE_IDS", "issueIds must be a non-empty list")
    for iid in issue_ids:
        if not isinstance(iid, str) or not ISSUE_ID_RE.match(iid):
            raise ValidationError("BAD_ISSUE_IDS", f"invalid issue id {iid!r}")
    if len(set(issue_ids)) != len(issue_ids):
        raise ValidationError("BAD_ISSUE_IDS", "issueIds contains duplicates")
    if not isinstance(manifest["createdAt"], str) or not manifest["createdAt"].strip():
        raise ValidationError("MISSING_FIELD", "createdAt must be a non-empty timestamp string")
    if not isinstance(manifest["authorSlot"], str) or not manifest["authorSlot"].strip():
        raise ValidationError("MISSING_FIELD", "authorSlot is required")

    years_set, levels_set = _validate_scope(manifest["scope"])

    mclass = manifest["modificationClass"]
    if mclass == "mixed" or mclass not in REFINED_CLASSES or mclass not in MODIFICATION_CLASSES:
        raise ValidationError(
            "BAD_MODIFICATION_CLASS",
            f"modificationClass must be one refined class {list(REFINED_CLASSES)}, got {mclass!r}",
        )

    if not isinstance(manifest["entityIds"], list) or not manifest["entityIds"]:
        raise ValidationError("MISSING_FIELD", "entityIds must be a non-empty list")
    if not all(isinstance(e, str) and e for e in manifest["entityIds"]):
        raise ValidationError("BAD_MANIFEST", "entityIds entries must be non-empty strings")

    for key in ("lineageSha256", "closureSha256"):
        if not is_sha256(manifest[key]):
            raise ValidationError("BAD_SHA256_FIELD", f"{key} must be a 64-hex lowercase sha256")

    # ---- sourcePins
    pins = manifest["sourcePins"]
    if not isinstance(pins, list) or not pins:
        raise ValidationError("SOURCE_PIN_REQUIRED", "sourcePins must be a non-empty list")
    for i, pin in enumerate(pins):
        if not isinstance(pin, dict):
            raise ValidationError("BAD_SOURCE_PIN", f"sourcePins[{i}] must be an object")
        check_required(pin, ("sourceId", "sha256", "bytes"), f"sourcePins[{i}]", code="BAD_SOURCE_PIN")
        if not isinstance(pin["sourceId"], str) or not pin["sourceId"].strip():
            raise ValidationError("BAD_SOURCE_PIN", f"sourcePins[{i}].sourceId invalid")
        if not is_sha256(pin["sha256"]):
            raise ValidationError("BAD_SOURCE_PIN", f"sourcePins[{i}].sha256 must be 64-hex")
        if not (isinstance(pin["bytes"], int) and pin["bytes"] >= 0):
            raise ValidationError("BAD_SOURCE_PIN", f"sourcePins[{i}].bytes must be non-negative int")
    pin_ids = [p["sourceId"] for p in pins]
    if len(set(pin_ids)) != len(pin_ids):
        raise ValidationError("DUPLICATE_SOURCE_PIN", "sourcePins contains duplicate sourceId entries")

    # ---- rules
    rules = manifest["rules"]
    if not isinstance(rules, list) or not rules:
        raise ValidationError("MISSING_FIELD", "rules must be a non-empty list")
    rule_map = {}
    for i, rule in enumerate(rules):
        if not isinstance(rule, dict):
            raise ValidationError("BAD_RULE", f"rules[{i}] must be an object")
        check_required(
            rule, ("ruleId", "sha256", "scriptSha256", "toolVersion"), f"rules[{i}]", code="BAD_RULE"
        )
        if not isinstance(rule["ruleId"], str) or not RULE_ID_RE.match(rule["ruleId"]):
            raise ValidationError("BAD_RULE", f"rules[{i}].ruleId invalid: {rule['ruleId']!r}")
        if not is_sha256(rule["sha256"]):
            raise ValidationError("BAD_RULE", f"rules[{i}].sha256 must be 64-hex")
        if not is_sha256(rule["scriptSha256"]):
            raise ValidationError("BAD_RULE", f"rules[{i}].scriptSha256 must be 64-hex")
        if not isinstance(rule["toolVersion"], str) or not rule["toolVersion"].strip():
            raise ValidationError("BAD_RULE", f"rules[{i}].toolVersion required")
        if rule["ruleId"] in rule_map:
            raise ValidationError("DUPLICATE_RULE_ID", f"ruleId repeated: {rule['ruleId']}")
        rule_map[rule["ruleId"]] = rule

    # ---- bundles + identities
    bundles = manifest["bundles"]
    if not isinstance(bundles, list) or not bundles:
        raise ValidationError("MISSING_FIELD", "bundles must be a non-empty list")
    bundle_shas = {}
    for i, bundle in enumerate(bundles):
        if not isinstance(bundle, dict):
            raise ValidationError("BAD_BUNDLE", f"bundles[{i}] must be an object")
        check_required(
            bundle,
            ("year", "bundleSha256", "beforeSha256", "afterSha256"),
            f"bundles[{i}]",
            code="BAD_BUNDLE",
        )
        if not isinstance(bundle["year"], int) or isinstance(bundle["year"], bool):
            raise ValidationError("BAD_BUNDLE", f"bundles[{i}].year must be int")
        for key in ("bundleSha256", "beforeSha256", "afterSha256"):
            if not is_sha256(bundle[key]):
                raise ValidationError("BAD_BUNDLE", f"bundles[{i}].{key} must be 64-hex")
        if bundle["beforeSha256"] == bundle["afterSha256"]:
            raise ValidationError(
                "NOOP_BUNDLE",
                f"bundles[{i}] beforeSha256 == afterSha256; a no-op needs a noop_duplicate receipt, not a patch",
            )
        if bundle["year"] not in years_set:
            raise ValidationError(
                "BUNDLE_OUT_OF_SCOPE",
                f"bundles[{i}].year {bundle['year']} is not in scope.years {sorted(years_set)}",
            )
        bundle_shas[i] = bundle

    identities = _all_identities(manifest)
    seen = {}
    for bi, ii, bundle, item in identities:
        label = f"bundles[{bi}].items[{ii}]"
        if not isinstance(item["year"], int) or isinstance(item["year"], bool):
            raise ValidationError("BAD_IDENTITY", f"{label}.year must be int")
        for key in ("level", "featureId", "entityId", "sourceIssueId", "patchParentVersion", "ruleId"):
            if not isinstance(item[key], str) or not item[key].strip():
                raise ValidationError("BAD_IDENTITY", f"{label}.{key} must be a non-empty string")
        if item["year"] != bundle["year"]:
            raise ValidationError(
                "IDENTITY_YEAR_MISMATCH",
                f"{label}.year {item['year']} != bundle year {bundle['year']}",
            )
        if item["year"] not in years_set or item["level"] not in levels_set:
            raise ValidationError(
                "IDENTITY_OUT_OF_SCOPE",
                f"{label} ({item['year']}, {item['level']}) outside manifest scope",
            )
        if item["ruleId"] not in rule_map:
            raise ValidationError("UNKNOWN_RULE", f"{label}.ruleId {item['ruleId']!r} not in manifest rules")
        if item["sourceIssueId"] not in issue_ids:
            raise ValidationError(
                "UNKNOWN_SOURCE_ISSUE", f"{label}.sourceIssueId {item['sourceIssueId']!r} not in issueIds"
            )
        if item["entityId"] not in manifest["entityIds"]:
            raise ValidationError(
                "ENTITY_NOT_DECLARED", f"{label}.entityId {item['entityId']!r} not in entityIds"
            )
        if item.get("modificationClass") is not None and item["modificationClass"] != mclass:
            raise ValidationError(
                "IDENTITY_CLASS_MISMATCH",
                f"{label}.modificationClass {item['modificationClass']!r} != {mclass!r}",
            )
        if item["patchParentVersion"] in ("", "current", "latest", "TBD", "TODO"):
            raise ValidationError(
                "PATCH_PARENT_VERSION_UNPINNED",
                f"{label}.patchParentVersion must pin an explicit activation version, got {item['patchParentVersion']!r}",
            )
        if item.get("batchId") is not None and item["batchId"] != batch_id:
            raise ValidationError("IDENTITY_BATCH_MISMATCH", f"{label}.batchId does not match manifest batchId")
        key = _identity_key(item)
        if key in seen:
            prev_bi, prev_ii, prev_bundle, prev_item = seen[key]
            same_intent = (
                prev_item["ruleId"] == item["ruleId"]
                and prev_item["sourceIssueId"] == item["sourceIssueId"]
                and prev_item["entityId"] == item["entityId"]
                and prev_item["patchParentVersion"] == item["patchParentVersion"]
                and prev_bundle["afterSha256"] == bundle["afterSha256"]
            )
            raise ValidationError(
                "DUPLICATE_IDENTITY",
                f"duplicate repair identity {key} at bundles[{bi}].items[{ii}] "
                f"(first at bundles[{prev_bi}].items[{prev_ii}]); "
                + ("same intent - dedupe before building the batch" if same_intent else "CONFLICTING_REPAIR"),
                {
                    "identity": {"batchId": batch_id, "year": key[0], "level": key[1], "featureId": key[2]},
                    "first": {"bundle": prev_bi, "item": prev_ii},
                    "duplicate": {"bundle": bi, "item": ii},
                    "same_intent": same_intent,
                    "classification": "DUPLICATE_REPAIR" if same_intent else "CONFLICTING_REPAIR",
                },
            )
        seen[key] = (bi, ii, bundle, item)

    # ---- dedupe block
    dedupe = manifest["dedupe"]
    if not isinstance(dedupe, dict):
        raise ValidationError("BAD_DEDUPE", "dedupe must be an object")
    check_required(
        dedupe,
        ("dedupeKeys", "duplicateOfIssue", "alreadyAppliedRef", "conflictPolicy"),
        "dedupe",
        code="BAD_DEDUPE",
    )
    if dedupe["conflictPolicy"] != "reject":
        raise ValidationError("BAD_DEDUPE", "dedupe.conflictPolicy must be 'reject'")
    if not isinstance(dedupe["dedupeKeys"], list) or not dedupe["dedupeKeys"]:
        raise ValidationError("BAD_DEDUPE", "dedupe.dedupeKeys must be a non-empty list")
    for k in dedupe["dedupeKeys"]:
        if not is_sha256(k):
            raise ValidationError("BAD_DEDUPE", f"dedupeKeys entry must be 64-hex sha256, got {k!r}")
    if len(set(dedupe["dedupeKeys"])) != len(dedupe["dedupeKeys"]):
        raise ValidationError("BAD_DEDUPE", "dedupeKeys contains duplicates")
    if dedupe["duplicateOfIssue"] is not None and not (
        isinstance(dedupe["duplicateOfIssue"], str) and ISSUE_ID_RE.match(dedupe["duplicateOfIssue"])
    ):
        raise ValidationError("BAD_DEDUPE", "dedupe.duplicateOfIssue must be null or ISS-*")
    if dedupe["alreadyAppliedRef"] is not None and not isinstance(dedupe["alreadyAppliedRef"], str):
        raise ValidationError("BAD_DEDUPE", "alreadyAppliedRef must be null or string")

    # ---- non-target protection
    ntp = manifest["nonTargetProtection"]
    if not isinstance(ntp, dict):
        raise ValidationError("BAD_NONTARGET", "nonTargetProtection must be an object")
    check_required(ntp, NONTARGET_REQUIRED + ("publicFieldsUnchanged",), "nonTargetProtection", code="BAD_NONTARGET")
    for key in NONTARGET_REQUIRED:
        if ntp[key] is not True:
            raise ValidationError(
                "NONTARGET_PROTECTION_FAILED", f"nonTargetProtection.{key} must be true", {"check": key}
            )
    public_ok = ntp["publicFieldsUnchanged"]
    if not isinstance(public_ok, bool):
        raise ValidationError("BAD_NONTARGET", "nonTargetProtection.publicFieldsUnchanged must be boolean")
    if not public_ok and mclass != "public_attribute":
        raise ValidationError(
            "NONTARGET_PROTECTION_FAILED",
            "publicFieldsUnchanged=false is only allowed when modificationClass=public_attribute",
        )

    # ---- manual gate block (validated early because class rules depend on it)
    gate = manifest["manualGate"]
    if not isinstance(gate, dict):
        raise ValidationError("BAD_MANUAL_GATE", "manualGate must be an object")
    check_required(gate, ("required", "gateId", "decision"), "manualGate", code="BAD_MANUAL_GATE")
    if not isinstance(gate["required"], bool):
        raise ValidationError("BAD_MANUAL_GATE", "manualGate.required must be boolean")
    if gate["required"]:
        if not isinstance(gate["gateId"], str) or not gate["gateId"].strip():
            raise ValidationError("BAD_MANUAL_GATE", "manualGate.gateId required when required=true")
        if gate["decision"] not in ("APPROVED", "CONFIRMED_CONDITIONAL"):
            raise ValidationError(
                "MANUAL_GATE_PENDING", f"manualGate.required=true but decision={gate['decision']!r}"
            )
    else:
        if gate["gateId"] is not None or gate["decision"] is not None:
            raise ValidationError("BAD_MANUAL_GATE", "gateId/decision must be null when required=false")

    if mclass == "public_attribute":
        if not gate["required"] or gate["decision"] != "APPROVED":
            raise ValidationError(
                "MANUAL_GATE_PENDING", "public_attribute modification requires an APPROVED manual gate"
            )
        if public_ok is not False:
            raise ValidationError(
                "NONTARGET_PROTECTION_FAILED",
                "public_attribute batch must declare publicFieldsUnchanged=false (public fields intentionally change)",
            )

    # ---- base
    base = manifest["base"]
    if not isinstance(base, dict):
        raise ValidationError("BAD_BASE", "base must be an object")
    check_required(base, ("baseVersion", "rootIndexSha256", "manifestSha256", "parentVersion"), "base", code="BAD_BASE")
    if not isinstance(base["baseVersion"], str) or not base["baseVersion"].strip():
        raise ValidationError("BAD_BASE", "base.baseVersion required")
    if not is_sha256(base["rootIndexSha256"]):
        raise ValidationError("BAD_SHA256_FIELD", "base.rootIndexSha256 must be 64-hex")
    if not is_sha256(base["manifestSha256"]):
        raise ValidationError("BAD_SHA256_FIELD", "base.manifestSha256 must be 64-hex")
    if not isinstance(base["parentVersion"], str) or not base["parentVersion"].strip():
        raise ValidationError("BAD_BASE", "base.parentVersion required")
    if base["parentVersion"] in ("current", "latest", "TBD", "TODO"):
        raise ValidationError("BAD_BASE", "base.parentVersion must pin an explicit activation version")

    # ---- preview
    preview = manifest["preview"]
    if not isinstance(preview, dict):
        raise ValidationError("BAD_PREVIEW", "preview must be an object")
    check_required(preview, ("isolated", "receiptSha256", "screenshotRound"), "preview", code="BAD_PREVIEW")
    if preview["isolated"] is not True:
        raise ValidationError("PREVIEW_NOT_ISOLATED", "preview.isolated must be true")
    if not is_sha256(preview["receiptSha256"]):
        raise ValidationError("BAD_PREVIEW", "preview.receiptSha256 must be 64-hex")
    if not isinstance(preview["screenshotRound"], int) or preview["screenshotRound"] < 1:
        raise ValidationError("BAD_PREVIEW", "preview.screenshotRound must be int >= 1")
    if preview.get("baseUrlClass") is not None and preview["baseUrlClass"] not in (
        "loopback",
        "isolated-preview",
        "local",
    ):
        raise ValidationError("PREVIEW_NOT_ISOLATED", "preview.baseUrlClass must be loopback/isolated-preview/local")

    # ---- test binding
    tb = manifest["testBinding"]
    if not isinstance(tb, dict):
        raise ValidationError("BAD_TEST_BINDING", "testBinding must be an object")
    check_required(tb, ("gitCommit", "gitTree", "testResultSha256"), "testBinding", code="BAD_TEST_BINDING")
    if not is_commit40(tb["gitCommit"]):
        raise ValidationError("BAD_TEST_BINDING", "testBinding.gitCommit must be full 40-hex")
    if not is_commit40(tb["gitTree"]):
        raise ValidationError("BAD_TEST_BINDING", "testBinding.gitTree must be full 40-hex")
    if not is_sha256(tb["testResultSha256"]):
        raise ValidationError("BAD_TEST_BINDING", "testBinding.testResultSha256 must be 64-hex")

    # ---- status / limitations
    if manifest["status"] not in MANIFEST_STATUSES:
        raise ValidationError("BAD_STATUS", f"invalid manifest status {manifest['status']!r}")
    if not isinstance(manifest["limitations"], list):
        raise ValidationError("BAD_MANIFEST", "limitations must be a list")
    if manifest["status"] == "blocked" and not manifest["limitations"]:
        raise ValidationError("BLOCKED_REQUIRES_LIMITATION", "blocked manifest must state limitations")
    if manifest["status"] in ("merged", "published"):
        if gate["required"] and gate["decision"] not in ("APPROVED", "CONFIRMED_CONDITIONAL"):
            raise ValidationError("MANUAL_GATE_PENDING", "merged/published requires a decided manual gate")
        if manifest["status"] == "published":
            pub = manifest.get("publication")
            if not isinstance(pub, dict):
                raise ValidationError("PUBLISH_WITHOUT_READBACK", "published manifest requires publication block")
            if not is_sha256(pub.get("publicationReceiptSha256")):
                raise ValidationError("PUBLISH_WITHOUT_READBACK", "publicationReceiptSha256 missing")
            dual = pub.get("dualDomainReadback")
            if isinstance(dual, dict):
                if len(dual) < 2 or not all(bool(v) for v in dual.values()):
                    raise ValidationError("PUBLISH_WITHOUT_READBACK", "dualDomainReadback incomplete")
            elif dual is not True:
                raise ValidationError("PUBLISH_WITHOUT_READBACK", "dualDomainReadback not true")

    # ---- resultSha256 self-consistency
    if manifest.get("resultSha256") is not None:
        if not is_sha256(manifest["resultSha256"]):
            raise ValidationError("BAD_SHA256_FIELD", "resultSha256 must be 64-hex")
        body = {k: v for k, v in manifest.items() if k != "resultSha256"}
        expected = canonical_sha256(body)
        if expected != manifest["resultSha256"]:
            raise ValidationError(
                "RESULT_SHA_MISMATCH",
                "resultSha256 does not match canonical digest of the manifest body",
                {"expected": expected, "got": manifest["resultSha256"]},
            )

    return {
        "ok": True,
        "batchId": batch_id,
        "identityCount": len(identities),
        "bundleYears": sorted(b["year"] for b in bundles),
        "identityKeys": [
            {"batchId": batch_id, "year": k[0], "level": k[1], "featureId": k[2]} for k in seen
        ],
    }


def dedupe_report(manifest: dict) -> dict:
    """Read-only duplicate analysis: never modifies the manifest."""
    if not isinstance(manifest, dict) or not isinstance(manifest.get("bundles"), list):
        raise ValidationError("BAD_MANIFEST", "manifest with bundles list required")
    seen = {}
    duplicates = []
    for bi, bundle in enumerate(manifest["bundles"]):
        if not isinstance(bundle, dict):
            continue
        for ii, item in enumerate(bundle.get("items") or []):
            if not isinstance(item, dict) or not all(k in item for k in ("year", "level", "featureId")):
                continue
            key = (item["year"], item["level"], item["featureId"])
            if key in seen:
                pbi, pii, pitem = seen[key]
                same_intent = (
                    pitem.get("ruleId") == item.get("ruleId")
                    and pitem.get("sourceIssueId") == item.get("sourceIssueId")
                )
                duplicates.append(
                    {
                        "identity": {"year": key[0], "level": key[1], "featureId": key[2]},
                        "first": {"bundle": pbi, "item": pii},
                        "duplicate": {"bundle": bi, "item": ii},
                        "classification": "DUPLICATE_REPAIR" if same_intent else "CONFLICTING_REPAIR",
                    }
                )
            else:
                seen[key] = (bi, ii, item)
    return {
        "duplicates": duplicates,
        "clean": not duplicates,
        "uniqueIdentityCount": len(seen),
    }


def check_against_history(manifest: dict, history: list) -> dict:
    """Compare a manifest against prior batches (SOP 4.2 level 2).

    ``history`` is a list of records with at least:
    ``{batchId, year, level, featureId, ruleSha256, sourceIssueId,
    patchParentVersion, afterSha256, alreadyAppliedRef}``.
    - same identity + same intent -> DUPLICATE_REPAIR, skipped with
      ``already_applied_ref`` (no error, unless a duplicate already ends as
      no-op? it simply returns duplicate list and clean=True).
    - same identity + different intent -> CONFLICTING_REPAIR, raises.
    - same identity already merged/published with a different parent/after ->
      CONFLICTING_REPAIR, raises.
    """
    if not isinstance(history, (list, tuple)):
        raise ValidationError("BAD_HISTORY", "history must be a list")
    hist_by_key = {}
    for h in history:
        if not isinstance(h, dict):
            raise ValidationError("BAD_HISTORY", "history entries must be objects")
        key = (h.get("year"), h.get("level"), h.get("featureId"))
        hist_by_key.setdefault(key, []).append(h)

    duplicates = []
    conflicts = []
    for bi, ii, bundle, item in _all_identities(manifest):
        key = _identity_key(item)
        for h in hist_by_key.get(key, []):
            h_rule = h.get("ruleSha256") or h.get("ruleId")
            same_rule = h_rule is not None and h_rule == item["ruleId"]
            same_issue = h.get("sourceIssueId") == item["sourceIssueId"]
            same_after = h.get("afterSha256") is None or h.get("afterSha256") == bundle["afterSha256"]
            same_parent = (
                h.get("patchParentVersion") is None
                or h.get("patchParentVersion") == item["patchParentVersion"]
            )
            if same_rule and same_issue and same_after and same_parent:
                duplicates.append(
                    {
                        "classification": "DUPLICATE_REPAIR",
                        "batchId": manifest["batchId"],
                        "identity": {"year": key[0], "level": key[1], "featureId": key[2]},
                        "already_applied_ref": h.get("alreadyAppliedRef") or h.get("batchId"),
                        "history_batch": h.get("batchId"),
                        "skipped": True,
                    }
                )
            else:
                conflicts.append(
                    {
                        "classification": "CONFLICTING_REPAIR",
                        "batchId": manifest["batchId"],
                        "identity": {"year": key[0], "level": key[1], "featureId": key[2]},
                        "history_batch": h.get("batchId"),
                        "bundle": bi,
                        "item": ii,
                    }
                )
    if conflicts:
        raise ValidationError(
            "CONFLICTING_REPAIR",
            f"{len(conflicts)} repair(s) conflict with historical batches; batch rejected",
            {"conflicts": conflicts, "duplicates": duplicates},
        )
    return {
        "clean": True,
        "duplicates": duplicates,
        "skippedCount": len(duplicates),
        "already_applied_refs": sorted({d["already_applied_ref"] for d in duplicates}),
    }
