"""Command line demo for the candidate review-registration tool.

Usage (candidate root must be the ONLY writable target; use ``run_cli.py`` as
the bootstrap so ``python -I -B`` works without PYTHONPATH):

  python -I -B run_cli.py demo --root <candidate-evidence-root>
  python -I -B run_cli.py verify --root <existing-evidence-root>
  python -I -B run_cli.py verify --root <existing-evidence-root> \\
      --manifest <sealed-manifest.json> --manifest-sha256 <pinned-sha256>

``demo`` builds a synthetic issue lifecycle (register screenshot, source pin,
issue, duplicate round, before/after verification, independent review, merge,
publish + close) inside the supplied root and seals an inventory.  ``verify``
without ``--manifest`` is the unsealed internal scan; with ``--manifest`` it
is the strict sealed verification.  No network calls; no production path.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .issue_board import compute_dedupe_key
from .manifest_validator import (
    check_against_history,
    dedupe_report,
    validate_manifest,
)
from .system import CandidateSystem
from .util import ValidationError, canonical_sha256, now_iso, sha256_bytes


def _sample_png_bytes(tag: str) -> bytes:
    # Minimal synthetic payload standing in for a screenshot file; the tool
    # only hashes/registers bytes, it never decodes images.
    return b"\x89PNG\r\n\x1a\n" + tag.encode("utf-8") + b"\x00" * 32


def run_demo(root: Path, verbose: bool = True):
    sys_ = CandidateSystem(root)
    events = []
    today = now_iso()[:10].replace("-", "")
    ISS = f"ISS-{today}-001"
    ISS_DUP = f"ISS-{today}-002"
    RCPT_ID = f"RCPT-demo-{today}-001"
    BATCH_ID = f"batch-{today}-001"
    CREATED_AT = now_iso()

    def log(msg):
        events.append(msg)
        if verbose:
            print(msg)

    # 1. screenshots (round 1 and round 2 bytes)
    shot1 = _sample_png_bytes("round1-actual")
    shot2 = _sample_png_bytes("round2-fixed")
    s1 = sys_.screenshots.register(
        issue_id=ISS,
        round_=1,
        source_file=_write_temp_source(root, "r1.png", shot1),
        page_route="/year/1998",
        viewport="desktop",
        locale="zh-CN",
        timezone="Asia/Shanghai",
        locator="#feature-row-420000",
        expected_match="name=示例县",
        actual_observed="name=空",
        console_errors=[],
        network_errors=[],
    )
    log(f"screenshot r1 registered: {s1['screenshot_id']} sha={s1['screenshot_sha256'][:12]}")

    # 2. source pins: two genuinely independent sources (different sha256 and
    #    different same_source_group), as required for a SEV-2 PASS review.
    pin = sys_.pins.register(
        source_id="SRC-demo-1998-county",
        path_logical="source://demo/1998/county.gpkg",
        sha256=sha256_bytes(b"demo-source-bytes-1998"),
        bytes_=len(b"demo-source-bytes-1998"),
        version="1998-ed1",
        layer="county",
        fields=["code", "name"],
        crs="EPSG:4326",
        same_source_group="grp-demo-1998",
        license="internal-demo",
        applicability="demo",
    )
    log(f"source pin registered: {pin['source_id']} status={pin['status']}")
    pin2 = sys_.pins.register(
        source_id="SRC-demo-1998-roster",
        path_logical="source://demo/1998/county-roster.csv",
        sha256=sha256_bytes(b"demo-roster-bytes-1998"),
        bytes_=len(b"demo-roster-bytes-1998"),
        version="1998-roster-ed1",
        layer="county_roster",
        fields=["code", "name"],
        crs="EPSG:4326",
        same_source_group="grp-demo-roster-1998",
        license="internal-demo",
        applicability="demo",
    )
    log(f"source pin registered: {pin2['source_id']} status={pin2['status']}")
    demo_pin_ids = [pin["source_id"], pin2["source_id"]]

    # 3. issue
    target = {"year": 1998, "level": "county", "feature_id": "420000", "entity_id": "entity-demo-001"}
    dk = compute_dedupe_key(
        page_route="/year/1998",
        viewport="desktop",
        locator="#feature-row-420000",
        target=target,
        symptom="county name blank in public table",
        severity="SEV-2",
    )
    issue = sys_.issues.create_issue(
        issue_id=ISS,
        reporter_role="qa-slot",
        round_=1,
        page_route="/year/1998",
        viewport="desktop",
        locale="zh-CN",
        timezone="Asia/Shanghai",
        locator="#feature-row-420000",
        expected_match="name=示例县",
        actual_observed="name=空",
        symptom="county name blank in public table",
        dom_text_diff="name cell empty",
        console_errors=[],
        network_errors=[],
        severity_initial="SEV-2",
        evidence_class="source_attribute_error",
        evidence_strength="E3_cross_source_or_official_chain",
        target=target,
        modification_class="internal_attribute",
        source_pin_ids=list(demo_pin_ids),
        screenshot_sha256=s1["screenshot_sha256"],
        screenshot_bytes=s1["screenshot_bytes"],
        screenshot_path_logical=s1["path_logical"],
    )
    log(f"issue created: {issue['issue_id']} status={issue['status']} dedupe={dk[:12]}")

    # 4. round 2 after fix
    issue = sys_.issues.append_round(
        issue_id=ISS,
        round_=2,
        actual_observed="name=示例县",
        screenshot_sha256=sha256_bytes(shot2),
        screenshot_bytes=len(shot2),
        screenshot_path_logical=f"evidence/screenshots/{ISS}/round-0002/r2.png",
        evidence_strength="E4_independent_reverification",
    )
    s2 = sys_.screenshots.register(
        issue_id=ISS,
        round_=2,
        source_file=_write_temp_source(root, "r2.png", shot2),
        page_route="/year/1998",
        viewport="desktop",
    )
    log(f"round 2 recorded; issue round={issue['round']} screenshot={s2['screenshot_id']}")

    # 4b. same phenomenon re-reported => duplicate, no second data task
    dup = sys_.issues.create_issue(
        issue_id=ISS_DUP,
        reporter_role="qa-slot",
        round_=1,
        page_route="/year/1998",
        viewport="desktop",
        locale="zh-CN",
        timezone="Asia/Shanghai",
        locator="#feature-row-420000",
        expected_match="name=示例县",
        actual_observed="name=空",
        symptom="county name blank in public table",
        severity_initial="SEV-2",
        evidence_class="source_attribute_error",
        evidence_strength="E3_cross_source_or_official_chain",
        target=target,
        modification_class="internal_attribute",
        source_pin_ids=list(demo_pin_ids),
    )
    log(
        f"duplicate issue registered: {dup['issue_id']} is_duplicate={dup['is_duplicate']} "
        f"duplicate_of={dup['duplicate_of']} status={dup['status']}"
    )

    # 5. candidate (pins must be usable) -> local_verified
    issue = sys_.issues.transition(issue_id=ISS, round_=2, to_status="candidate", reason="triage complete")
    log(f"status -> {issue['status']}")

    before = {
        "geometry": sha256_bytes(b"geom-before"),
        "attributes": sha256_bytes(b"attr-before"),
        "parent": sha256_bytes(b"parent-before"),
        "source": sha256_bytes(b"source-before"),
    }
    after = {
        "geometry": sha256_bytes(b"geom-before"),
        "attributes": sha256_bytes(b"attr-after"),
        "parent": sha256_bytes(b"parent-before"),
        "source": sha256_bytes(b"source-before"),
    }
    nt_before = sha256_bytes(b"nontarget-all")
    nt_after = sha256_bytes(b"nontarget-all")
    issue = sys_.issues.record_verification(
        issue_id=ISS,
        round_=2,
        before=before,
        after=after,
        nontarget={
            "before": nt_before,
            "after": nt_after,
            "checks": {
                "nonselectedUnchanged": True,
                "outerBoundaryUnchanged": True,
                "maritimeUnchanged": True,
                "publicFieldsUnchanged": True,
            },
        },
        actor_slot="slot-candidate",
        note="attribute-only fix",
    )
    log(f"verification recorded before={issue['before_sha'][:12]} after={issue['after_sha'][:12]}")
    issue = sys_.issues.transition(issue_id=ISS, round_=2, to_status="local_verified", reason="check passed")
    log(f"status -> {issue['status']}")

    # 6. independent review (different workstation/slot)
    review = sys_.issues.record_independent_review(
        issue_id=ISS,
        round_=2,
        review_id="IRV-demo-001",
        reviewer_role="independent-reviewer",
        reviewer_workstation="WS-independent",
        reviewer_slot="slot-independent",
        verdict="PASS",
        evidence_strength="E4_independent_reverification",
        independent_groups_count=2,
        same_source_crosscheck=False,
        source_pin_ids=list(demo_pin_ids),
        before_after_refs={
            "before_sha": issue["before_sha"],
            "after_sha": issue["after_sha"],
            "nontarget_sha": issue["nontarget_sha"],
        },
        non_target_protection={
            "nonselectedUnchanged": True,
            "outerBoundaryUnchanged": True,
            "maritimeUnchanged": True,
            "publicFieldsUnchanged": True,
        },
        decision="PASS",
        failures=[],
        input_manifest_sha256=canonical_sha256({"issue": issue["issue_id"], "round": 2}),
    )
    log(f"independent review PASS recorded: {review['review']['reviewId']}")
    issue = sys_.issues.transition(
        issue_id=ISS, round_=2, to_status="independent_pass", reason="review passed"
    )
    log(f"status -> {issue['status']}")

    # 7. merge + publication + close (with approved manual gate for SEV-2 close)
    merge_commit = "a" * 40
    issue = sys_.issues.transition(
        issue_id=ISS,
        round_=2,
        to_status="merged",
        merge_commit=merge_commit,
        reason="candidate merged in isolated repo",
    )
    log(f"status -> {issue['status']} merge_commit={issue['merge_commit'][:12]}")
    sys_.issues.record_manual_gate(
        issue_id=ISS,
        round_=2,
        gate_id="GATE-demo-001",
        reason="SEV-2 closure sign-off",
        evidence={"review": "IRV-demo-001"},
        role="human-coordinator",
        allowed_next=["published", "closed"],
        forbidden_claim="no production write performed by this candidate tool",
        decision="APPROVED",
        decided_by="coordinator-demo",
        valid_scope=f"issue:{ISS}",
    )
    pub_receipt = "b" * 64
    issue = sys_.issues.transition(
        issue_id=ISS,
        round_=2,
        to_status="published",
        publication_receipt_sha256=pub_receipt,
        dual_domain_readback={"primary": True, "mirror": True},
        version_sha256="c" * 64,
        generation=2,
        reason="synthetic publication receipt (demo only; not real production)",
    )
    log(f"status -> {issue['status']}")
    issue = sys_.issues.transition(issue_id=ISS, round_=2, to_status="closed", reason="reverified and closed")
    log(f"status -> {issue['status']}")

    # 9. batch manifest validation (valid -> duplicate identity -> conflicting history)
    manifest = build_demo_manifest(dk, batch_id=BATCH_ID, issue_id=ISS, created_at=CREATED_AT)
    summary = validate_manifest(manifest)
    log(f"manifest valid: {summary['batchId']} identities={summary['identityCount']}")
    dup_report = dedupe_report(manifest)
    log(f"dedupe_report clean={dup_report['clean']}")
    hist = check_against_history(manifest, [])
    log(f"history check clean={hist['clean']} skipped={hist['skippedCount']}")

    # 10. ledger receipt + inventory
    rec = sys_.register_receipt(
        receipt_type="receipt",
        receipt_id=RCPT_ID,
        issue_id=ISS,
        round_=2,
        payload={
            "schema": "ctamap.sop-system-candidate.demo-receipt.v1",
            "status": "candidate-demo",
            "notMainline": True,
            "notProduction": True,
            "note": "demo receipt; synthetic values only",
        },
        file_logical=f"receipts/{RCPT_ID}.json",
    )
    log(f"ledger receipt recorded: {rec['receipt_id']} payload_sha={rec['payload_sha256'][:12]}")
    inv = sys_.seal_inventory()
    log(
        f"sealed inventory written: manifest={inv['manifest_path']} "
        f"manifest_sha={inv['manifest_sha256'][:12]} aggregate={inv['sha256sums_sha256'][:12]}"
    )
    health = sys_.verify_all(manifest_path=inv["manifest_path"], expected_manifest_sha256=inv["manifest_sha256"])
    if not health["ok"]:
        raise ValidationError("DEMO_SEAL_VERIFY_FAILED", "sealed verify failed after demo seal", health["errors"])
    log(
        f"verify_all sealed ok={health['ok']} issues={len(health['internal']['issues'])} "
        f"manifest_pinned={health['manifest_pinned']}"
    )

    return {
        "events": events,
        "health": health,
        "manifest_summary": summary,
        "inventory": inv,
        "seal": {
            "manifest_path": inv["manifest_path"],
            "manifest_sha256": inv["manifest_sha256"],
            "sha256sums_path": inv["sha256sums_path"],
            "sha256sums_sha256": inv["sha256sums_sha256"],
        },
    }


def _write_temp_source(root: Path, name: str, data: bytes) -> Path:
    # Demo input files are staged inside the candidate root's tmp/ folder,
    # removed by caller if desired; never outside the candidate root.
    tmp = root / "tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    p = tmp / name
    if not p.exists():
        p.write_bytes(data)
    return p


def build_demo_manifest(
    dedupe_key: str,
    *,
    batch_id: str | None = None,
    issue_id: str | None = None,
    created_at: str | None = None,
    duplicate_identity: bool = False,
) -> dict:
    """Construct a schema-valid demo batch manifest (synthetic digests only)."""
    today = now_iso()[:10].replace("-", "")
    if batch_id is None:
        batch_id = f"batch-{today}-001"
    if issue_id is None:
        issue_id = f"ISS-{today}-001"
    if created_at is None:
        created_at = now_iso()
    items = [
        {
            "year": 1998,
            "level": "county",
            "featureId": "420000",
            "entityId": "entity-demo-001",
            "ruleId": "RULE-demo-name-fix",
            "sourceIssueId": issue_id,
            "patchParentVersion": "act-0001",
            "modificationClass": "internal_attribute",
            "batchId": batch_id,
        }
    ]
    if duplicate_identity:
        items.append(dict(items[0]))
    manifest = {
        "schema": "ctamap.repair-batch.manifest.v1",
        "batchId": batch_id,
        "issueIds": [issue_id],
        "createdAt": created_at,
        "authorSlot": "slot-candidate",
        "scope": {"years": [1998], "levels": ["county"], "provinces": ["420000"]},
        "modificationClass": "internal_attribute",
        "entityIds": ["entity-demo-001"],
        "lineageSha256": "d" * 64,
        "closureSha256": "e" * 64,
        "sourcePins": [
            {
                "sourceId": "SRC-demo-1998-county",
                "sha256": sha256_bytes(b"demo-source-bytes-1998"),
                "bytes": len(b"demo-source-bytes-1998"),
            }
        ],
        "rules": [
            {
                "ruleId": "RULE-demo-name-fix",
                "sha256": "f" * 60 + "0000",
                "scriptSha256": "1" * 64,
                "toolVersion": "demo-0.1",
            }
        ],
        "bundles": [
            {
                "year": 1998,
                "bundleSha256": "2" * 64,
                "beforeSha256": "3" * 64,
                "afterSha256": "4" * 64,
                "items": items,
            }
        ],
        "dedupe": {
            "dedupeKeys": [dedupe_key],
            "duplicateOfIssue": None,
            "alreadyAppliedRef": None,
            "conflictPolicy": "reject",
        },
        "nonTargetProtection": {
            "closureVerified": True,
            "nonselectedUnchanged": True,
            "outerBoundaryUnchanged": True,
            "maritimeUnchanged": True,
            "publicFieldsUnchanged": True,
        },
        "base": {
            "baseVersion": "v-demo-base",
            "rootIndexSha256": "5" * 64,
            "manifestSha256": "6" * 64,
            "parentVersion": "act-0001",
        },
        "preview": {
            "isolated": True,
            "receiptSha256": "7" * 64,
            "screenshotRound": 2,
            "baseUrlClass": "loopback",
        },
        "testBinding": {
            "gitCommit": "8" * 40,
            "gitTree": "9" * 40,
            "testResultSha256": "a" * 64,
        },
        "status": "candidate",
        "limitations": [],
        "manualGate": {"required": False, "gateId": None, "decision": None},
    }
    manifest["resultSha256"] = canonical_sha256(manifest)
    return manifest


def main(argv=None):
    parser = argparse.ArgumentParser(description="CTAmap SOP local review-registration tool (local evidence only)")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_demo = sub.add_parser("demo", help="run the synthetic end-to-end demo in a candidate root")
    p_demo.add_argument("--root", required=True, help="candidate evidence root (must be a safe candidate dir)")
    p_verify = sub.add_parser("verify", help="verify chains/files in an existing candidate root")
    p_verify.add_argument("--root", required=True)
    p_verify.add_argument(
        "--manifest",
        default=None,
        help="sealed sha256-manifest.json path; enables strict sealed verification",
    )
    p_verify.add_argument(
        "--manifest-sha256",
        default=None,
        help="out-of-band pinned sha256 of the sealed manifest file",
    )
    args = parser.parse_args(argv)

    try:
        if args.cmd == "demo":
            out = run_demo(Path(args.root), verbose=True)
            print(
                json.dumps(
                    {
                        "seal": out["seal"],
                        "ok": out["health"]["ok"],
                        "seal_status": out["health"]["seal_status"],
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            sys_ = CandidateSystem(Path(args.root))
            if args.manifest is not None:
                result = sys_.verify_sealed(
                    args.manifest, expected_manifest_sha256=args.manifest_sha256
                )
            else:
                if args.manifest_sha256 is not None:
                    raise ValidationError(
                        "MANIFEST_OPTION_REQUIRED", "--manifest-sha256 requires --manifest"
                    )
                result = sys_.verify_all()
            print(json.dumps(result, ensure_ascii=False, indent=2))
            if not result.get("ok", False):
                return 2
    except ValidationError as exc:
        print(f"FAIL-CLOSED {exc.code}: {exc.message}", file=sys.stderr)
        if exc.details:
            print(json.dumps(exc.details, ensure_ascii=False, default=str, indent=2), file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"ERROR {type(exc).__name__}: {exc}", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
