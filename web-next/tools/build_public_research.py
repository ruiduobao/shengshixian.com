#!/usr/bin/env python3
"""Build and anchor-check the public-safe research manifest projection.

The version-controlled allowlist is the authorization fixed point.  Only the
explicitly whitelisted fields/statuses of the already-published desensitized
summary are projected; internal research manifests are never read.  The
separate public lock pins these public files and records the allowlist digest,
so a runtime lock cannot self-expand the authorized scope.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path

NAMES = ["identity", "topology", "timeline", "attributes"]
ALL_ORDER = ["identity", "topology", "timeline", "attributes", "index"]

DEFAULT_ALLOWLIST_REL = Path("web-next/research-public/allowlist.json")
DEFAULT_OUTPUT_REL = Path("web-next/research-public")
DEFAULT_LOCK_REL = Path("web-next/research-public-lock.json")
DEFAULT_SUMMARY_REL = Path(
    "tools/web-next-integration/topology-findings-disposition-public-aggregate-20261218/aggregate_v2.json"
)

# Detection-only predicates, written in readable literal form so reviewers can
# audit them. They are matched only against generated public artifacts/lock
# text (never copied into output); detector source is outside the public-
# artifact leak scan scope. Broad domain words such as "maritime" are not
# public-authorization leak terms and are deliberately not listed here.
PRIVATE_PATH_PATTERNS = (
    re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:[\\/]"),
    re.compile(r"\\\\[A-Za-z0-9_.-]+\\"),
    re.compile(r"地理所"),
    re.compile(r"Administrator", re.IGNORECASE),
    re.compile(r"(?i)(?:^|[\\/])(?:Users|home)[\\/][A-Za-z0-9_.-]+"),
)
PUBLIC_LEAK_MARKERS = (
    "research-main",
    "candidate",
    "not_approved",
    "reviewable",
    "research_internal",
    "island_overlay",
)
DEFAULT_FORBIDDEN_MARKERS = list(PUBLIC_LEAK_MARKERS)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical_digest(doc: dict) -> str:
    base = {key: value for key, value in doc.items() if key != "content_sha256"}
    raw = json.dumps(
        base, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return sha256_bytes(raw)


def with_digest(body: dict) -> dict:
    doc = dict(body)
    doc["content_sha256"] = canonical_digest(doc)
    return doc


def serialize(doc: dict) -> str:
    return json.dumps(doc, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def text_forbidden_reasons(text: str, markers: list[str]) -> list[str]:
    reasons = []
    lowered = text.lower()
    for marker in markers:
        if marker.lower() in lowered:
            reasons.append("forbidden_marker:" + marker)
    for pattern in PRIVATE_PATH_PATTERNS:
        if pattern.search(text):
            reasons.append("private_path_pattern:" + pattern.pattern[:32])
    return reasons


def build_expected(allowlist_path: Path, summary_path: Path):
    allowlist_bytes = allowlist_path.read_bytes()
    allowlist = json.loads(allowlist_bytes.decode("utf-8"))
    if allowlist.get("schema") != "ctamap.research_manifest.public_allowlist.v1":
        raise ValueError("allowlist schema unsupported")
    if allowlist.get("version") != 1:
        raise ValueError("allowlist version unsupported")
    forbidden = list(allowlist.get("forbidden_markers") or DEFAULT_FORBIDDEN_MARKERS)

    summary_bytes = summary_path.read_bytes()
    auth_summary = allowlist["authorized_summary"]
    summary_lf_bytes = summary_bytes.replace(b"\r\n", b"\n")
    if sha256_bytes(summary_bytes) == auth_summary["sha256"]:
        if len(summary_bytes) != int(auth_summary["bytes"]):
            raise ValueError("authorized summary size mismatch")
    elif (
        auth_summary.get("sha256_lf")
        and sha256_bytes(summary_lf_bytes) == auth_summary["sha256_lf"]
    ):
        if b"\r" in summary_lf_bytes:
            raise ValueError("authorized summary contains lone CR")
        if (
            auth_summary.get("bytes_lf") is not None
            and len(summary_lf_bytes) != int(auth_summary["bytes_lf"])
        ):
            raise ValueError("authorized summary LF size mismatch")
    else:
        raise ValueError("authorized summary sha mismatch")
    summary = json.loads(summary_lf_bytes.decode("utf-8"))
    if summary.get("schema") != auth_summary["schema"]:
        raise ValueError("authorized summary schema mismatch")

    summary_public = {
        key: summary[key]
        for key in auth_summary["allowed_fields"]
        if key in summary
    }
    counts_keys = set(allowlist["allowed_summary_counts_keys"])
    elig_statuses = set(allowlist["allowed_eligibility_statuses"])
    for part_name, part in (summary_public.get("counts") or {}).items():
        if not isinstance(part, dict):
            continue
        unknown = set(part) - counts_keys
        if unknown:
            raise ValueError(
                f"summary counts key not allowed in {part_name}: {sorted(unknown)}"
            )
        eligibility = part.get("current_eligibility")
        if isinstance(eligibility, dict):
            unknown_elig = set(eligibility) - elig_statuses
            if unknown_elig:
                raise ValueError(
                    "summary eligibility status not allowed: "
                    + str(sorted(unknown_elig))
                )

    scope_cfg = allowlist["public_scope"]
    authorized_categories = [c for c in NAMES if c in (scope_cfg.get("authorized_categories") or [])]
    unknown_categories = set(scope_cfg.get("authorized_categories") or []) - set(NAMES)
    if unknown_categories:
        raise ValueError("allowlist authorized category invalid")
    authorized_item_ids = scope_cfg.get("authorized_item_ids") or {}
    if set(authorized_item_ids) - set(NAMES):
        raise ValueError("allowlist authorized_item_ids category invalid")
    if any(scope_cfg.get("authorized_item_ids", {}).get(c) for c in NAMES):
        raise ValueError("itemized public entries are not authorized in this allowlist")

    auth_summary_public = {
        "allowed_fields": auth_summary["allowed_fields"],
        "schema": auth_summary["schema"],
        "sha256": auth_summary["sha256"],
        "summary": summary_public,
    }
    available_scope = {
        "authorized_categories": authorized_categories,
        "authorized_item_ids": {
            cat: sorted(authorized_item_ids[cat])
            for cat in NAMES
            if authorized_item_ids.get(cat)
        },
        "itemized_notices": "explicit_allowlist_only",
        "status_note": scope_cfg["status_note"],
        "unauthorized_categories": [c for c in NAMES if c not in authorized_categories],
        "unavailable": scope_cfg["unavailable"],
    }
    public_scope = {
        "allowlist_version": allowlist["version"],
        "authorized_summary": auth_summary_public,
        "available_scope": available_scope,
        "schema": "ctamap.research_manifest.public_scope.v1",
        "scope_years": scope_cfg["years"],
        "status": scope_cfg["status"],
    }

    doc_scope = allowlist["document_scope"]
    category_docs = {}
    category_raw = {}
    for name in NAMES:
        body = {
            "category": name,
            "public_scope": {
                "authorized": name in authorized_categories,
                "item_count": 0,
                "schema": "ctamap.research_manifest.public_scope.v1",
                "status": scope_cfg["status"],
            },
            "reviewed_items": [],
            "schema": "ctamap.research_manifest.category.v1",
            "scope": doc_scope,
        }
        doc = with_digest(body)
        category_docs[name] = doc
        category_raw[name] = serialize(doc).encode("utf-8")
    index_doc = with_digest(
        {
            "category_manifests": {
                name: {
                    "filename": f"research_manifest.{name}.json",
                    "generated": True,
                    "sha256": category_docs[name]["content_sha256"],
                }
                for name in NAMES
            },
            "public_scope": public_scope,
            "schema": "ctamap.research_manifest.index.v1",
            "scope": doc_scope,
        }
    )
    docs = dict(category_docs)
    docs["index"] = index_doc
    docs_raw = dict(category_raw)
    docs_raw["index"] = serialize(index_doc).encode("utf-8")

    files_meta = {}
    for name in ALL_ORDER:
        raw = docs_raw[name]
        files_meta[name] = {
            "bytes": len(raw),
            "contentSha256": docs[name]["content_sha256"],
            "fileSha256": sha256_bytes(raw),
            "lineEndings": "LF",
            "material": f"research_manifest.{name}.json",
        }
    public_lock = {
        "authorization": {
            "allowlist_schema": allowlist["schema"],
            "allowlist_sha256": sha256_bytes(allowlist_bytes),
            "allowlist_version": allowlist["version"],
            "authorized_categories": authorized_categories,
            "authorized_item_ids": {
                cat: sorted(authorized_item_ids[cat])
                for cat in NAMES
                if authorized_item_ids.get(cat)
            },
            "status": scope_cfg["status"],
            "summary_schema": auth_summary["schema"],
            "summary_sha256": auth_summary["sha256"],
        },
        "files": files_meta,
        "indexCategorySha256": {
            name: category_docs[name]["content_sha256"] for name in NAMES
        },
        "schema": "ctamap.research_manifest.public_lock.v1",
        "scope": "public_allowlist_only",
        "version": 1,
    }
    lock_text = serialize(public_lock)
    if text_forbidden_reasons(lock_text, forbidden):
        raise ValueError("forbidden marker or private path in public lock")
    for name in ALL_ORDER:
        text = docs_raw[name].decode("utf-8")
        if text_forbidden_reasons(text, forbidden):
            raise ValueError(f"forbidden marker or private path in public doc {name}")
    return {
        "allowlist": allowlist,
        "allowlist_bytes": allowlist_bytes,
        "docs_raw": docs_raw,
        "lock_bytes": lock_text.encode("utf-8"),
        "lock": public_lock,
    }


def verify_committed_anchor(
    repo_root: Path,
    allowlist_path: Path | None = None,
    summary_path: Path | None = None,
    output_dir: Path | None = None,
    lock_path: Path | None = None,
) -> list[str]:
    repo_root = Path(repo_root)
    allowlist_path = Path(allowlist_path) if allowlist_path else repo_root / DEFAULT_ALLOWLIST_REL
    output_dir = Path(output_dir) if output_dir else repo_root / DEFAULT_OUTPUT_REL
    lock_path = Path(lock_path) if lock_path else repo_root / DEFAULT_LOCK_REL
    errors: list[str] = []
    if not allowlist_path.is_file():
        return ["allowlist_missing"]
    try:
        allowlist = json.loads(allowlist_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [f"allowlist_unreadable:{exc}"]
    if summary_path is None:
        rel = (allowlist.get("authorized_summary") or {}).get("repo_relative_path")
        if not rel:
            return ["summary_path_missing_in_allowlist"]
        summary_path = repo_root / rel
    summary_path = Path(summary_path)
    if not summary_path.is_file():
        return ["authorized_summary_missing"]
    try:
        expected = build_expected(allowlist_path, summary_path)
    except Exception as exc:
        return [f"public_projection_invalid:{exc}"]

    allowlist_bytes = expected["allowlist_bytes"]
    allowlist_sha = sha256_bytes(allowlist_bytes)
    scope_cfg = expected["allowlist"]["public_scope"]
    expected_categories = [
        c for c in NAMES if c in (scope_cfg.get("authorized_categories") or [])
    ]
    expected_item_ids = {
        cat: sorted((scope_cfg.get("authorized_item_ids") or {}).get(cat, []))
        for cat in NAMES
        if (scope_cfg.get("authorized_item_ids") or {}).get(cat)
    }
    if not lock_path.is_file():
        errors.append("public_lock_missing")
    else:
        try:
            lock = json.loads(lock_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            errors.append(f"public_lock_unreadable:{exc}")
            lock = None
        if isinstance(lock, dict):
            auth = lock.get("authorization") or {}
            if auth.get("allowlist_sha256") != allowlist_sha:
                errors.append("authorization_denied:lock_allowlist_sha_mismatch")
            if auth.get("authorized_categories") != expected_categories:
                errors.append("authorization_denied:lock_authorized_categories_mismatch")
            if auth.get("authorized_item_ids") != expected_item_ids:
                errors.append("authorization_denied:lock_authorized_item_ids_mismatch")
            if auth.get("summary_sha256") != expected["allowlist"]["authorized_summary"]["sha256"]:
                errors.append("authorization_denied:lock_summary_sha_mismatch")
            if lock_path.read_bytes() != expected["lock_bytes"]:
                errors.append("lock_bytes_mismatch")
    for name in ALL_ORDER:
        p = output_dir / f"research_manifest.{name}.json"
        if not p.is_file():
            errors.append("public_doc_missing:" + name)
        elif p.read_bytes() != expected["docs_raw"][name]:
            errors.append("public_doc_bytes_mismatch:" + name)
    return errors


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="Build or check the public-safe research manifest projection."
    )
    ap.add_argument("--repo-root", default=str(Path(__file__).resolve().parents[2]))
    ap.add_argument("--allowlist", default=None)
    ap.add_argument("--summary", default=None)
    ap.add_argument("--output-dir", default=None)
    ap.add_argument("--lock-file", default=None)
    ap.add_argument("--check", action="store_true")
    args = ap.parse_args(argv)

    repo_root = Path(args.repo_root)
    allowlist_path = Path(args.allowlist) if args.allowlist else repo_root / DEFAULT_ALLOWLIST_REL
    allowlist = json.loads(allowlist_path.read_text(encoding="utf-8"))
    if args.summary:
        summary_path = Path(args.summary)
    else:
        summary_path = repo_root / allowlist["authorized_summary"]["repo_relative_path"]
    output_dir = Path(args.output_dir) if args.output_dir else repo_root / DEFAULT_OUTPUT_REL
    lock_path = Path(args.lock_file) if args.lock_file else repo_root / DEFAULT_LOCK_REL

    if args.check:
        errors = verify_committed_anchor(
            repo_root, allowlist_path, summary_path, output_dir, lock_path
        )
        payload = {
            "ok": not errors,
            "authorization": (
                "denied"
                if any(e.startswith("authorization_denied:") for e in errors)
                else "allowed"
            ),
            "errors": errors,
            "allowlist_sha256": sha256_bytes(allowlist_path.read_bytes()),
            "public_lock_sha256": (
                sha256_bytes(lock_path.read_bytes()) if lock_path.is_file() else None
            ),
        }
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
        return 0 if not errors else 1

    expected = build_expected(allowlist_path, summary_path)
    output_dir.mkdir(parents=True, exist_ok=True)
    for name in ALL_ORDER:
        (output_dir / f"research_manifest.{name}.json").write_bytes(expected["docs_raw"][name])
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.write_bytes(expected["lock_bytes"])
    print(
        json.dumps(
            {
                "ok": True,
                "allowlist_sha256": sha256_bytes(expected["allowlist_bytes"]),
                "public_lock_sha256": sha256_bytes(expected["lock_bytes"]),
                "files": {
                    name: expected["lock"]["files"][name]["fileSha256"]
                    for name in ALL_ORDER
                },
            },
            ensure_ascii=False,
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
