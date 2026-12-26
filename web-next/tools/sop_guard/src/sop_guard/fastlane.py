"""SOP v5 fast-lane helpers for the CTAmap 234 year x level review slots.

This module is deliberately standard-library only and read-only with respect
to source GPKG geometry.  It consumes the existing 234-slot review ledger and
the atlas P0 receipt/registers, then produces:

* scan-234.jsonl records (one per year x level slot)
* a fail-closed, de-duplicated priority queue (priority-queue.jsonl)
* slot template status (``complete`` is NOT ``accepted``)
* append-only batch/delta manifests with a hash chain
* deterministic Lane A 5% sampling and Lane B/C acceptance gates

No geometry blob, GPKG, production table, cloud target or Git reference is
read or written by this module.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
from pathlib import Path

from .jsonl_store import ChainedJsonl
from .util import (
    GENESIS,
    ValidationError,
    canonical_json,
    canonical_sha256,
    check_writable_root,
    ensure_dir,
    now_iso,
    sha256_bytes,
    write_new_file,
    read_json_file,
)

YEAR_MIN = 1949
YEAR_MAX = 2026
LEVELS = ("province", "prefecture", "county")
LEVEL_RANK = {"province": 1, "prefecture": 2, "county": 3}
EXPECTED_SLOTS = 234
LANES = ("A", "B", "C")
LANE_RANK = {"A": 0, "B": 1, "C": 2}
PRIORITY_BANDS = ("P0", "P1", "P2", "P3")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
BATCH_ID_RE = re.compile(r"^batch-[0-9]{8}-[0-9]{3,}$")
SLOT_KEY_RE = re.compile(r"^ylslot:[0-9]{4}:(province|prefecture|county)$")

SCAN_SCHEMA = "ctamap.sop-v5-fastlane.scan-record.v1"
QUEUE_SCHEMA = "ctamap.sop-v5-fastlane.priority-queue-item.v1"
TEMPLATE_SCHEMA = "ctamap.sop-v5-fastlane.slot-template-state.v1"
DELTA_SCHEMA = "ctamap.sop-v5-fastlane.delta-manifest.v1"
BATCH_SCHEMA = "ctamap.sop-v5-fastlane.batch-manifest.v1"
CHAIN_ENTRY_SCHEMA = "ctamap.sop-v5-fastlane.batch-chain-entry.v1"
LANE_B_ACCEPT_SCHEMA = "ctamap.sop-v5-fastlane.lane-b-batch-acceptance.v1"
VERIFICATION_SCOPE = "delta+chain"
LANE_A_FRACTION = 0.05

SCAN_REQUIRED_FIELDS = (
    "year",
    "level",
    "slot_key",
    "feature_id",
    "source_fid",
    "admin_code",
    "entity_id",
    "crs",
    "layer_sha",
    "geometry_sha",
    "attribute_sha",
    "empty_geometry",
    "topology",
    "parent_child",
    "adjacency",
    "screenshot_refs",
    "issues",
    "revision_root",
    "independent_verdict",
    "publication_status",
    "gap_state",
    "lane",
    "priority_band",
    "score",
    "source_pin_ids",
    "template_status",
    "acceptance_status",
)

LANE_C_SIGNALS = (
    "cross_province",
    "national_border",
    "maritime",
    "identity_uncertain",
    "research_inferred",
)


def _is_sha256(value) -> bool:
    return isinstance(value, str) and bool(HEX64_RE.match(value))


def _as_dict(value):
    return value if isinstance(value, dict) else {}


def _as_list(value):
    return value if isinstance(value, list) else []


def _digest_json(obj) -> str:
    return canonical_sha256(obj)


def _write_json_exclusive(root: Path, rel: str, obj) -> tuple[Path, str]:
    data = (json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    p = write_new_file(root, rel, data)
    return p, sha256_bytes(data)


def _write_jsonl_exclusive(root: Path, rel: str, records) -> tuple[Path, str]:
    data = "".join(canonical_json(r) + "\n" for r in records).encode("utf-8")
    p = write_new_file(root, rel, data)
    return p, sha256_bytes(data)


# --------------------------------------------------------------------------
# Input readers (no GPKG geometry access)
# --------------------------------------------------------------------------

def load_slot_ledger(ledger_leaf) -> dict:
    """Load and fail-closed verify the existing 234-slot review ledger."""
    leaf = Path(ledger_leaf).resolve()
    base_path = leaf / "ledger" / "slot-ledger.jsonl"
    updates_path = leaf / "ledger" / "slot-updates.jsonl"
    register_path = leaf / "evidence" / "screenshot-register.jsonl"
    if not base_path.is_file():
        raise ValidationError("LEDGER_MISSING", f"slot ledger not found: {base_path}")

    base_envs = ChainedJsonl(base_path).verify()
    if len(base_envs) != EXPECTED_SLOTS:
        raise ValidationError(
            "LEDGER_BASE_SLOT_COUNT",
            f"expected {EXPECTED_SLOTS} base slots, found {len(base_envs)}",
        )
    slots = {}
    ordered_keys = []
    for env in base_envs:
        rec = env.get("payload")
        if not isinstance(rec, dict):
            raise ValidationError("LEDGER_BAD_SLOT", f"seq {env.get('seq')} payload is not an object")
        sk = rec.get("slot_key")
        if not isinstance(sk, str) or not SLOT_KEY_RE.match(sk):
            raise ValidationError("LEDGER_BAD_SLOT_KEY", f"invalid slot_key: {sk!r}")
        if sk in slots:
            raise ValidationError("LEDGER_DUPLICATE_SLOT", sk)
        if rec.get("slot_order") != env.get("seq"):
            raise ValidationError("LEDGER_ORDER_MISMATCH", f"{sk} slot_order!=seq")
        slots[sk] = rec
        ordered_keys.append(sk)

    expected = [
        f"ylslot:{year}:{level}"
        for year in range(YEAR_MIN, YEAR_MAX + 1)
        for level in ("province", "prefecture", "county")
    ]
    if ordered_keys != expected:
        raise ValidationError(
            "LEDGER_GRID_MISMATCH",
            "slot grid/order does not match 1949-2026 x province/prefecture/county",
        )

    update_envs = ChainedJsonl(updates_path).verify() if updates_path.exists() else []
    for env in update_envs:
        up = env.get("payload")
        if not isinstance(up, dict) or up.get("schema") != "ctamap.review-slot-ledger.slot-update.v1":
            raise ValidationError("LEDGER_UPDATE_SCHEMA", f"update seq {env.get('seq')}")
        sk = up.get("slot_key")
        if sk not in slots:
            raise ValidationError("LEDGER_UPDATE_UNKNOWN_SLOT", str(sk))
        base_rec = slots[sk]
        if up.get("base_record_sha256") != canonical_sha256(base_rec):
            raise ValidationError("LEDGER_UPDATE_BASE_MISMATCH", str(sk))
        updated = up.get("updated_slot")
        if not isinstance(updated, dict) or updated.get("slot_key") != sk:
            raise ValidationError("LEDGER_UPDATE_SLOT_KEY", str(sk))
        slots[sk] = updated

    register_payloads = []
    if register_path.exists():
        for env in ChainedJsonl(register_path).verify():
            payload = env.get("payload")
            if isinstance(payload, dict):
                register_payloads.append(payload)

    return {
        "leaf": str(leaf),
        "slots": [slots[k] for k in expected],
        "slots_by_key": slots,
        "register_payloads": register_payloads,
        "base_head_sha256": base_envs[-1]["sha256"] if base_envs else GENESIS,
        "updates_head_sha256": update_envs[-1]["sha256"] if update_envs else GENESIS,
        "updates_count": len(update_envs),
        "base_path": str(base_path),
        "base_file_sha256": sha256_bytes(base_path.read_bytes()),
        "updates_file_sha256": (
            sha256_bytes(updates_path.read_bytes()) if updates_path.exists() else None
        ),
        "register_file_sha256": (
            sha256_bytes(register_path.read_bytes()) if register_path.exists() else None
        ),
    }


def _load_json_if_exists(path: Path):
    if path.is_file():
        return read_json_file(path)
    return None


def _issue_slot_scope(issue: dict):
    year = issue.get("year")
    level = issue.get("level")
    if year not in range(YEAR_MIN, YEAR_MAX + 1):
        return []
    if level == "all":
        return [(year, lv) for lv in LEVELS]
    if level in LEVELS:
        return [(year, level)]
    return []


def load_atlas_context(atlas_leaf) -> dict:
    """Load the atlas P0 receipt/registers without touching GPKG geometry."""
    if atlas_leaf is None or str(atlas_leaf).strip() == "":
        return {
            "leaf": None,
            "present": False,
            "batch_id": None,
            "receipt_sha256": None,
            "status": None,
            "issues_by_slot": {},
            "atlas_issues": [],
            "screenshot_ids_by_slot": {},
            "source_pins_by_slot": {},
        }
    leaf = Path(atlas_leaf).resolve()
    if not leaf.is_dir():
        raise ValidationError("ATLAS_LEAF_MISSING", f"atlas leaf not found: {leaf}")
    receipt_path = leaf / "batch-receipt.json"
    receipt = _load_json_if_exists(receipt_path)
    if receipt is not None:
        if not isinstance(receipt, dict):
            raise ValidationError("ATLAS_RECEIPT_BAD", "batch-receipt.json is not an object")
        status = receipt.get("status")
        if status != "complete":
            raise ValidationError(
                "ATLAS_RECEIPT_INCOMPLETE", f"atlas P0 receipt status is not complete: {status!r}"
            )
    receipt_sha = sha256_bytes(receipt_path.read_bytes()) if receipt_path.is_file() else None

    issue_board = _load_json_if_exists(leaf / "registers" / "issue-board.json") or {}
    issues = _as_list(issue_board.get("issues"))
    issues_by_slot = {}
    for issue in issues:
        if not isinstance(issue, dict):
            continue
        for year, level in _issue_slot_scope(issue):
            issues_by_slot.setdefault(f"ylslot:{year}:{level}", []).append(issue)

    shot_reg = _load_json_if_exists(leaf / "registers" / "screenshot-register.json") or {}
    shot_ids_by_slot = {}
    for shot in _as_list(shot_reg.get("screenshots")):
        if not isinstance(shot, dict):
            continue
        sk = f"ylslot:{shot.get('year')}:{shot.get('level')}"
        sid = shot.get("screenshot_id")
        marker = str(shot.get("provenance_class") or shot.get("origin") or shot.get("kind") or "").lower()
        if shot.get("synthetic") is True or shot.get("counts_as_real_coverage") is False:
            continue
        if "synthetic" in marker or "mockup" in marker:
            continue
        if sid and SLOT_KEY_RE.match(sk):
            shot_ids_by_slot.setdefault(sk, []).append(sid)

    pin_reg = _load_json_if_exists(leaf / "registers" / "source-pin-register.json") or {}
    pins_by_slot = {}
    layers = _as_dict(pin_reg.get("layers"))
    for year_key, level_map in layers.items():
        if not isinstance(level_map, dict):
            continue
        for level, info in level_map.items():
            if level not in LEVELS or not isinstance(info, dict):
                continue
            sha = info.get("source_gpkg_sha256")
            if _is_sha256(sha):
                sk = f"ylslot:{year_key}:{level}"
                pin_id = f"atlas-r1-T{year_key}-{level}-{sha[:12]}"
                pins_by_slot.setdefault(sk, []).append(
                    {
                        "pin_id": pin_id,
                        "path": info.get("gpkg_path") or info.get("gpkg") or pin_reg.get("leaf"),
                        "sha256": sha,
                        "feature_count": info.get("feature_count"),
                        "srs_id": info.get("srs_id"),
                        "source": "atlas_source_pin_register",
                    }
                )

    return {
        "leaf": str(leaf),
        "present": True,
        "batch_id": receipt.get("batch_id") if isinstance(receipt, dict) else None,
        "receipt_sha256": receipt_sha,
        "status": receipt.get("status") if isinstance(receipt, dict) else None,
        "issue_board_id": issue_board.get("board_id"),
        "issues_by_slot": issues_by_slot,
        "atlas_issues": [i for i in issues if isinstance(i, dict)],
        "screenshot_ids_by_slot": shot_ids_by_slot,
        "source_pins_by_slot": pins_by_slot,
    }


# --------------------------------------------------------------------------
# Screenshot, scoring and lane rules
# --------------------------------------------------------------------------

def _real_register_entries(register_payloads) -> dict:
    by_slot = {}
    for payload in register_payloads:
        if not isinstance(payload, dict):
            continue
        sk = payload.get("slot_key")
        if not isinstance(sk, str):
            year, level = payload.get("year"), payload.get("level")
            if isinstance(year, int) and level in LEVELS:
                sk = f"ylslot:{year}:{level}"
        if not isinstance(sk, str) or not SLOT_KEY_RE.match(sk):
            continue
        # Fail closed: real provenance only.  Synthetic or mockup entries are
        # retained in evidence but never counted.  Real annual-overview entries
        # carry counts_as_real_coverage=false (they are not per-level coverage)
        # but still establish overview-only evidence.
        counts_as_real = payload.get("counts_as_real_coverage") is True
        prov = str(payload.get("provenance_class") or "").lower()
        origin = str(payload.get("origin") or "").lower()
        is_synthetic = (
            "synthetic" in prov
            or "mockup" in prov
            or "synthetic" in origin
            or "mockup" in origin
            or prov in ("", "none")
        )
        is_real_prov = prov.startswith("real_")
        is_overview = "annual_overview" in prov or "overview" in prov
        if is_synthetic or not is_real_prov:
            continue
        if not (counts_as_real or is_overview):
            continue
        by_slot.setdefault(sk, []).append(payload)
    return by_slot


def derive_screenshot_state(slot_key, register_payloads, atlas_ctx=None) -> dict:
    """Derive map-level coverage strictly from real register entries."""
    entries = _real_register_entries(register_payloads).get(slot_key, [])
    per_level = []
    overview = []
    for e in entries:
        prov = str(e.get("provenance_class") or "")
        level_tag = str(e.get("level") or "")
        if prov == "real_per_level_map" and e.get("counts_as_real_coverage") is True:
            per_level.append(e)
        elif "overview" in prov or level_tag.endswith("-base"):
            overview.append(e)
        elif level_tag in LEVELS and prov.startswith("real_") and e.get("counts_as_real_coverage") is True:
            per_level.append(e)
        else:
            # Unknown real provenance is conservatively treated as overview only.
            overview.append(e)

    refs = []
    seen = set()
    for e in per_level + overview:
        sid = e.get("screenshot_id")
        if sid and sid not in seen:
            seen.add(sid)
            refs.append(sid)

    if per_level:
        coverage_status = "covered_real_per_level_map"
        gap_state = "screenshot_present_pending_review"
        coverage_class = "per_level_map"
    elif overview:
        coverage_status = "covered_real_annual_overview_province_base_only"
        gap_state = "overview_only_missing_per_level_map"
        coverage_class = "annual_overview_only"
    else:
        coverage_status = "missing"
        gap_state = "missing_real_year_level_screenshot"
        coverage_class = "none"

    return {
        "coverage_class": coverage_class,
        "coverage_status": coverage_status,
        "gap_state": gap_state,
        "per_level_count": len(per_level),
        "overview_count": len(overview),
        "screenshot_refs": refs,
        "real_entry_ids": [e.get("screenshot_id") for e in entries if e.get("screenshot_id")],
    }


def _iter_strings(value, depth=0):
    if depth > 6:
        return
    if isinstance(value, str):
        yield value.lower()
    elif isinstance(value, dict):
        for v in value.values():
            yield from _iter_strings(v, depth + 1)
    elif isinstance(value, list):
        for item in value:
            yield from _iter_strings(item, depth + 1)


def _has_token(slot, tokens) -> bool:
    haystack = " ".join(
        _iter_strings(
            {
                "issues": slot.get("issues"),
                "topology": slot.get("topology"),
                "parent_child": slot.get("parent_child"),
                "adjacency": slot.get("adjacency"),
                "admin_code": slot.get("admin_code"),
                "entity_id": slot.get("entity_id"),
            }
        )
    )
    return any(tok in haystack for tok in tokens)


def derive_lane_signals(slot, atlas_issues=None, extra_signals=None) -> dict:
    atlas_issues = atlas_issues or []
    extra_signals = _as_dict(extra_signals)
    declared = _as_dict(slot.get("fastlane_signals"))
    signal_in = {**declared, **extra_signals}

    issue_text = " ".join(_iter_strings(atlas_issues))
    slot_text = " ".join(_iter_strings({
        "issues": slot.get("issues"),
        "topology": slot.get("topology"),
        "adjacency": slot.get("adjacency"),
        "parent_child": slot.get("parent_child"),
        "source_basis": slot.get("source_basis"),
    }))

    cross_province = bool(
        signal_in.get("cross_province")
        or "cross_province" in issue_text
        or "cross_province" in slot_text
        or "跨省" in issue_text
        or "跨省" in slot_text
        or any(
            str(i.get("category") or "").startswith("cross_province")
            for i in atlas_issues
            if isinstance(i, dict)
        )
    )
    national_border = bool(
        signal_in.get("national_border")
        or _has_token(slot, ("national_border", "国界", "ten-dash", "ten_dash"))
        or any(tok in issue_text for tok in ("national_border", "国界", "ten-dash"))
    )
    maritime = bool(
        signal_in.get("maritime")
        or _has_token(slot, ("maritime", "海域", "sea_boundary"))
        or any(tok in issue_text for tok in ("maritime", "海域"))
    )
    research_inferred = bool(
        signal_in.get("research_inferred")
        or _has_token(slot, ("research_inferred", "inferred_research", "研究推断"))
        or "research_inferred" in issue_text
    )

    entity = _as_dict(slot.get("entity_id"))
    feature_id = _as_dict(slot.get("feature_id"))
    admin_code = _as_dict(slot.get("admin_code"))
    source_fid = _as_dict(slot.get("source_fid"))
    entity_status = str(entity.get("status") or "").lower()
    identity_uncertain = bool(
        signal_in.get("identity_uncertain")
        or entity_status in ("conflict", "unresolved", "ambiguous", "entity_conflict")
        or int(feature_id.get("null_count") or 0) > 0
        or int(feature_id.get("unique_count") or 0) != int(feature_id.get("count") or 0)
        or int(admin_code.get("duplicate_code_rows") or 0) > 0
        or int(admin_code.get("duplicate_code_groups") or 0) > 0
        or int(source_fid.get("unique_count") or 0) != int(source_fid.get("count") or 0)
        or _has_token(slot, ("identity_conflict", "entity_conflict", "ambiguous"))
    )

    empty_geom = _as_dict(slot.get("empty_geometry"))
    geom_sha = _as_dict(slot.get("geometry_sha"))
    topology = _as_dict(slot.get("topology"))
    topo_checks = _as_dict(topology.get("checks"))
    parent_child = _as_dict(slot.get("parent_child"))
    pc_checks = _as_dict(parent_child.get("checks"))
    adjacency = _as_dict(slot.get("adjacency"))
    adj_checks = _as_dict(adjacency.get("checks"))
    bounded_geometry = bool(signal_in.get("bounded_geometry"))
    if not bounded_geometry:
        if int(empty_geom.get("count") or 0) > 0:
            bounded_geometry = True
        if int(geom_sha.get("absent_count") or 0) > 0:
            bounded_geometry = True
        if int(geom_sha.get("mismatch_with_v2_geometry_id_count") or 0) > 0:
            bounded_geometry = True
        for c in topo_checks.values():
            if c not in (None, True, 0, "0", "passed", "pass", "ok"):
                bounded_geometry = True
        for c in pc_checks.values():
            if c not in (None, True, 0, "0", "passed", "pass", "ok"):
                bounded_geometry = True
        if int(parent_child.get("flag_parent_count") or 0) > 0:
            bounded_geometry = True
        for c in adj_checks.values():
            if c not in (None, True, 0, "0", "passed", "pass", "ok"):
                bounded_geometry = True

    requested = signal_in.get("requested_lane") or declared.get("requested_lane")
    if requested is not None and str(requested).upper() not in LANES:
        raise ValidationError("LANE_INVALID", f"requested lane invalid: {requested!r}")

    return {
        "cross_province": cross_province,
        "national_border": national_border,
        "maritime": maritime,
        "identity_uncertain": identity_uncertain,
        "research_inferred": research_inferred,
        "bounded_geometry": bounded_geometry,
        "requested_lane": str(requested).upper() if requested else None,
    }


def upgrade_lane(current: str, candidate: str) -> str:
    """Lane rules can only upgrade, never downgrade."""
    if current not in LANE_RANK or candidate not in LANE_RANK:
        raise ValidationError("LANE_INVALID", f"lane must be A/B/C: {current!r}->{candidate!r}")
    return current if LANE_RANK[current] >= LANE_RANK[candidate] else candidate


def classify_lane(slot, atlas_issues=None, extra_signals=None) -> dict:
    signals = derive_lane_signals(slot, atlas_issues, extra_signals)
    lane = "A"
    triggered_by = []
    if signals["bounded_geometry"]:
        lane = upgrade_lane(lane, "B")
        triggered_by.append("bounded_geometry")
    for key in LANE_C_SIGNALS:
        if signals[key]:
            lane = upgrade_lane(lane, "C")
            triggered_by.append(key)
    if signals.get("requested_lane"):
        new_lane = upgrade_lane(lane, signals["requested_lane"])
        if new_lane != lane:
            triggered_by.append(f"requested_lane:{signals['requested_lane']}")
        lane = new_lane
    return {"lane": lane, "signals": signals, "triggered_by": triggered_by}


def score_slot(slot, gap_state, atlas_issues, ledger_issue_count) -> tuple[int, str, dict]:
    score = 0
    components = {}

    if gap_state == "missing_real_year_level_screenshot":
        score += 30
        components["screenshot_missing"] = 30
    elif gap_state == "overview_only_missing_per_level_map":
        score += 15
        components["overview_only"] = 15

    if ledger_issue_count:
        pts = min(int(ledger_issue_count) * 2, 20)
        score += pts
        components["ledger_issues"] = pts

    admin_code = _as_dict(slot.get("admin_code"))
    if int(admin_code.get("duplicate_code_groups") or 0) > 0 or int(admin_code.get("duplicate_code_rows") or 0) > 0:
        score += 20
        components["duplicate_admin_code"] = 20

    empty_geom = _as_dict(slot.get("empty_geometry"))
    if int(empty_geom.get("count") or 0) > 0:
        score += 25
        components["empty_geometry"] = 25

    topology = _as_dict(slot.get("topology"))
    topo_checks = _as_dict(topology.get("checks"))
    if any(c not in (None, True, 0, "0", "passed", "pass", "ok") for c in topo_checks.values()):
        score += 20
        components["topology_failed_check"] = 20
    elif str(topology.get("status") or "not_run") in ("not_run", "pending", ""):
        score += 5
        components["topology_not_run"] = 5

    parent_child = _as_dict(slot.get("parent_child"))
    if int(parent_child.get("flag_parent_count") or 0) > 0:
        score += 5
        components["parent_flag"] = 5

    atlas_pts = 0
    seen_issue_ids = set()
    for issue in atlas_issues:
        if not isinstance(issue, dict):
            continue
        iid = issue.get("issue_id")
        if iid in seen_issue_ids:
            continue
        seen_issue_ids.add(iid)
        category = str(issue.get("category") or "").lower()
        severity = str(issue.get("severity") or "").lower()
        if category == "duplicate_code":
            pts = 20
        elif category == "far_part_candidates":
            pts = 25
        elif "human_visual_review_gate" in category or category == "review_gate":
            pts = 35
        elif severity == "review_gate":
            pts = 25
        elif category:
            pts = 20
        else:
            pts = 10
        atlas_pts = min(100, atlas_pts + pts)
    if atlas_pts:
        score += atlas_pts
        components["atlas_p0_issues"] = atlas_pts

    score = min(100, int(score))
    if score >= 60:
        band = "P0"
    elif score >= 35:
        band = "P1"
    elif score >= 15:
        band = "P2"
    else:
        band = "P3"
    return score, band, components


# --------------------------------------------------------------------------
# Scan and template/acceptance state
# --------------------------------------------------------------------------

def _layer_sha(slot) -> str | None:
    geom_sha = _as_dict(slot.get("geometry_sha"))
    basis = _as_dict(slot.get("source_basis"))
    gpkg = _as_dict(basis.get("gpkg_manifest"))
    audit = _as_dict(basis.get("layer_audit"))
    for v in (
        geom_sha.get("source_layer_sha256"),
        gpkg.get("layer_source_pin_sha256"),
        audit.get("source_sha256"),
    ):
        if _is_sha256(v):
            return v
    return None


def _source_pin_ids(slot, sk, atlas_ctx) -> list[str]:
    ids = []
    layer_sha = _layer_sha(slot)
    if layer_sha:
        ids.append(f"r1-layer:{layer_sha[:16]}")
    for pin in atlas_ctx.get("source_pins_by_slot", {}).get(sk, []):
        pid = pin.get("pin_id")
        if pid:
            ids.append(pid)
    if not ids:
        basis = _as_dict(slot.get("source_basis"))
        gpkg = _as_dict(basis.get("gpkg_manifest"))
        for key in ("layer_source_pin_sha256", "sha256"):
            val = gpkg.get(key)
            if _is_sha256(val):
                ids.append(f"gpkg:{val[:16]}")
                break
    out = []
    for pid in ids:
        if pid not in out:
            out.append(pid)
    return out


def _template_complete(rec) -> tuple[bool, list[str]]:
    missing = []
    if not rec.get("source_pin_ids"):
        missing.append("source_pin_ids")
    if not _is_sha256(rec.get("layer_sha")):
        missing.append("layer_sha")
    geom = _as_dict(rec.get("geometry_sha"))
    attr = _as_dict(rec.get("attribute_sha"))
    if not _is_sha256(geom.get("slot_aggregate_sha256")):
        missing.append("geometry_sha.slot_aggregate_sha256")
    if not _is_sha256(attr.get("slot_aggregate_sha256")):
        missing.append("attribute_sha.slot_aggregate_sha256")
    crs = _as_dict(rec.get("crs"))
    if crs.get("srs_id") is None and crs.get("declared_epsg") is None:
        missing.append("crs")
    for field in ("feature_id", "source_fid", "admin_code", "entity_id", "empty_geometry", "topology", "parent_child", "adjacency"):
        if not isinstance(rec.get(field), dict) or not rec.get(field):
            missing.append(field)
    if not isinstance(rec.get("screenshot_refs"), list):
        missing.append("screenshot_refs")
    if not isinstance(rec.get("issues"), dict):
        missing.append("issues")
    if "revision_root" not in rec:
        missing.append("revision_root")
    if not rec.get("independent_verdict"):
        missing.append("independent_verdict")
    if not rec.get("publication_status"):
        missing.append("publication_status")
    return not missing, missing


TOPOLOGY_REQUIRED_CHECKS = (
    "cross_province_intersection",
    "gap",
    "overlap",
    "province_union",
    "validity",
)
PARENT_CHILD_REQUIRED_CHECKS = (
    "children_union",
    "cross_level_chain",
    "parent_code_consistency",
    "parent_covers_child",
)
ADJACENCY_REQUIRED_CHECKS = (
    "cross_province_neighbors",
    "same_year_same_level_rtree",
)
VERIFIED_STATUSES = {"verified", "pass", "passed", "ok"}


def _check_value_blocker(value):
    """Classify an explicit check value as pass / unknown / failed (fail-closed)."""
    if isinstance(value, bool):
        return None if value else "failed"
    if isinstance(value, (int, float)):
        return None if value == 0 else "failed"
    if value is None:
        return "unknown"
    text = str(value).strip().lower()
    if text in ("true", "pass", "passed", "ok", "verified", "0"):
        return None
    if text in ("", "unknown", "unverified", "unchecked", "not_run", "pending", "none", "null", "n/a", "na"):
        return "unknown"
    return "failed"


def _section_check_blockers(name: str, section, required_checks) -> list[str]:
    out = []
    if not isinstance(section, dict):
        return [f"{name}_missing"]
    status = str(section.get("status") or "").strip().lower()
    if status not in VERIFIED_STATUSES:
        out.append(f"{name}_not_verified")
    if section.get("real_gis_executed") is not True:
        out.append(f"{name}_not_verified")
    checks = section.get("checks")
    if not isinstance(checks, dict):
        out.append(f"{name}_checks_missing")
        for req in required_checks:
            out.append(f"{name}_check_missing:{req}")
        return out
    for req in required_checks:
        if req not in checks:
            out.append(f"{name}_check_missing:{req}")
    for key, value in checks.items():
        blocker = _check_value_blocker(value)
        if blocker == "unknown":
            out.append(f"{name}_check_unknown:{key}")
        elif blocker == "failed":
            out.append(f"{name}_check_failed:{key}")
    return out


def _structure_blockers(rec: dict) -> list[str]:
    """Fail-closed blockers for topology/parent-child/adjacency checks."""
    out = []
    out.extend(_section_check_blockers("topology", rec.get("topology"), TOPOLOGY_REQUIRED_CHECKS))
    if rec.get("level") != "province":
        parent = rec.get("parent_child")
        if not isinstance(parent, dict):
            out.append("parent_child_missing")
        else:
            applicable = parent.get("parent_applicable")
            if applicable is True:
                out.extend(
                    _section_check_blockers("parent_child", parent, PARENT_CHILD_REQUIRED_CHECKS)
                )
            elif applicable is False:
                out.append("parent_child_not_applicable_unexpected")
            else:
                out.append("parent_child_applicable_unknown")
    out.extend(_section_check_blockers("adjacency", rec.get("adjacency"), ADJACENCY_REQUIRED_CHECKS))
    unique = []
    for item in out:
        if item not in unique:
            unique.append(item)
    return sorted(unique)


def _blocked_by(rec, atlas_issues, lane_result, ledger_issue_count) -> list[str]:
    blocked = []
    gap = rec.get("gap_state")
    if gap and gap != "screenshot_present_pending_review":
        blocked.append(gap)
    verdict = rec.get("independent_verdict") or "not_run"
    if verdict != "pass":
        blocked.append(f"independent_review_{verdict}")
    if ledger_issue_count:
        blocked.append("ledger_issues_open")
    if atlas_issues:
        blocked.append("atlas_p0_open_issues")
    if rec.get("lane") == "C":
        blocked.append("lane_c_manual_gate")
    if rec.get("template_status") != "complete":
        blocked.append("template_incomplete")
    blocked.extend(_structure_blockers(rec))
    signals = _as_dict(lane_result.get("signals"))
    if signals.get("identity_uncertain"):
        blocked.append("identity_uncertain")
    if signals.get("bounded_geometry"):
        blocked.append("bounded_geometry_verification_required")
    for key in LANE_C_SIGNALS:
        if signals.get(key) and key != "identity_uncertain":
            blocked.append(key)
    out = []
    for item in blocked:
        if item not in out:
            out.append(item)
    return sorted(out)


def scan_record(slot, atlas_ctx=None, register_payloads=None) -> dict:
    atlas_ctx = atlas_ctx or {}
    register_payloads = register_payloads or []
    sk = slot["slot_key"]
    year = slot["year"]
    level = slot["level"]
    atlas_issues = atlas_ctx.get("issues_by_slot", {}).get(sk, [])
    shot = derive_screenshot_state(sk, register_payloads, atlas_ctx)

    lane_result = classify_lane(slot, atlas_issues)
    gap_state = shot["gap_state"]

    ledger_issue_obj = _as_dict(slot.get("issues"))
    ledger_issue_count = int(ledger_issue_obj.get("count") or 0)
    score, band, score_components = score_slot(slot, gap_state, atlas_issues, ledger_issue_count)

    shot_ids = list(shot["screenshot_refs"])
    for sid in atlas_ctx.get("screenshot_ids_by_slot", {}).get(sk, []):
        if sid not in shot_ids:
            shot_ids.append(sid)

    atlas_issue_summary = []
    for issue in atlas_issues:
        if not isinstance(issue, dict):
            continue
        atlas_issue_summary.append(
            {
                "issue_id": issue.get("issue_id"),
                "category": issue.get("category"),
                "severity": issue.get("severity"),
                "status": issue.get("status"),
                "manual_gate": issue.get("manual_gate"),
                "title": issue.get("title"),
                "pending": issue.get("pending", []),
            }
        )

    combined_issues = {
        "ledger": ledger_issue_obj,
        "atlas_p0": atlas_issue_summary,
        "atlas_p0_count": len(atlas_issue_summary),
        "open_manual_gate_count": sum(1 for i in atlas_issue_summary if i.get("manual_gate")),
    }

    rec = {
        "schema": SCAN_SCHEMA,
        "scope": "synthetic" if atlas_ctx.get("synthetic") else "real",
        "slot_order": slot.get("slot_order"),
        "year": year,
        "level": level,
        "slot_key": sk,
        "feature_id": slot.get("feature_id"),
        "source_fid": slot.get("source_fid"),
        "admin_code": slot.get("admin_code"),
        "entity_id": slot.get("entity_id"),
        "crs": slot.get("crs"),
        "layer_sha": _layer_sha(slot),
        "geometry_sha": slot.get("geometry_sha"),
        "attribute_sha": slot.get("attribute_sha"),
        "empty_geometry": slot.get("empty_geometry"),
        "topology": slot.get("topology"),
        "parent_child": slot.get("parent_child"),
        "adjacency": slot.get("adjacency"),
        "screenshot_refs": shot_ids,
        "screenshot_coverage": {
            "coverage_status": shot["coverage_status"],
            "coverage_class": shot["coverage_class"],
            "per_level_count": shot["per_level_count"],
            "overview_count": shot["overview_count"],
        },
        "issues": combined_issues,
        "revision_root": slot.get("revision_root"),
        "independent_verdict": slot.get("independent_verdict"),
        "publication_status": slot.get("publication_status"),
        "gap_state": gap_state,
        "lane": lane_result["lane"],
        "lane_signals": lane_result["signals"],
        "lane_triggered_by": lane_result["triggered_by"],
        "priority_band": band,
        "score": score,
        "score_components": score_components,
        "source_pin_ids": _source_pin_ids(slot, sk, atlas_ctx),
        "atlas_p0": {
            "present": bool(atlas_issues),
            "issue_ids": [i.get("issue_id") for i in atlas_issues if isinstance(i, dict)],
        },
    }

    complete, missing_fields = _template_complete(rec)
    rec["template_status"] = "complete" if complete else "incomplete"
    rec["template_missing_fields"] = missing_fields

    reasons = []
    if not complete:
        reasons.append("template_incomplete")
    if rec.get("independent_verdict") != "pass":
        reasons.append(f"independent_verdict_{rec.get('independent_verdict') or 'missing'}")
    if ledger_issue_count > 0:
        reasons.append("ledger_issues_open")
    if atlas_issues:
        reasons.append("atlas_p0_open_issues")
    if rec["lane"] == "C":
        reasons.append("lane_c_manual_gate")
    if shot["coverage_status"] != "covered_real_per_level_map":
        reasons.append(gap_state)
    rec["blocked_by"] = _blocked_by(rec, atlas_issues, lane_result, ledger_issue_count)
    for blocker in rec["blocked_by"]:
        if blocker not in reasons:
            reasons.append(blocker)
    accepted = (
        complete
        and rec.get("independent_verdict") == "pass"
        and ledger_issue_count == 0
        and not atlas_issues
        and rec["lane"] != "C"
        and shot["coverage_status"] == "covered_real_per_level_map"
        and rec.get("publication_status") in ("not_published", "published")
        and not rec["blocked_by"]
    )
    if rec["lane"] == "C":
        rec["manual_gate"] = True
        rec["review_required"] = True
        rec["notForAutoApply"] = True
    else:
        rec["manual_gate"] = False
        rec["review_required"] = rec["lane"] == "B"
        rec["notForAutoApply"] = False
    rec["acceptance_status"] = "accepted" if accepted else "not_accepted"
    rec["acceptance_blocking_reasons"] = reasons
    return rec


def scan_ledger(ledger_leaf, atlas_leaf=None) -> dict:
    ledger = load_slot_ledger(ledger_leaf)
    atlas_ctx = load_atlas_context(atlas_leaf)
    register_payloads = ledger["register_payloads"]
    records = [
        scan_record(slot, atlas_ctx, register_payloads)
        for slot in ledger["slots"]
    ]
    queue = build_priority_queue(records)

    lane_counts = {lane: 0 for lane in LANES}
    band_counts = {band: 0 for band in PRIORITY_BANDS}
    template_counts = {"complete": 0, "incomplete": 0}
    acceptance_counts = {"accepted": 0, "not_accepted": 0}
    gap_counts = {}
    for rec in records:
        lane_counts[rec["lane"]] += 1
        band_counts[rec["priority_band"]] += 1
        template_counts[rec["template_status"]] += 1
        acceptance_counts[rec["acceptance_status"]] += 1
        gap_counts[rec["gap_state"]] = gap_counts.get(rec["gap_state"], 0) + 1

    template_states = [
        {
            "schema": TEMPLATE_SCHEMA,
            "slot_key": r["slot_key"],
            "year": r["year"],
            "level": r["level"],
            "template_status": r["template_status"],
            "template_missing_fields": r["template_missing_fields"],
            "acceptance_status": r["acceptance_status"],
            "acceptance_blocking_reasons": r["acceptance_blocking_reasons"],
            "gap_state": r["gap_state"],
            "lane": r["lane"],
            "manual_gate": r["manual_gate"],
            "review_required": r["review_required"],
            "notForAutoApply": r["notForAutoApply"],
            "blocked_by": r["blocked_by"],
        }
        for r in records
    ]

    summary = {
        "schema": "ctamap.sop-v5-fastlane.scan-summary.v1",
        "generated_at": now_iso(),
        "ledger_leaf": ledger["leaf"],
        "atlas_leaf": atlas_ctx.get("leaf"),
        "atlas_batch_id": atlas_ctx.get("batch_id"),
        "atlas_receipt_sha256": atlas_ctx.get("receipt_sha256"),
        "counts": {
            "slots": len(records),
            "queue_items": len(queue["items"]),
            "queue_duplicates_skipped": queue["duplicates_skipped"],
            "lane": lane_counts,
            "priority_band": band_counts,
            "template_status": template_counts,
            "acceptance_status": acceptance_counts,
            "gap_state": gap_counts,
        },
        "ledger_chain": {
            "base_head_sha256": ledger["base_head_sha256"],
            "updates_head_sha256": ledger["updates_head_sha256"],
            "updates_count": ledger["updates_count"],
            "base_file_sha256": ledger["base_file_sha256"],
            "updates_file_sha256": ledger["updates_file_sha256"],
            "register_file_sha256": ledger["register_file_sha256"],
        },
        "notes": [
            "geometry blobs/GPKG files were not opened; geometry_sha is ledger metadata only",
            "synthetic/mockup screenshots never count as real coverage",
            "template complete is not acceptance; acceptance requires independent PASS and no open gate",
        ],
    }
    return {
        "records": records,
        "queue": queue,
        "template_states": template_states,
        "summary": summary,
    }


def write_scan_outputs(out_root, scan_result) -> dict:
    """Write scan outputs into a brand-new directory; never overwrites."""
    out = Path(out_root)
    if out.exists():
        raise ValidationError("OUTPUT_ROOT_EXISTS", f"output root already exists: {out}")
    root = check_writable_root(out)
    ensure_dir(root)

    scan_path, scan_sha = _write_jsonl_exclusive(root, "scan-234.jsonl", scan_result["records"])
    queue_path, queue_sha = _write_jsonl_exclusive(root, "priority-queue.jsonl", scan_result["queue"]["items"])
    template_path, template_sha = _write_json_exclusive(
        root, "slot-template-state.json", scan_result["template_states"]
    )
    summary = dict(scan_result["summary"])
    summary["outputs"] = {
        "scan_234": {"path": str(scan_path), "sha256": scan_sha, "records": len(scan_result["records"])},
        "priority_queue": {"path": str(queue_path), "sha256": queue_sha, "records": len(scan_result["queue"]["items"])},
        "slot_template_state": {"path": str(template_path), "sha256": template_sha},
    }
    summary_path, summary_sha = _write_json_exclusive(root, "scan-summary.json", summary)
    summary["outputs"]["scan_summary"] = {"path": str(summary_path), "sha256": summary_sha}
    return summary


# --------------------------------------------------------------------------
# Priority queue + fail-closed dedupe
# --------------------------------------------------------------------------

def _next_action(rec) -> str:
    lane = rec["lane"]
    if lane == "C":
        return "manual_gate_review_required_not_for_auto_apply"
    gap = rec.get("gap_state")
    if gap == "missing_real_year_level_screenshot":
        return "add_real_per_level_screenshot_and_contact_sheet_then_review"
    if gap == "overview_only_missing_per_level_map":
        return "add_real_per_level_screenshot_then_review"
    if lane == "B":
        return "bounded_geometry_batch_check_and_accept"
    if rec.get("priority_band") == "P0":
        return "immediate_lane_a_attribute_deterministic_review"
    return "lane_a_attribute_deterministic_review"


def queue_item_from_record(rec) -> dict:
    sk = rec["slot_key"]
    lane = rec["lane"]
    item = {
        "schema": QUEUE_SCHEMA,
        "slot_key": sk,
        "year": rec["year"],
        "level": rec["level"],
        "lane": lane,
        "priority_band": rec["priority_band"],
        "score": rec["score"],
        "gap_state": rec["gap_state"],
        "template_status": rec["template_status"],
        "acceptance_status": rec["acceptance_status"],
        "closure_id": f"closure:{sk}",
        "claim_slot_id": f"claim:{sk}",
        "blocked_by": list(rec.get("blocked_by") or []),
        "next_action": _next_action(rec),
        "manual_gate": lane == "C",
        "review_required": lane in ("B", "C"),
        "notForAutoApply": lane == "C",
        "source_pin_ids": list(rec.get("source_pin_ids") or []),
    }
    return item


def dedupe_queue_items(items) -> dict:
    """Fail-closed queue dedupe on slot_key, closure_id and claim_slot_id.

    * Identical duplicate closure entries are collapsed (counted).
    * Same closure_id with different payload is a conflict -> reject.
    * Same claim_slot_id across distinct closures is a conflict -> reject.
    * Same slot_key across distinct closures/claims is a conflict -> reject.
    """
    seen_slots = {}
    seen_closures = {}
    seen_claims = {}
    unique = []
    duplicates_skipped = 0
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            raise ValidationError("QUEUE_ITEM_INVALID", f"item {idx} is not an object")
        for field in ("slot_key", "closure_id", "claim_slot_id", "blocked_by", "next_action", "lane"):
            if field not in item:
                raise ValidationError("QUEUE_ITEM_MISSING_FIELD", f"item {idx} missing {field}")
        sk = item["slot_key"]
        cid = item["closure_id"]
        claim = item["claim_slot_id"]
        if not isinstance(cid, str) or not cid or not isinstance(claim, str) or not claim:
            raise ValidationError("QUEUE_ITEM_INVALID", f"item {idx} empty closure/claim id")

        if cid in seen_closures:
            prior = seen_closures[cid]
            if canonical_json(prior) != canonical_json(item):
                raise ValidationError(
                    "DUPLICATE_CLOSURE_CONFLICT",
                    f"closure_id {cid!r} re-used with conflicting payload",
                )
            duplicates_skipped += 1
            continue

        if sk in seen_slots:
            raise ValidationError(
                "DUPLICATE_SLOT_CONFLICT",
                f"slot_key {sk!r} appears more than once in queue",
            )

        if claim in seen_claims:
            raise ValidationError(
                "DUPLICATE_CLAIM_CONFLICT",
                f"claim_slot_id {claim!r} conflicts with closure {seen_claims[claim]!r}",
            )

        seen_closures[cid] = item
        seen_claims[claim] = cid
        seen_slots[sk] = cid
        unique.append(item)

    order = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}
    unique.sort(key=lambda x: (order.get(x.get("priority_band", "P3"), 9), -int(x.get("score") or 0), x["slot_key"]))
    for i, item in enumerate(unique, start=1):
        item["queue_seq"] = i
    return {"items": unique, "duplicates_skipped": duplicates_skipped}


def build_priority_queue(records) -> dict:
    seen = set()
    items = []
    for rec in records:
        for field in SCAN_REQUIRED_FIELDS:
            if field not in rec:
                raise ValidationError("SCAN_RECORD_MISSING_FIELD", f"{rec.get('slot_key')}: {field}")
        sk = rec["slot_key"]
        if sk in seen:
            raise ValidationError("DUPLICATE_SLOT_CONFLICT", f"duplicate slot_key in scan: {sk}")
        seen.add(sk)
        items.append(queue_item_from_record(rec))
    return dedupe_queue_items(items)


# --------------------------------------------------------------------------
# Batch / delta manifests and append-only chain
# --------------------------------------------------------------------------

def _validate_sha(value, label, code="MANIFEST_BAD_SHA"):
    if not _is_sha256(value):
        raise ValidationError(code, f"{label} must be a 64-hex sha256")


def _validate_nonempty_str(value, label, code="MANIFEST_BAD_FIELD"):
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(code, f"{label} must be a non-empty string")


def _normalize_base_pins(base_pins) -> list:
    if not isinstance(base_pins, list) or not base_pins:
        raise ValidationError("BASE_PINS_REQUIRED", "base_pins must be a non-empty list")
    out = []
    seen_ids = set()
    for i, pin in enumerate(base_pins):
        if not isinstance(pin, dict):
            raise ValidationError("BASE_PIN_INVALID", f"base_pins[{i}] must be an object")
        pid = pin.get("pin_id")
        _validate_nonempty_str(pid, f"base_pins[{i}].pin_id")
        if pid in seen_ids:
            raise ValidationError("DUPLICATE_BASE_PIN", pid)
        seen_ids.add(pid)
        _validate_nonempty_str(pin.get("path"), f"base_pins[{i}].path")
        _validate_sha(pin.get("sha256"), f"base_pins[{i}].sha256")
        item = {
            "pin_id": pid,
            "path": pin["path"],
            "sha256": pin["sha256"],
            "bytes": pin.get("bytes"),
            "kind": pin.get("kind", "base_source"),
        }
        out.append(item)
    return out


def _normalize_delta_objects(delta_objects) -> list:
    if not isinstance(delta_objects, list):
        raise ValidationError("DELTA_OBJECTS_INVALID", "delta_objects must be a list")
    out = []
    seen_ids = set()
    seen_paths = set()
    for i, obj in enumerate(delta_objects):
        if not isinstance(obj, dict):
            raise ValidationError("DELTA_OBJECT_INVALID", f"delta_objects[{i}] must be an object")
        oid = obj.get("object_id")
        _validate_nonempty_str(oid, f"delta_objects[{i}].object_id")
        if oid in seen_ids:
            raise ValidationError("DUPLICATE_DELTA_OBJECT", oid)
        seen_ids.add(oid)
        path = obj.get("path")
        _validate_nonempty_str(path, f"delta_objects[{i}].path")
        norm_path = path.replace("\\", "/")
        if norm_path in seen_paths:
            raise ValidationError("DUPLICATE_DELTA_PATH", norm_path)
        seen_paths.add(norm_path)
        _validate_sha(obj.get("sha256"), f"delta_objects[{i}].sha256")
        change = obj.get("change", "add")
        if change not in ("add", "replace"):
            raise ValidationError("DELTA_CHANGE_INVALID", f"{oid}: change must be add/replace")
        item = {
            "object_id": oid,
            "path": norm_path,
            "sha256": obj["sha256"],
            "bytes": obj.get("bytes"),
            "change": change,
            "base_pin_id": obj.get("base_pin_id"),
            "kind": obj.get("kind", "delta_object"),
        }
        out.append(item)
    return out


def _normalize_reused_objects(reused_objects) -> list:
    if not isinstance(reused_objects, list):
        raise ValidationError("REUSED_OBJECTS_INVALID", "reused_objects must be a list")
    out = []
    seen_ids = set()
    for i, obj in enumerate(reused_objects):
        if not isinstance(obj, dict):
            raise ValidationError("REUSED_OBJECT_INVALID", f"reused_objects[{i}] must be an object")
        oid = obj.get("object_id")
        _validate_nonempty_str(oid, f"reused_objects[{i}].object_id")
        if oid in seen_ids:
            raise ValidationError("DUPLICATE_REUSED_OBJECT", oid)
        seen_ids.add(oid)
        _validate_nonempty_str(obj.get("path"), f"reused_objects[{i}].path")
        _validate_sha(obj.get("sha256"), f"reused_objects[{i}].sha256")
        item = {
            "object_id": oid,
            "path": obj["path"].replace("\\", "/"),
            "sha256": obj["sha256"],
            "reused_from": obj.get("reused_from"),
            "base_pin_id": obj.get("base_pin_id"),
        }
        out.append(item)
    return out


def _normalize_unchanged_scopes(unchanged_scopes) -> list:
    if not isinstance(unchanged_scopes, list):
        raise ValidationError("UNCHANGED_SCOPES_INVALID", "unchanged_scopes must be a list")
    out = []
    seen = set()
    for i, item in enumerate(unchanged_scopes):
        if isinstance(item, str):
            item = {"scope": item}
        if not isinstance(item, dict):
            raise ValidationError("UNCHANGED_SCOPE_INVALID", f"unchanged_scopes[{i}] must be a string/object")
        scope = item.get("scope")
        _validate_nonempty_str(scope, f"unchanged_scopes[{i}].scope")
        if scope in seen:
            raise ValidationError("DUPLICATE_UNCHANGED_SCOPE", scope)
        seen.add(scope)
        base_sha = item.get("base_sha256")
        if base_sha is not None:
            _validate_sha(base_sha, f"unchanged_scopes[{i}].base_sha256")
        out.append(
            {
                "scope": scope,
                "base_sha256": base_sha,
                "base_pin_id": item.get("base_pin_id"),
            }
        )
    return out


def validate_delta_manifest(manifest: dict, expected_batch_id=None) -> dict:
    if not isinstance(manifest, dict):
        raise ValidationError("DELTA_MANIFEST_INVALID", "delta manifest must be an object")
    if manifest.get("schema") != DELTA_SCHEMA:
        raise ValidationError("DELTA_MANIFEST_SCHEMA", f"unexpected schema: {manifest.get('schema')!r}")
    batch_id = manifest.get("batch_id")
    if not isinstance(batch_id, str) or not BATCH_ID_RE.match(batch_id):
        raise ValidationError("DELTA_BATCH_ID_INVALID", f"{batch_id!r}")
    if expected_batch_id is not None and batch_id != expected_batch_id:
        raise ValidationError("DELTA_BATCH_ID_MISMATCH", f"{batch_id!r} != {expected_batch_id!r}")
    if manifest.get("verification_scope") != VERIFICATION_SCOPE:
        raise ValidationError("VERIFICATION_SCOPE_INVALID", "verification_scope must be delta+chain")
    _validate_nonempty_str(manifest.get("result_root"), "result_root")
    _validate_nonempty_str(manifest.get("created_at"), "created_at")
    seq = manifest.get("batch_seq")
    if not isinstance(seq, int) or isinstance(seq, bool) or seq < 1:
        raise ValidationError("DELTA_BATCH_SEQ_INVALID", f"{seq!r}")
    prev = manifest.get("prev_chain_head")
    _validate_sha(prev, "prev_chain_head")
    _normalize_base_pins(manifest.get("base_pins"))
    _normalize_delta_objects(manifest.get("delta_objects"))
    _normalize_reused_objects(manifest.get("reused_objects"))
    _normalize_unchanged_scopes(manifest.get("unchanged_scopes"))
    return manifest


def build_delta_manifest(
    *,
    batch_id,
    batch_seq=1,
    base_pins,
    delta_objects,
    reused_objects,
    unchanged_scopes,
    result_root,
    created_at=None,
    prev_chain_head=GENESIS,
) -> dict:
    manifest = {
        "schema": DELTA_SCHEMA,
        "batch_id": batch_id,
        "batch_seq": batch_seq,
        "created_at": created_at or now_iso(),
        "prev_chain_head": prev_chain_head,
        "base_pins": _normalize_base_pins(base_pins),
        "delta_objects": _normalize_delta_objects(delta_objects),
        "reused_objects": _normalize_reused_objects(reused_objects),
        "unchanged_scopes": _normalize_unchanged_scopes(unchanged_scopes),
        "result_root": result_root,
        "verification_scope": VERIFICATION_SCOPE,
    }
    return validate_delta_manifest(manifest)


def build_batch_manifest(
    *,
    delta_manifest: dict,
    delta_manifest_path: str,
    delta_manifest_sha256: str,
    prev_batch_chain_head: str,
) -> dict:
    validate_delta_manifest(delta_manifest)
    _validate_sha(delta_manifest_sha256, "delta_manifest_sha256")
    _validate_nonempty_str(delta_manifest_path, "delta_manifest_path")
    _validate_sha(prev_batch_chain_head, "prev_batch_chain_head")
    manifest = {
        "schema": BATCH_SCHEMA,
        "batch_id": delta_manifest["batch_id"],
        "batch_seq": delta_manifest["batch_seq"],
        "created_at": delta_manifest["created_at"],
        "prev_batch_chain_head": prev_batch_chain_head,
        "base_pins": delta_manifest["base_pins"],
        "delta_objects": delta_manifest["delta_objects"],
        "reused_objects": delta_manifest["reused_objects"],
        "unchanged_scopes": delta_manifest["unchanged_scopes"],
        "result_root": delta_manifest["result_root"],
        "verification_scope": VERIFICATION_SCOPE,
        "delta_manifest": {
            "path": delta_manifest_path.replace("\\", "/"),
            "sha256": delta_manifest_sha256,
        },
    }
    return validate_batch_manifest(manifest)


def validate_batch_manifest(manifest: dict, expected_batch_id=None) -> dict:
    if not isinstance(manifest, dict):
        raise ValidationError("BATCH_MANIFEST_INVALID", "batch manifest must be an object")
    if manifest.get("schema") != BATCH_SCHEMA:
        raise ValidationError("BATCH_MANIFEST_SCHEMA", f"unexpected schema: {manifest.get('schema')!r}")
    batch_id = manifest.get("batch_id")
    if not isinstance(batch_id, str) or not BATCH_ID_RE.match(batch_id):
        raise ValidationError("BATCH_ID_INVALID", f"{batch_id!r}")
    if expected_batch_id is not None and batch_id != expected_batch_id:
        raise ValidationError("BATCH_ID_MISMATCH", f"{batch_id!r} != {expected_batch_id!r}")
    if manifest.get("verification_scope") != VERIFICATION_SCOPE:
        raise ValidationError("VERIFICATION_SCOPE_INVALID", "verification_scope must be delta+chain")
    seq = manifest.get("batch_seq")
    if not isinstance(seq, int) or isinstance(seq, bool) or seq < 1:
        raise ValidationError("BATCH_SEQ_INVALID", f"{seq!r}")
    _validate_sha(manifest.get("prev_batch_chain_head"), "prev_batch_chain_head")
    _validate_nonempty_str(manifest.get("result_root"), "result_root")
    _validate_nonempty_str(manifest.get("created_at"), "created_at")
    _normalize_base_pins(manifest.get("base_pins"))
    _normalize_delta_objects(manifest.get("delta_objects"))
    _normalize_reused_objects(manifest.get("reused_objects"))
    _normalize_unchanged_scopes(manifest.get("unchanged_scopes"))
    dm = manifest.get("delta_manifest")
    if not isinstance(dm, dict):
        raise ValidationError("BATCH_DELTA_REF_INVALID", "delta_manifest reference missing")
    _validate_nonempty_str(dm.get("path"), "delta_manifest.path")
    _validate_sha(dm.get("sha256"), "delta_manifest.sha256")
    return manifest


def _batches_root(root) -> Path:
    return check_writable_root(root)


def create_batch(
    root,
    *,
    base_pins,
    delta_objects,
    reused_objects=None,
    unchanged_scopes=None,
    result_root,
    batch_id=None,
    created_at=None,
) -> dict:
    """Create a brand-new append-only batch (refuses overwriting any history)."""
    root_p = _batches_root(root)
    batches_dir = root_p / "batches"
    chain_path = batches_dir / "batch-chain.jsonl"
    chain = ChainedJsonl(chain_path)
    entries = chain.verify() if chain_path.exists() else []
    batch_seq = len(entries) + 1
    if batch_id is None:
        date_tag = (created_at or now_iso())[:10].replace("-", "")
        batch_id = f"batch-{date_tag}-{batch_seq:03d}"
    if not isinstance(batch_id, str) or not BATCH_ID_RE.match(batch_id):
        raise ValidationError("BATCH_ID_INVALID", f"{batch_id!r}")
    if any(e.get("payload", {}).get("batch_id") == batch_id for e in entries):
        raise ValidationError("BATCH_ALREADY_EXISTS", f"batch_id already registered: {batch_id}")

    delta_rel = f"batches/{batch_id}.delta.json"
    batch_rel = f"batches/{batch_id}.batch.json"
    for rel in (delta_rel, batch_rel):
        target = root_p / rel
        if target.exists():
            raise ValidationError("BATCH_FILE_EXISTS", f"refusing overwrite: {target}")

    prev_head = entries[-1]["sha256"] if entries else GENESIS
    ts = created_at or now_iso()
    delta_manifest = build_delta_manifest(
        batch_id=batch_id,
        batch_seq=batch_seq,
        base_pins=base_pins,
        delta_objects=delta_objects,
        reused_objects=reused_objects or [],
        unchanged_scopes=unchanged_scopes or [],
        result_root=str(result_root),
        created_at=ts,
        prev_chain_head=prev_head,
    )
    delta_bytes = (json.dumps(delta_manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    delta_sha = sha256_bytes(delta_bytes)
    write_new_file(root_p, delta_rel, delta_bytes)

    batch_manifest = build_batch_manifest(
        delta_manifest=delta_manifest,
        delta_manifest_path=delta_rel,
        delta_manifest_sha256=delta_sha,
        prev_batch_chain_head=prev_head,
    )
    batch_bytes = (json.dumps(batch_manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    batch_sha = sha256_bytes(batch_bytes)
    write_new_file(root_p, batch_rel, batch_bytes)

    env = chain.append(
        {
            "schema": CHAIN_ENTRY_SCHEMA,
            "batch_id": batch_id,
            "batch_seq": batch_seq,
            "batch_manifest_path": batch_rel,
            "batch_manifest_sha256": batch_sha,
            "delta_manifest_path": delta_rel,
            "delta_manifest_sha256": delta_sha,
            "result_root": str(result_root),
            "verification_scope": VERIFICATION_SCOPE,
            "prev_batch_chain_head": prev_head,
        }
    )
    return {
        "batch_id": batch_id,
        "batch_seq": batch_seq,
        "batch_manifest_path": str(root_p / batch_rel),
        "batch_manifest_sha256": batch_sha,
        "delta_manifest_path": str(root_p / delta_rel),
        "delta_manifest_sha256": delta_sha,
        "prev_chain_head": prev_head,
        "chain_head": env["sha256"],
        "verification_scope": VERIFICATION_SCOPE,
    }


def verify_batch_chain(root) -> dict:
    """Verify every historical batch manifest, delta manifest and chain link."""
    root_p = Path(root).resolve()
    batches_dir = root_p / "batches"
    chain_path = batches_dir / "batch-chain.jsonl"
    if not chain_path.exists():
        extra = [p.name for p in batches_dir.glob("*") if p.is_file()] if batches_dir.is_dir() else []
        if extra:
            raise ValidationError("UNREGISTERED_BATCH_FILES", f"batch files without chain: {extra}")
        return {"ok": True, "chain_head": GENESIS, "entries": 0, "batches": []}

    envs = ChainedJsonl(chain_path).verify()
    prev = GENESIS
    seen_ids = set()
    registered_files = {"batch-chain.jsonl"}
    batches = []
    for idx, env in enumerate(envs, start=1):
        payload = env.get("payload")
        if not isinstance(payload, dict) or payload.get("schema") != CHAIN_ENTRY_SCHEMA:
            raise ValidationError("CHAIN_ENTRY_SCHEMA", f"line {idx}")
        if payload.get("batch_seq") != idx:
            raise ValidationError("CHAIN_SEQ_MISMATCH", f"line {idx}")
        if payload.get("prev_batch_chain_head") != prev:
            raise ValidationError("CHAIN_LINK_MISMATCH", f"line {idx}")
        if payload.get("verification_scope") != VERIFICATION_SCOPE:
            raise ValidationError("VERIFICATION_SCOPE_INVALID", f"line {idx}")
        batch_id = payload.get("batch_id")
        if batch_id in seen_ids:
            raise ValidationError("CHAIN_DUPLICATE_BATCH_ID", str(batch_id))
        seen_ids.add(batch_id)

        batch_rel = payload.get("batch_manifest_path")
        delta_rel = payload.get("delta_manifest_path")
        _validate_nonempty_str(batch_rel, "batch_manifest_path")
        _validate_nonempty_str(delta_rel, "delta_manifest_path")
        registered_files.add(Path(batch_rel).name)
        registered_files.add(Path(delta_rel).name)

        batch_path = root_p / batch_rel
        delta_path = root_p / delta_rel
        if not batch_path.is_file() or not delta_path.is_file():
            raise ValidationError("MANIFEST_FILE_MISSING", f"{batch_id}")
        batch_bytes = batch_path.read_bytes()
        delta_bytes = delta_path.read_bytes()
        if sha256_bytes(batch_bytes) != payload.get("batch_manifest_sha256"):
            raise ValidationError("BATCH_MANIFEST_TAMPERED", str(batch_path))
        if sha256_bytes(delta_bytes) != payload.get("delta_manifest_sha256"):
            raise ValidationError("DELTA_MANIFEST_TAMPERED", str(delta_path))

        batch_manifest = json.loads(batch_bytes.decode("utf-8"))
        delta_manifest = json.loads(delta_bytes.decode("utf-8"))
        validate_batch_manifest(batch_manifest, expected_batch_id=batch_id)
        validate_delta_manifest(delta_manifest, expected_batch_id=batch_id)
        if batch_manifest["batch_seq"] != idx or delta_manifest["batch_seq"] != idx:
            raise ValidationError("MANIFEST_SEQ_MISMATCH", f"{batch_id}")
        if batch_manifest["prev_batch_chain_head"] != prev or delta_manifest["prev_chain_head"] != prev:
            raise ValidationError("MANIFEST_PREV_HEAD_MISMATCH", f"{batch_id}")
        if batch_manifest["delta_manifest"]["path"].replace("\\", "/") != delta_rel.replace("\\", "/"):
            raise ValidationError("DELTA_PATH_MISMATCH", f"{batch_id}")
        if batch_manifest["delta_manifest"]["sha256"] != sha256_bytes(delta_bytes):
            raise ValidationError("DELTA_REF_SHA_MISMATCH", f"{batch_id}")
        if batch_manifest["result_root"] != delta_manifest["result_root"]:
            raise ValidationError("RESULT_ROOT_MISMATCH", f"{batch_id}")
        if batch_manifest["result_root"] != payload.get("result_root"):
            raise ValidationError("RESULT_ROOT_CHAIN_MISMATCH", f"{batch_id}")

        batches.append(
            {
                "batch_id": batch_id,
                "batch_seq": idx,
                "batch_manifest_path": batch_rel,
                "batch_manifest_sha256": payload["batch_manifest_sha256"],
                "delta_manifest_path": delta_rel,
                "delta_manifest_sha256": payload["delta_manifest_sha256"],
                "verification_scope": VERIFICATION_SCOPE,
                "delta_object_ids": [o["object_id"] for o in delta_manifest["delta_objects"]],
                "result_root": delta_manifest["result_root"],
            }
        )
        prev = env["sha256"]

    if batches_dir.is_dir():
        actual_files = {p.name for p in batches_dir.glob("*") if p.is_file()}
        unregistered = sorted(actual_files - registered_files)
        if unregistered:
            raise ValidationError("UNREGISTERED_BATCH_FILES", f"unregistered files: {unregistered}")

    return {
        "ok": True,
        "chain_head": envs[-1]["sha256"] if envs else GENESIS,
        "entries": len(envs),
        "batches": batches,
        "verification_scope": VERIFICATION_SCOPE,
    }


# --------------------------------------------------------------------------
# Lane A sampling and Lane B/C gates
# --------------------------------------------------------------------------

def lane_a_sample(items, batch_manifest_sha256, fraction=LANE_A_FRACTION) -> dict:
    """Deterministic Lane A sample seeded by the batch manifest SHA256.

    Seed is fixed to the batch manifest SHA.  Sample size is ceil(5%), minimum 1
    whenever the Lane A pool is non-empty.  Selected items are returned as a
    sanitized projection; forged pass/acceptance fields in caller input are
    never echoed.  Unknown/missing lane values are rejected fail-closed.
    """
    if not _is_sha256(batch_manifest_sha256):
        raise ValidationError("SAMPLE_SEED_INVALID", "batch_manifest_sha256 must be 64-hex")
    if not isinstance(items, list):
        raise ValidationError("SAMPLE_ITEMS_INVALID", "items must be a list")
    pool = []
    seen = set()
    for item in items:
        if not isinstance(item, dict) or "slot_key" not in item:
            raise ValidationError("SAMPLE_ITEM_INVALID", "each item needs slot_key and lane")
        lane = item.get("lane")
        if lane not in LANES:
            raise ValidationError("LANE_INVALID", f"unknown lane for Lane A sampling: {lane!r}")
        if lane != "A":
            continue
        sk = item["slot_key"]
        if not isinstance(sk, str) or not sk.strip():
            raise ValidationError("SAMPLE_ITEM_INVALID", "slot_key must be a non-empty string")
        if sk in seen:
            raise ValidationError("SAMPLE_DUPLICATE_SLOT", f"duplicate slot in Lane A pool: {sk}")
        seen.add(sk)
        pool.append(item)

    if not pool:
        return {
            "schema": "ctamap.sop-v5-fastlane.lane-a-sample.v1",
            "seed_batch_manifest_sha256": batch_manifest_sha256,
            "fraction": fraction,
            "pool_size": 0,
            "sample_size": 0,
            "selected_slot_keys": [],
            "items": [],
        }

    sample_size = max(1, math.ceil(len(pool) * fraction))
    sample_size = min(sample_size, len(pool))

    def rank_key(item):
        key_material = f"{batch_manifest_sha256}:lane-a:{item['slot_key']}".encode("utf-8")
        return (sha256_bytes(key_material), item["slot_key"])

    def sanitize_selected(item):
        out = {
            "slot_key": item["slot_key"],
            "lane": "A",
            "sample_status": "selected_for_lane_a_5pct_audit",
            "accepted": False,
            "auto_apply_allowed": False,
        }
        for key in ("year", "level", "closure_id", "claim_slot_id", "priority_band", "gap_state"):
            val = item.get(key)
            if isinstance(val, str):
                out[key] = val
        score = item.get("score")
        if isinstance(score, int) and not isinstance(score, bool):
            out["score"] = score
        return out

    selected = sorted(pool, key=rank_key)[:sample_size]
    return {
        "schema": "ctamap.sop-v5-fastlane.lane-a-sample.v1",
        "seed_batch_manifest_sha256": batch_manifest_sha256,
        "fraction": fraction,
        "pool_size": len(pool),
        "sample_size": sample_size,
        "selected_slot_keys": [x["slot_key"] for x in selected],
        "items": [sanitize_selected(x) for x in selected],
    }


def lane_c_gate(item) -> dict:
    """Lane C is always manual gate, review required, not for auto apply."""
    out = dict(item) if isinstance(item, dict) else {}
    out.update(
        {
            "lane": "C",
            "manual_gate": True,
            "review_required": True,
            "notForAutoApply": True,
            "auto_apply_allowed": False,
            "accepted": False,
            "gate_status": "manual_gate_required",
        }
    )
    return out


def _valid_item_identity(item: dict) -> tuple[bool, dict, list[str]]:
    """Validate non-empty Lane B item identity: slot_key, closure_id, claim_slot_id."""
    reasons = []
    slot_key = item.get("slot_key")
    closure_id = item.get("closure_id")
    claim_slot_id = item.get("claim_slot_id")
    if not isinstance(slot_key, str) or not SLOT_KEY_RE.match(slot_key):
        reasons.append("lane_b_item_identity_invalid:slot_key")
    if not isinstance(closure_id, str) or not closure_id.strip():
        reasons.append("lane_b_item_identity_invalid:closure_id")
    if not isinstance(claim_slot_id, str) or not claim_slot_id.strip():
        reasons.append("lane_b_item_identity_invalid:claim_slot_id")
    return not reasons, {
        "slot_key": slot_key if isinstance(slot_key, str) else None,
        "closure_id": closure_id if isinstance(closure_id, str) else None,
        "claim_slot_id": claim_slot_id if isinstance(claim_slot_id, str) else None,
    }, reasons


def _result_identity(res: dict):
    """Return (present, complete_valid, triple_or_None)."""
    if not isinstance(res, dict):
        return False, False, None
    nested = res.get("identity") if isinstance(res.get("identity"), dict) else {}
    keys = ("slot_key", "closure_id", "claim_slot_id")
    top_present = any(k in res and res.get(k) is not None for k in keys)
    nested_present = any(k in nested and nested.get(k) is not None for k in keys)
    if not top_present and not nested_present:
        return False, False, None
    vals = {}
    for k in keys:
        v = res.get(k)
        if v is None and k in nested:
            v = nested.get(k)
        vals[k] = v
    slot_ok = isinstance(vals["slot_key"], str) and bool(SLOT_KEY_RE.match(vals["slot_key"]))
    closure_ok = isinstance(vals["closure_id"], str) and bool(vals["closure_id"].strip())
    claim_ok = isinstance(vals["claim_slot_id"], str) and bool(vals["claim_slot_id"].strip())
    if not (slot_ok and closure_ok and claim_ok):
        return True, False, None
    return True, True, (vals["slot_key"], vals["closure_id"], vals["claim_slot_id"])


def lane_b_batch_acceptance(
    *,
    batch_manifest: dict,
    items,
    object_results,
    verification_scope=VERIFICATION_SCOPE,
) -> dict:
    """Batch-level Lane B acceptance interface (fail-closed).

    ``object_results`` must cover every delta object id in the manifest exactly
    once with status ``pass`` and no failed sub-check.  Every Lane B input item
    must carry a valid, unique (slot_key, closure_id, claim_slot_id) identity and
    must bind item-by-item to the actual result identity set: missing, extra,
    duplicate or mismatched item/result identities are rejected.  A batch is
    accepted for Lane B only when verification scope is delta+chain, every delta
    object passed, every item is bound, and every item in the batch is Lane B.
    Any Lane C item is forced into manual_gate/review_required/notForAutoApply
    and can never be accepted.
    """
    validate_batch_manifest(batch_manifest)
    if verification_scope != VERIFICATION_SCOPE:
        raise ValidationError("VERIFICATION_SCOPE_INVALID", "verification_scope must be delta+chain")
    if not isinstance(items, list):
        raise ValidationError("LANE_B_ITEMS_INVALID", "items must be a list")
    if not isinstance(object_results, list):
        raise ValidationError("LANE_B_RESULTS_INVALID", "object_results must be a list")

    reasons = []
    expected_ids = [o["object_id"] for o in batch_manifest["delta_objects"]]
    expected_set = set(expected_ids)
    results_by_id = {}
    result_identities = []
    any_result_identity = False
    for idx, res in enumerate(object_results):
        if not isinstance(res, dict):
            reasons.append(f"object_result_invalid:{idx}")
            continue
        oid = res.get("object_id")
        if oid in results_by_id:
            reasons.append(f"duplicate_object_result:{oid}")
            continue
        if oid not in expected_set:
            reasons.append(f"unknown_object_result:{oid}")
        if res.get("status") != "pass":
            reasons.append(f"object_not_pass:{oid}")
        sub = res.get("checks")
        if sub is not None:
            if not isinstance(sub, dict):
                reasons.append(f"object_checks_invalid:{oid}")
            else:
                for name, val in sub.items():
                    if val not in (True, "pass", "passed", "ok"):
                        reasons.append(f"object_check_not_pass:{oid}:{name}")
        if oid in expected_set and oid not in results_by_id:
            results_by_id[oid] = res
        present, valid, triple = _result_identity(res)
        if present:
            any_result_identity = True
        result_identities.append(
            {"idx": idx, "object_id": oid, "present": present, "valid": valid, "triple": triple}
        )

    for oid in expected_ids:
        if oid not in results_by_id:
            reasons.append(f"object_result_missing:{oid}")

    lane_results = []
    c_items = []
    b_count = 0
    b_entries = []
    seen_items = {"slot_key": {}, "closure_id": {}, "claim_slot_id": {}}
    any_item_binding = False

    for idx, item in enumerate(items):
        if not isinstance(item, dict) or "lane" not in item:
            reasons.append(f"lane_item_invalid:{idx}")
            lane_results.append((idx, {
                "slot_key": None,
                "lane": None,
                "manual_gate": True,
                "review_required": True,
                "notForAutoApply": True,
                "accepted": False,
                "gate_status": "invalid_lane_item",
            }, None))
            continue
        lane = item.get("lane")
        if lane == "C":
            gated = lane_c_gate(item)
            c_items.append(gated)
            lane_results.append((idx, gated, None))
        elif lane == "B":
            b_count += 1
            identity_valid, identity, id_reasons = _valid_item_identity(item)
            reasons.extend(f"{r}:{idx}" if not r.endswith(f":{idx}") else r for r in id_reasons)
            for field, value in identity.items():
                if not isinstance(value, str) or not value.strip():
                    continue
                if field == "slot_key" and not SLOT_KEY_RE.match(value):
                    continue
                if value in seen_items[field]:
                    reasons.append(f"duplicate_item_identity:{field}:{value}")
                else:
                    seen_items[field][value] = idx

            binding_present = any(k in item for k in ("object_id", "object_ids"))
            bound_ids = []
            binding_valid = True
            if binding_present:
                any_item_binding = True
                if "object_id" in item:
                    v = item.get("object_id")
                    if isinstance(v, str) and v.strip():
                        bound_ids.append(v)
                    else:
                        binding_valid = False
                        reasons.append(f"item_object_binding_invalid:{identity.get('slot_key') or idx}:object_id")
                if "object_ids" in item:
                    v = item.get("object_ids")
                    if isinstance(v, list) and v and all(isinstance(x, str) and x.strip() for x in v):
                        bound_ids.extend(v)
                    else:
                        binding_valid = False
                        reasons.append(f"item_object_binding_invalid:{identity.get('slot_key') or idx}:object_ids")
                if not bound_ids and binding_valid:
                    binding_valid = False
                    reasons.append(f"item_object_binding_invalid:{identity.get('slot_key') or idx}:empty")
            entry = {
                "idx": idx,
                "slot_key": identity.get("slot_key") if identity_valid else None,
                "closure_id": identity.get("closure_id") if identity_valid else None,
                "claim_slot_id": identity.get("claim_slot_id") if identity_valid else None,
                "identity_valid": identity_valid,
                "identity": (
                    identity["slot_key"],
                    identity["closure_id"],
                    identity["claim_slot_id"],
                ) if identity_valid else None,
                "binding_present": binding_present,
                "binding_valid": binding_valid,
                "bound_ids": bound_ids,
            }
            b_entries.append(entry)
            lane_results.append((idx, None, entry))
        elif lane == "A":
            reasons.append(f"lane_a_item_in_lane_b_batch:{item.get('slot_key')}")
            slot_key = item.get("slot_key") if isinstance(item.get("slot_key"), str) else None
            lane_results.append(
                (
                    idx,
                    {
                        "slot_key": slot_key,
                        "lane": "A",
                        "manual_gate": False,
                        "review_required": False,
                        "notForAutoApply": True,
                        "accepted": False,
                        "gate_status": "not_lane_b",
                    },
                    None,
                )
            )
        else:
            reasons.append(f"lane_invalid:{idx}:{lane!r}")
            lane_results.append(
                (
                    idx,
                    {
                        "slot_key": item.get("slot_key") if isinstance(item.get("slot_key"), str) else None,
                        "lane": str(lane),
                        "manual_gate": True,
                        "review_required": True,
                        "notForAutoApply": True,
                        "accepted": False,
                        "gate_status": "invalid_lane",
                    },
                    None,
                )
            )

    # Bind items to the actual result identity set (all missing/extra rejected).
    if any_item_binding:
        bound_seen = {}
        for entry in b_entries:
            label = entry["slot_key"] or f"idx{entry['idx']}"
            if not entry["binding_present"] or not entry["binding_valid"] or not entry["bound_ids"]:
                reasons.append(f"item_object_binding_missing:{label}")
            for oid in entry["bound_ids"]:
                if oid not in expected_set:
                    reasons.append(f"item_object_binding_unknown:{oid}")
                if oid in bound_seen:
                    reasons.append(f"item_object_binding_duplicate:{oid}")
                bound_seen[oid] = entry["idx"]
        for oid in expected_ids:
            if oid not in bound_seen:
                reasons.append(f"item_object_binding_missing:{oid}")

    if any_result_identity:
        item_triples = {e["identity"]: e for e in b_entries if e["identity"] is not None}
        result_triples = set()
        for rec in result_identities:
            if not rec["present"]:
                reasons.append(f"result_identity_missing:{rec['idx']}")
                continue
            if not rec["valid"] or rec["triple"] is None:
                reasons.append(f"result_identity_invalid:{rec['idx']}")
                continue
            triple = rec["triple"]
            result_triples.add(triple)
            if triple not in item_triples:
                reasons.append(f"result_identity_unknown:{rec['idx']}:{triple[0]}")
            if any_item_binding:
                oid = rec["object_id"]
                bound_entries = [e for e in b_entries if oid in (e.get("bound_ids") or [])]
                if not bound_entries:
                    reasons.append(f"result_identity_unbound:{rec['idx']}:{oid}")
                elif all(e["identity"] != triple for e in bound_entries):
                    reasons.append(f"result_identity_mismatch:{rec['idx']}:{oid}")
        for triple in item_triples:
            if triple not in result_triples:
                reasons.append(f"item_result_identity_missing:{triple[0]}")

    if not any_item_binding and not any_result_identity:
        if len(b_entries) != len(expected_ids):
            reasons.append(
                f"item_result_identity_count_mismatch:{len(b_entries)}:{len(expected_ids)}"
            )
        else:
            for i, entry in enumerate(b_entries):
                entry["bound_ids"] = [expected_ids[i]]

    if c_items:
        reasons.append("lane_c_manual_gate_required")
    if b_count == 0:
        reasons.append("no_lane_b_items")

    reasons = sorted(set(reasons))
    batch_accepted = not reasons
    final_results = []
    for entry in lane_results:
        if isinstance(entry, tuple):
            idx, payload, b_entry = entry
            if b_entry is not None:
                b_e = b_entry
                final_results.append(
                    (
                        idx,
                        {
                            "slot_key": b_e["slot_key"],
                            "closure_id": b_e["closure_id"],
                            "claim_slot_id": b_e["claim_slot_id"],
                            "lane": "B",
                            "manual_gate": False,
                            "review_required": False,
                            "notForAutoApply": False,
                            "accepted": batch_accepted and b_e["identity_valid"],
                            "gate_status": "batch_lane_b_acceptance",
                            "bound_object_ids": list(b_e.get("bound_ids") or []),
                        },
                    ),
                )
            else:
                final_results.append((idx, payload))
        else:
            # C item gated (kept in original form)
            final_results.append((len(final_results), entry))
    final_results.sort(key=lambda x: x[0])
    return {
        "schema": LANE_B_ACCEPT_SCHEMA,
        "batch_id": batch_manifest["batch_id"],
        "verification_scope": verification_scope,
        "batch_accepted": batch_accepted,
        "auto_apply_allowed": batch_accepted,
        "manual_gate_required": bool(c_items),
        "reasons": reasons,
        "checked_delta_object_ids": sorted(results_by_id),
        "expected_delta_object_ids": expected_ids,
        "lane_b_item_count": b_count,
        "lane_c_item_count": len(c_items),
        "item_results": [item for _, item in final_results],
    }


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def _read_jsonl_file(path) -> list:
    p = Path(path)
    out = []
    for line in p.read_text(encoding="utf-8").splitlines():
        if line.strip():
            out.append(json.loads(line))
    return out


def _print(obj) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True) + "\n")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="SOP v5 fast-lane scan/queue/manifest tools")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_scan = sub.add_parser("scan", help="scan 234 ledger slots + atlas P0 registers (no GPKG geometry)")
    p_scan.add_argument("--ledger", required=True)
    p_scan.add_argument("--atlas", default=None)
    p_scan.add_argument("--out", required=True)

    p_batch = sub.add_parser("batch-append", help="append a new immutable batch/delta manifest")
    p_batch.add_argument("--root", required=True)
    p_batch.add_argument("--spec", required=True)

    p_verify = sub.add_parser("batch-verify", help="verify append-only batch/delta chain")
    p_verify.add_argument("--root", required=True)

    p_sample = sub.add_parser("lane-a-sample", help="deterministic 5% Lane A sample")
    p_sample.add_argument("--input", required=True)
    p_sample.add_argument("--batch-manifest-sha256", required=True)

    args = ap.parse_args(argv)
    try:
        if args.cmd == "scan":
            result = scan_ledger(args.ledger, args.atlas)
            summary = write_scan_outputs(args.out, result)
            _print(summary)
            return 0
        if args.cmd == "batch-append":
            spec = read_json_file(args.spec)
            res = create_batch(
                args.root,
                base_pins=spec.get("base_pins"),
                delta_objects=spec.get("delta_objects"),
                reused_objects=spec.get("reused_objects", []),
                unchanged_scopes=spec.get("unchanged_scopes", []),
                result_root=spec.get("result_root"),
                batch_id=spec.get("batch_id"),
                created_at=spec.get("created_at"),
            )
            _print(res)
            return 0
        if args.cmd == "batch-verify":
            res = verify_batch_chain(args.root)
            _print(res)
            return 0 if res.get("ok") else 2
        if args.cmd == "lane-a-sample":
            items = _read_jsonl_file(args.input)
            _print(lane_a_sample(items, args.batch_manifest_sha256))
            return 0
    except ValidationError as exc:
        _print({"ok": False, "error_code": exc.code, "message": exc.message, "details": exc.details})
        return 3
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
