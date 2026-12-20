#!/usr/bin/env python3
"""Clean-checkout full trusted-root admin verify/publish/rollback regression.

Uses only the co-located synthetic fixture directory fixtures/admin_full_entry
and fake S3/HTTPS fixture transport; no cloud/F/Git writes, no real proposals or
credentials, no 52MB reads. The current checkout is selected by
CTAMAP_CURRENT_F_REPO or auto-detected from cwd/ancestors.
"""
from __future__ import annotations
import base64
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
SEED = HERE / "fixtures" / "admin_full_entry"


def find_repo() -> Path:
    env = os.environ.get("CTAMAP_CURRENT_F_REPO")
    if env:
        repo = Path(env).resolve()
        if not (repo / "web-next/tools/build_native_feature_patch.py").is_file():
            raise SystemExit("CTAMAP_CURRENT_F_REPO does not contain current producer CLI")
        return repo
    for base in [Path.cwd(), *HERE.parents]:
        if (base / "web-next/tools/build_native_feature_patch.py").is_file():
            return base.resolve()
    raise SystemExit("set CTAMAP_CURRENT_F_REPO to the current F checkout")


REPO = find_repo()
ADMIN = REPO / "web-next/tools/ctamap_admin_publish.py"
CAND_OPS = REPO / "web-next/tools/ctamap_native_publish_ops.py"
CAND_REPROJ = REPO / "web-next/tools/reproject_overlay.py"
CAND_CORE = REPO / "web-next/tools/search_history_core.py"
BUCKET = "ctamap-approval-fixture"
ENDPOINT = "https://0123456789abcdef0123456789abcdef.r2.cloudflarestorage.com"
ORIGIN = "https://www.shengshixian.com"
TOKEN = "ctap1_synthetic_fixture_credential_token_not_real_0001"


if "--fake-aws" in sys.argv:
    helper_path = os.environ.get("CTAMAP_FAKE_HELPER_PATH")
    if not helper_path:
        raise SystemExit("CTAMAP_FAKE_HELPER_PATH missing")
    spec = importlib.util.spec_from_file_location("ctamap_fake_aws_helper", helper_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    idx = sys.argv.index("--fake-aws")
    raise SystemExit(mod.fake_aws_main(sys.argv[idx + 1:]))


def sha_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical_json_bytes(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def load_admin_module():
    spec = importlib.util.spec_from_file_location("ctamap_admin_candidate_full_test", str(ADMIN))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def build_repo(dst: Path, f_repo: Path):
    files = {
        "web-next/tools/native_feature_update_plan.py": f_repo / "web-next/tools/native_feature_update_plan.py",
        "web-next/tools/build_native_feature_patch.py": f_repo / "web-next/tools/build_native_feature_patch.py",
        "web-next/tools/native_publication_binding.py": f_repo / "web-next/tools/native_publication_binding.py",
        "web-next/tools/ctamap_native_publish_ops.py": CAND_OPS,
        "web-next/tools/reproject_overlay.py": CAND_REPROJ,
        "web-next/tools/search_history_core.py": CAND_CORE,
        "web-next/server/native_features.py": f_repo / "web-next/server/native_features.py",
        "web-next/server/catalog.py": f_repo / "web-next/server/catalog.py",
        "web-next/local_paths.py": f_repo / "web-next/local_paths.py",
    }
    for rel, src in files.items():
        out = dst / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, out)
    if str(dst / "web-next/tools") not in sys.path:
        sys.path.insert(0, str(dst / "web-next/tools"))


def write_state(path: Path, root_bytes: bytes, manifest_bytes: bytes, active_sha: str, active_bytes: bytes):
    def obj(data: bytes):
        return {
            "bytes": base64.b64encode(data).decode("ascii"),
            "etag": '"' + hashlib.md5(data).hexdigest() + '"',
            "metadata": {},
        }

    current_bytes = canonical_json_bytes({
        "schema": "ctamap-native-feature-updates-v1",
        "generation": 1,
        "version": active_sha,
        "activatedVersions": [],
    })
    state = {
        "objects": {
            "native-features/index.json": obj(root_bytes),
            ".native-features-manifest.json": obj(manifest_bytes),
            f"native-features/updates/versions/{active_sha}.json": obj(active_bytes),
            "native-features/updates/current.json": obj(current_bytes),
        },
        "faults": [],
        "calls": [],
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")


def make_history_source(root: Path, root_sha: str):
    (root / "packages").mkdir(parents=True)
    manifest = {
        "schema": "ctamap.native-search-index-manifest.v1",
        "rootIndexSha256": root_sha,
        "updatedYears": [str(y) for y in range(1949, 2027)],
        "years": {},
    }
    rows_2000 = [
        {"featureId": "fixture-a", "code": "110101", "name": "夹具甲县", "level": "county",
         "provinceCode": "110000", "provinceName": "夹具省", "year": 2000, "kind": "市辖区"},
        {"featureId": "fixture-b", "code": "110102", "name": "夹具乙县", "level": "county",
         "provinceCode": "110000", "provinceName": "夹具省", "year": 2000, "kind": "市辖区"},
    ]
    for year in range(1949, 2027):
        rows = rows_2000 if year == 2000 else [{
            "featureId": f"auto-{year}", "code": "990000", "name": f"默认{year}县",
            "level": "county", "provinceCode": "110000", "provinceName": "夹具省",
            "year": year, "kind": "县",
        }]
        raw = canonical_json_bytes({"results": rows})
        path = root / "packages" / str(year) / "search.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
        levels = {lv: sum(1 for r in rows if r["level"] == lv) for lv in ("province", "prefecture", "county")}
        manifest["years"][str(year)] = {
            "key": f"packages/{year}/search.json", "bytes": len(raw), "sha256": sha_bytes(raw),
            "rows": len(rows), "levels": levels, "duplicateIds": 0,
        }
    raw = canonical_json_bytes(manifest)
    path = root / "search-index-manifest.json"
    path.write_bytes(raw)
    return path, sha_bytes(raw)


def make_fixture_case(case_root: Path, f_repo: Path, admin_mod, include_history: bool):
    fixture = case_root / "fixture"
    shutil.copytree(SEED, fixture)
    export_path = fixture / "export.json"
    local_path = fixture / "local-config.json"
    export = json.loads(export_path.read_text(encoding="utf-8"))
    local_cfg = json.loads(local_path.read_text(encoding="utf-8"))
    full_coverage = {
        "complete": True, "fullCoverage": True,
        "levels": ["province", "prefecture", "county"],
        "mode": "full", "notNationwide": False, "years": [2000],
    }
    root_doc = {
        "schemaVersion": 1, "format": "ctamap-native-features", "precision": "native",
        "simplified": False, "version": "fixture-root", "scope": "full-national",
        "fullCoverage": True, "overlay": None, "coverage": full_coverage,
        "years": {"2000": {"key": "native-features/index/2000.json", "bytes": 2, "sha256": "0" * 64}},
    }
    root_new = canonical_json_bytes(root_doc)
    root_sha = sha_bytes(root_new)
    manifest_doc = {
        "schemaVersion": 1, "format": "ctamap-native-features", "precision": "native",
        "simplified": False, "version": "fixture-root", "scope": "full-national",
        "fullCoverage": True, "overlay": None, "coverage": full_coverage,
        "entryIndex": {"key": "native-features/index.json", "bytes": len(root_new), "sha256": root_sha},
    }
    manifest_new = canonical_json_bytes(manifest_doc)
    manifest_sha = sha_bytes(manifest_new)
    base_version = sha_bytes(f"manifest:{manifest_sha}:root:{root_sha}".encode("utf-8"))

    parent_doc = {
        "schema": "ctamap-native-feature-updates-v1",
        "baseVersion": base_version,
        "parentVersion": None,
        "scopes": {},
    }
    parent_bytes = canonical_json_bytes(parent_doc)
    active_sha = sha_bytes(parent_bytes)
    (fixture / "sealed-source/parent-version.json").write_bytes(parent_bytes)

    local_cfg["base"]["root_index_sha256"] = root_sha
    local_cfg["base"]["manifest_sha256"] = manifest_sha
    local_cfg["base"]["parent_version"] = active_sha
    local_cfg["source"]["root"] = str((fixture / "sealed-source").resolve())
    local_cfg["source"]["files"]["parent-version.json"] = active_sha
    local_cfg["parent_guard"]["expected_base_version"] = base_version
    local_cfg["parent_guard"].pop("expected_parent_source_sha256", None)

    export["base"]["version"] = base_version
    export["base"]["root_version"] = base_version
    export["base"]["active_version"] = active_sha
    export_digest = sha_bytes(admin_mod.canonical_json(admin_mod.canonical_export_core(export)).encode("utf-8"))
    export["export_digest_sha256"] = export_digest
    export["provenance"]["export_digest_sha256"] = export_digest
    local_cfg["export_digest_sha256"] = export_digest

    if include_history:
        history_root = case_root / "history-source"
        history_manifest, history_sha = make_history_source(history_root, root_sha)
        local_cfg["history"] = {
            "source_root": str(history_root.resolve()),
            "source_manifest": str(history_manifest.resolve()),
            "source_manifest_sha256": history_sha,
            "version": "fixture-history-v1",
        }
    else:
        local_cfg.pop("history", None)

    export_path.write_text(json.dumps(export, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    local_path.write_text(json.dumps(local_cfg, ensure_ascii=False, separators=(",", ":"), sort_keys=True), encoding="utf-8")
    state_dir = case_root / "fake-state"
    write_state(state_dir / "state.json", root_new, manifest_new, active_sha, parent_bytes)
    return {
        "fixture": fixture, "export": export_path, "local_config": local_path,
        "state": state_dir, "root_sha": root_sha, "manifest_sha": manifest_sha,
        "base_version": base_version, "active_sha": active_sha,
    }


def run_admin(case, case_root: Path, repo: Path, stage: str, extra=None):
    work_root = case_root / "job-work"
    aws_cli_json = json.dumps([sys.executable, "-B", str(Path(__file__).resolve()), "--fake-aws"])
    argv = [
        sys.executable, "-I", "-B", str(ADMIN),
        "--schema", "ctamap.admin-publish-job.v1", "--job", "publish:topology:1",
        "--proposal", "1", "--version", "1", "--export-origin", ORIGIN,
        "--credential-stdin", "--local-config", str(case["local_config"]),
        "--work-root", str(work_root), "--repo", str(repo),
        "--bucket", BUCKET, "--endpoint-url", ENDPOINT,
        "--aws-cli-json", aws_cli_json, "--command-timeout", "60",
        "--stage", stage, "--fixture", "--fixture-export-file", str(case["export"]),
    ]
    if extra:
        argv += extra
    env = dict(os.environ)
    env["CTAMAP_FAKE_S3_STATE"] = str(case["state"])
    env["CTAMAP_FAKE_HELPER_PATH"] = str(REPO / "web-next/tools/test_ctamap_native_publish_ops.py")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.run(argv, input=(TOKEN + "\n").encode("utf-8"), stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, env=env, timeout=180, cwd=str(repo))
    out = proc.stdout.decode("utf-8", "replace").strip()
    err = proc.stderr.decode("utf-8", "replace").strip()
    payload = None
    for text in (out, err):
        if text:
            try:
                payload = json.loads(text)
                break
            except Exception:
                pass
    return {"rc": proc.returncode, "json": payload, "stdout": out, "stderr": err}


def run_ops_rollback(case, case_root: Path):
    work_dir = case_root / "ops-tmp"
    work_dir.mkdir(parents=True, exist_ok=True)
    aws_cli_json = json.dumps([sys.executable, "-B", str(Path(__file__).resolve()), "--fake-aws"])
    argv = [
        sys.executable, "-B", str(CAND_OPS), "rollback",
        "--bucket", BUCKET, "--endpoint-url", ENDPOINT,
        "--aws-cli", aws_cli_json, "--work-dir", str(work_dir),
        "--version-sha", case["active_sha"], "--apply",
    ]
    env = dict(os.environ)
    env["CTAMAP_FAKE_S3_STATE"] = str(case["state"])
    env["CTAMAP_FAKE_HELPER_PATH"] = str(REPO / "web-next/tools/test_ctamap_native_publish_ops.py")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
                          timeout=120, cwd=str(REPO))
    out = proc.stdout.decode("utf-8", "replace").strip()
    err = proc.stderr.decode("utf-8", "replace").strip()
    payload = None
    for text in (out, err):
        if text:
            try:
                payload = json.loads(text)
                break
            except Exception:
                pass
    return {"rc": proc.returncode, "json": payload, "stdout": out, "stderr": err}


def main():
    f_repo = REPO
    admin_mod = load_admin_module()
    result = {
        "schema": "ctamap.admin_full_trusted_root_entry_regression.v1",
        "candidate": {
            "admin": {"path": str(ADMIN), "sha256": sha_bytes(ADMIN.read_bytes())},
            "ops": {"path": str(CAND_OPS), "sha256": sha_bytes(CAND_OPS.read_bytes())},
            "reproject": {"path": str(CAND_REPROJ), "sha256": sha_bytes(CAND_REPROJ.read_bytes())},
        },
        "pinned_current_f_source": {
            "server/native_features.py": sha_bytes((f_repo / "web-next/server/native_features.py").read_bytes().replace(b"\r\n", b"\n")),
            "tools/build_native_feature_patch.py": sha_bytes((f_repo / "web-next/tools/build_native_feature_patch.py").read_bytes().replace(b"\r\n", b"\n")),
        },
        "checks": {},
    }
    with tempfile.TemporaryDirectory(prefix="ctamap-admin-full-entry-") as td:
        root = Path(td).resolve()
        repo = root / "repo"
        build_repo(repo, f_repo)
        # Positive: genuine full trusted root + legal history config -> verify then publish.
        pos_root = root / "positive"
        pos = make_fixture_case(pos_root, f_repo, admin_mod, include_history=True)
        verify = run_admin(pos, pos_root, repo, "verify")
        assert verify["rc"] == 0 and verify["json"].get("ok") is True, verify
        vp = verify["json"]
        receipt = vp.get("receipt") or {}
        hist = (receipt.get("checks") or {}).get("history_overlay") or {}
        assert hist.get("ok") is True and len(hist.get("activeVersion") or "") == 64, hist
        assert hist.get("rootIndexSha256") == pos["root_sha"]
        assert hist.get("baseVersion") == pos["base_version"]
        assert "--history-source-root" in json.dumps(vp.get("commands") or {})
        plan_sha = vp["dry_run_plan_sha256"]
        publish = run_admin(pos, pos_root, repo, "publish", ["--cloud-workstation", "--publish-plan-sha256", plan_sha])
        assert publish["rc"] == 0 and publish["json"].get("ok") is True, publish
        pp = publish["json"]
        pr = pp.get("receipt") or {}
        phist = (pr.get("checks") or {}).get("history_overlay") or {}
        assert pp.get("status") == "approved_pending_publish" and pp.get("stage") == "publish_pending_readback"
        assert phist.get("ok") is True and phist.get("activeVersion") == hist.get("activeVersion")
        assert (phist.get("readback") or {}).get("readback_count") == 2, phist
        state_after = json.loads((pos["state"] / "state.json").read_text(encoding="utf-8"))
        overlay_keys = [k for k in state_after["objects"] if "/overlays/" in k]
        assert any(k.endswith(f"/overlays/{hist['activeVersion']}.json") for k in overlay_keys), overlay_keys
        assert any(k.endswith(f"/overlays/{hist['activeVersion']}.meta.json") for k in overlay_keys), overlay_keys
        # Actual local rollback via ops CLI: restore empty-scopes base snapshot, retain overlay/meta, no deletes.
        rollback = run_ops_rollback(pos, pos_root)
        assert rollback["rc"] == 0 and rollback["json"].get("ok") is True, rollback
        rb = rollback["json"]
        rb_hist = rb.get("history_overlay") or {}
        assert rb_hist.get("required") is False and rb_hist.get("reason") == "empty_scopes_base_snapshot", rb_hist
        state_rb = json.loads((pos["state"] / "state.json").read_text(encoding="utf-8"))
        current_after = json.loads(base64.b64decode(state_rb["objects"]["native-features/updates/current.json"]["bytes"]).decode("utf-8"))
        assert current_after["version"] == pos["active_sha"], current_after
        overlay_keys_after = [k for k in state_rb["objects"] if "/overlays/" in k]
        assert set(overlay_keys_after) == set(overlay_keys), (overlay_keys_after, overlay_keys)
        result["checks"]["positive_full_admin_verify_publish"] = {
            "verifyRc": verify["rc"], "publishRc": publish["rc"],
            "status": pp.get("status"), "stage": pp.get("stage"),
            "rootSha": pos["root_sha"], "baseVersion": pos["base_version"],
            "activeVersion": hist["activeVersion"], "overlayKeys": overlay_keys,
            "historyOverlayPresent": True, "commandsContainHistory": True,
            "trustedRollback": {
                "rc": rollback["rc"], "ok": rb.get("ok"),
                "historyOverlayRequired": rb_hist.get("required"),
                "historyOverlayReason": rb_hist.get("reason"),
                "currentRestored": current_after["version"] == pos["active_sha"],
                "overlayObjectsRetained": set(overlay_keys_after) == set(overlay_keys),
                "noOverlayDeletes": not any(c.get("op") == "delete-object" and "/overlays/" in (c.get("key") or "") for c in state_rb.get("calls", [])),
            },
        }

        # Negative: same full trusted root but missing history config must not activate.
        neg_root = root / "negative"
        neg = make_fixture_case(neg_root, f_repo, admin_mod, include_history=False)
        verify_neg = run_admin(neg, neg_root, repo, "verify")
        # For fixture-mode admin verify, dry-run may be allowed; publish must fail closed at trusted full root.
        if verify_neg["rc"] == 0 and verify_neg["json"].get("ok") is True:
            plan_sha_neg = verify_neg["json"]["dry_run_plan_sha256"]
            publish_neg = run_admin(neg, neg_root, repo, "publish", ["--cloud-workstation", "--publish-plan-sha256", plan_sha_neg])
            assert publish_neg["rc"] != 0 and publish_neg["json"].get("ok") is False, publish_neg
            err = publish_neg["json"].get("error") or {}
            assert err.get("code") in ("history_overlay_args_required", "history_overlay_required"), err
            neg_error = err
        else:
            err = verify_neg["json"].get("error") or {}
            assert err.get("code") in ("history_overlay_args_required", "history_overlay_required"), verify_neg
            neg_error = err
        neg_state = json.loads((neg["state"] / "state.json").read_text(encoding="utf-8"))
        current = json.loads(base64.b64decode(neg_state["objects"]["native-features/updates/current.json"]["bytes"]).decode("utf-8"))
        assert current["version"] == neg["active_sha"] and current["generation"] == 1, current
        assert not any("/overlays/" in k for k in neg_state["objects"])
        result["checks"]["negative_full_admin_missing_history_rejected"] = {
            "errorCode": neg_error.get("code"), "currentUnchanged": True,
            "noOverlayObjects": True,
        }
    print(json.dumps({"ok": True, "checks": result["checks"], "candidate": result["candidate"]}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
