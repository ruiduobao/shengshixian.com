#!/usr/bin/env python3
"""Clean-checkout synthetic regression for current build_native_feature_patch.py CLI.

Uses only 17 small synthetic fixture files under ./fixtures (tiny GPKG/SQLite
produced for the archived producer test contract plus one JS canonical-string
helper) and writes all outputs under TemporaryDirectory. The current F checkout
is selected by CTAMAP_CURRENT_F_REPO or auto-detected from cwd/ancestors that
contain web-next/tools/build_native_feature_patch.py; no private work paths or
old tool/server copies are used. Fixture data is synthetic test-only; no real
production data or publishable sources are included.
"""
from __future__ import annotations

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
FIX = HERE / "fixtures"
DATA = FIX / "data"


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
TOOL = REPO / "web-next" / "tools" / "build_native_feature_patch.py"
SERVER_NF = REPO / "web-next" / "server" / "native_features.py"
PRODUCER_NF = TOOL
BINDING_PY = REPO / "web-next" / "tools" / "native_publication_binding.py"
JS = FIX / "stable_stringify_check.mjs"
OUT = None
_TEMP_ROOT = None
BASE_VERSION = "a" * 64
ROOT_SHA = "1" * 64
MANIFEST_SHA = "2" * 64
sys.dont_write_bytecode = True

FID1 = "ctamap|2000|county|110101|东城区"
FID2 = "ctamap|2000|county|130102|桥东区"
FID3_OLD = "ctamap|2000|county|320102|甲区"
FID4 = "ctamap|2000|county|330102|丙区"
FID5 = "ctamap|2000|county|430102|丁区"
FID6 = "ctamap|2000|county|990001|unicode-decimal"
FID2001 = "ctamap|2001|county|110101|东城区"


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def snapshot_tree(path: Path):
    return {
        str(p.relative_to(path)).replace("\\", "/"): sha256(p.read_bytes())
        for p in sorted(path.rglob("*"))
        if p.is_file()
    }


def runtime_paths_file():
    example = json.loads((REPO / "web-next" / "runtime" / "paths.example.json").read_text(encoding="utf-8"))
    paths = {}
    for key in example:
        if key == "CTAMAP_CATALOG":
            paths[key] = str(DATA / "catalog_base.sqlite")
        else:
            paths[key] = str(DATA)
    OUT.mkdir(parents=True, exist_ok=True)
    path = OUT / "runtime-paths.local.json"
    path.write_text(json.dumps(paths, ensure_ascii=False, sort_keys=True), encoding="utf-8")
    return path


def run_cli(verified: str, out_name: str, extra=()):
    out_dir = OUT / out_name
    cmd = [
        sys.executable, "-B", str(TOOL),
        "--verified-list", str(FIX / verified),
        "--out", str(out_dir),
        "--catalog", str(DATA / "catalog_base.sqlite"),
        "--next-catalog", str(DATA / "catalog_next.sqlite"),
        "--base-dir", str(DATA / "base"),
        "--next-dir", str(DATA / "next"),
        "--base-version", BASE_VERSION,
        "--base-root-index-sha256", ROOT_SHA,
        "--base-manifest-sha256", MANIFEST_SHA,
        *extra,
    ]
    env = dict(os.environ)
    env["CTAMAP_PATHS_FILE"] = str(runtime_paths_file())
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.run(cmd, capture_output=True, timeout=90, env=env)
    stdout = proc.stdout.decode("utf-8")
    stderr = proc.stderr.decode("utf-8")
    return proc.returncode, stdout, stderr, out_dir


def parse_summary(stdout: str):
    return json.loads(stdout)


def parse_error(stderr: str):
    line = stderr.strip().splitlines()[-1]
    return json.loads(line)


def find_version_file(out_dir: Path):
    versions = sorted((out_dir / "native-features" / "updates" / "versions").glob("*.json"))
    assert len(versions) == 1, versions
    return versions[0]


def load_json_file(path: Path):
    return json.loads(path.read_bytes().decode("utf-8"))


def verify_standalone_package(out_dir: Path, summary: dict, extra_roots=()):
    def resolve(key):
        for root in (out_dir, *extra_roots):
            path = root / key
            if path.is_file():
                return path
        raise AssertionError(f"missing referenced object {key}")

    version_path = find_version_file(out_dir)
    version_bytes = version_path.read_bytes()
    version_sha = sha256(version_bytes)
    assert version_path.stem == version_sha
    assert summary["version"] == {
        "key": f"native-features/updates/versions/{version_sha}.json",
        "bytes": len(version_bytes),
        "sha256": version_sha,
    }
    version = load_json_file(version_path)
    assert version["schema"] == "ctamap-native-feature-updates-v1"
    assert version["baseVersion"] == BASE_VERSION
    assert "digest" not in version and "sha256" not in version
    for scope_key, ref in version["scopes"].items():
        mpath = resolve(ref["key"])
        mbytes = mpath.read_bytes()
        assert len(mbytes) == ref["bytes"] and sha256(mbytes) == ref["sha256"]
        assert mpath.stem == ref["sha256"]
        manifest = load_json_file(mpath)
        assert manifest["schema"] == "ctamap-native-feature-update-manifest-v1"
        assert manifest["base"] == {
            "baseVersion": BASE_VERSION,
            "rootIndexSha256": ROOT_SHA,
            "manifestSha256": MANIFEST_SHA,
        }
        year, level = scope_key.split("/")
        assert manifest["year"] == int(year) and manifest["level"] == level
        seen = set()
        for item in manifest["patches"]:
            assert item["featureId"] not in seen
            seen.add(item["featureId"])
            assert item["key"] == (
                f"native-features/patches/{year}/{level}/{item['patchId']}.json"
            )
            ppath = resolve(item["key"])
            pbytes = ppath.read_bytes()
            assert len(pbytes) == item["bytes"]
            assert sha256(pbytes) == item["sha256"] == item["patchId"]
            assert ppath.stem == item["patchId"]
            patch = load_json_file(ppath)
            assert "patchId" not in patch
            assert patch["schema"] == "ctamap-native-feature-patch-v1"
            assert patch["featureId"] == item["featureId"]
            assert patch["sourceTable"] == item["sourceTable"] == f"T{year}_{level}"
            assert patch["sourceFid"] == item["sourceFid"]
            assert patch["baseFeatureSha256"] == item["baseFeatureSha256"]
            assert set(patch["from"]) == {"provinceCode", "bbox", "featureSha256"} if patch["from"] else patch["from"] is None
            if patch["to"] is not None:
                assert set(patch["to"]) == {
                    "provinceCode", "bbox", "featureSha256", "feature",
                }
                feature = patch["to"]["feature"]
                assert set(feature["properties"]) == {
                    "featureId", "code", "name", "level",
                    "provinceCode", "provinceName", "year", "kind",
                }
                assert feature["properties"]["featureId"] == patch["featureId"]
            if patch["from"] is not None:
                assert item["fromProvince"] == patch["from"]["provinceCode"]
                assert item["oldBBox"] == patch["from"]["bbox"]
            else:
                assert item["fromProvince"] is None and item["oldBBox"] is None
            if patch["to"] is not None:
                assert item["toProvince"] == patch["to"]["provinceCode"]
                assert item["newBBox"] == patch["to"]["bbox"]
            else:
                assert item["toProvince"] is None and item["newBBox"] is None
            assert item["review"] == ({"fixture": True} if summary["fixture"] else item["review"])
    # All summary object pins match actual files (standalone package has no reused external objects).
    for obj in summary["objects"]:
        if obj["reused"]:
            continue
        raw = (out_dir / obj["key"]).read_bytes()
        assert len(raw) == obj["bytes"] and sha256(raw) == obj["sha256"]
    return version, version_sha


def test_full_and_non_overwrite():
    before = snapshot_tree(DATA)
    rc, stdout, stderr, out_dir = run_cli("verified-list.full.json", "full")
    assert rc == 0, (rc, stderr)
    summary = parse_summary(stdout)
    assert summary["fixture"] is True
    assert summary["parentVersion"] is None
    version, version_sha = verify_standalone_package(out_dir, summary)
    manifest_ref = version["scopes"]["2000/county"]
    manifest = load_json_file(out_dir / manifest_ref["key"])
    assert len(manifest["patches"]) == 5
    by_id = {item["featureId"]: item for item in manifest["patches"]}

    patch1 = load_json_file(out_dir / by_id[FID1]["key"])
    assert patch1["sourceFid"] == {"base": 1, "next": 1}
    assert by_id[FID1]["op"] == "update"
    assert patch1["from"]["bbox"] != patch1["to"]["bbox"]
    # Self-approval in target JSON was ignored; fixture marker remained.
    assert by_id[FID1]["review"] == {"fixture": True}
    assert any(w["code"] == "ignored_target_self_approval" for w in summary["warnings"])

    patch2 = load_json_file(out_dir / by_id[FID2]["key"])
    assert by_id[FID2]["op"] == "update"
    assert patch2["from"]["provinceCode"] == "130000"
    assert patch2["to"]["provinceCode"] == "120000"
    assert by_id[FID2]["fromProvince"] == "130000"
    assert by_id[FID2]["toProvince"] == "120000"
    assert patch2["baseFeatureSha256"] == patch2["from"]["featureSha256"]

    patch3 = load_json_file(out_dir / by_id[FID3_OLD]["key"])
    assert by_id[FID3_OLD]["op"] == "delete"
    assert patch3["sourceFid"] == {"base": 3, "next": None}
    assert patch3["to"] is None and by_id[FID3_OLD]["newBBox"] is None
    reuse_warnings = [w for w in summary["warnings"] if w["code"] == "fid_reuse_detected"]
    assert len(reuse_warnings) == 1 and reuse_warnings[0]["baseFid"] == 3

    patch5 = load_json_file(out_dir / by_id[FID5]["key"])
    assert by_id[FID5]["op"] == "add"
    assert patch5["sourceFid"] == {"base": None, "next": 5}
    assert patch5["from"] is None and patch5["baseFeatureSha256"] is None
    assert by_id[FID5]["oldBBox"] is None

    # Decimal / Unicode / negative-zero case, plus Node stableStringify parity.
    patch6_path = out_dir / by_id[FID6]["key"]
    patch6_bytes = patch6_path.read_bytes()
    patch6 = json.loads(patch6_bytes.decode("utf-8"))
    feature = patch6["to"]["feature"]
    props = feature["properties"]
    assert "𠮷" in props["name"] and "\u2028" in props["name"]
    coords0 = feature["geometry"]["coordinates"][0]
    assert coords0[0][0] == 0.0000001
    assert coords0[1][0] == 116.1234567895
    assert b"1e-7" in patch6_bytes and b"1e-07" not in patch6_bytes
    assert b"-0" not in patch6_bytes  # negative zero canonicalizes to 0
    node = subprocess.run(
        ["node", str(JS), "feature", str(patch6_path)],
        capture_output=True, timeout=30, check=True,
    )
    node_out = json.loads(node.stdout.decode("utf-8"))
    assert node_out["featureSha256"] == patch6["to"]["featureSha256"]
    assert node_out["canonical"].encode("utf-8") in patch6_bytes

    # Number encoding parity with ECMAScript JSON.stringify.
    samples = [
        1.0, 1e-7, 1e-6, 1e-5, 0.0, -0.0, 0.1, 0.123456789012345,
        116.12345678901234, 116.1234567895, 39.987654321,
        1e21, 1e20, 1e16, 1e15, 1e-21, 5e-324, 1.23e20, -1.5e-7,
    ]
    if str(TOOL.parent) not in sys.path:
        sys.path.insert(0, str(TOOL.parent))
    spec = importlib.util.spec_from_file_location("bnfp_tool", str(TOOL))
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    node_numbers = subprocess.run(
        ["node", str(JS), "numbers", json.dumps(samples)],
        capture_output=True, timeout=30, check=True,
    )
    js_strings = json.loads(node_numbers.stdout.decode("utf-8"))
    py_strings = [tool._js_number(value) for value in samples]
    assert py_strings == js_strings, list(zip(samples, py_strings, js_strings))

    # Repeated execution of the same version into a fresh empty output yields byte-identical objects/summary.
    rc_rep, stdout_rep, stderr_rep, repeat_dir = run_cli("verified-list.full.json", "full-repeat")
    assert rc_rep == 0, (rc_rep, stderr_rep)
    assert parse_summary(stdout_rep) == summary
    assert snapshot_tree(repeat_dir) == snapshot_tree(out_dir)

    # Second run into same non-empty output must fail without changing bytes.
    original = snapshot_tree(out_dir)
    rc2, stdout2, stderr2, _ = run_cli("verified-list.full.json", "full")
    assert rc2 == 2 and stdout2 == ""
    assert parse_error(stderr2)["error"] == "output_not_empty"
    assert snapshot_tree(out_dir) == original
    assert snapshot_tree(DATA) == before
    print("PASS full/non-overwrite/cross-js", version_sha, "patches=5")
    return summary, version_sha


def test_refusals():
    cases = [
        ("verified-list.unchanged.json", "unchanged_feature"),
        ("verified-list.empty.json", "empty_batch"),
        ("verified-list.mismatch.json", "sourceFid_mismatch"),
        ("verified-list.fid-reuse-hint.json", "identity_mismatch_or_fid_reuse"),
        ("verified-list.fallback.json", "fallback_identity_requires_full_scan"),
    ]
    for name, code in cases:
        out_name = "refuse-" + name.split(".")[1]
        rc, stdout, stderr, out_dir = run_cli(name, out_name)
        assert rc == 2, (name, rc, stderr)
        assert stdout == ""
        assert parse_error(stderr)["error"] == code, (name, parse_error(stderr))
        assert not out_dir.exists() or not any(out_dir.iterdir())
    print("PASS refusals", [code for _, code in cases])


def test_duplicate_latest():
    rc, stdout, stderr, out_dir = run_cli(
        "verified-list.duplicate-latest.json", "duplicate-latest"
    )
    assert rc == 0, stderr
    summary = parse_summary(stdout)
    version, _ = verify_standalone_package(out_dir, summary)
    manifest = load_json_file(out_dir / version["scopes"]["2000/county"]["key"])
    assert len(manifest["patches"]) == 1
    patch = load_json_file(out_dir / manifest["patches"][0]["key"])
    assert patch["featureId"] == FID1 and patch["sourceFid"] == {"base": 1, "next": 1}
    assert any(w["code"] == "duplicate_identity_latest_only" for w in summary["warnings"])
    print("PASS duplicate-latest")


def parent_args(parent_out: Path):
    version_path = find_version_file(parent_out)
    return [
        "--parent-version-file", str(version_path),
        "--parent-package-root", str(parent_out),
    ]


def test_multibatch_cas_and_scope_reuse():
    # Batch 1: year 2000/county normal update only.
    rc, stdout, stderr, v1_dir = run_cli("verified-list.step1.json", "mb1")
    assert rc == 0, stderr
    s1 = parse_summary(stdout)
    v1_version, v1_sha = verify_standalone_package(v1_dir, s1)
    v1_snapshot = snapshot_tree(v1_dir)

    # Batch 2: different year/level scope; year 2000/county ref must remain byte-identical.
    rc, stdout, stderr, v2_dir = run_cli(
        "verified-list.step2.json", "mb2", parent_args(v1_dir)
    )
    assert rc == 0, stderr
    s2 = parse_summary(stdout)
    v2_version, v2_sha = verify_standalone_package(v2_dir, s2, extra_roots=(v1_dir,))
    assert v2_version["parentVersion"] == v1_sha
    assert v2_version["baseVersion"] == BASE_VERSION
    assert v2_version["scopes"]["2000/county"] == v1_version["scopes"]["2000/county"]
    assert "2001/county" in v2_version["scopes"]
    v2_files = snapshot_tree(v2_dir)
    assert not any("2000/county" in key for key in v2_files)
    assert any("2001/county" in key for key in v2_files)
    reused_v1 = {
        obj["key"]: (obj["bytes"], obj["sha256"])
        for obj in s2["objects"] if obj["reused"]
    }
    for obj in s1["objects"]:
        if obj["kind"] == "patch" or obj["key"] == v1_version["scopes"]["2000/county"]["key"]:
            assert reused_v1.get(obj["key"]) == (obj["bytes"], obj["sha256"])
    assert snapshot_tree(v1_dir) == v1_snapshot

    # Batch 3: same scope, different identity; old patch object reused, manifest changes.
    rc, stdout, stderr, v3_dir = run_cli(
        "verified-list.step2-same-scope.json", "mb3", parent_args(v1_dir)
    )
    assert rc == 0, stderr
    s3 = parse_summary(stdout)
    v3_version, v3_sha = verify_standalone_package(v3_dir, s3, extra_roots=(v1_dir,))
    assert v3_version["parentVersion"] == v1_sha
    assert v3_sha != v1_sha and v3_sha != v2_sha
    scope_ref = v3_version["scopes"]["2000/county"]
    assert scope_ref["sha256"] != v1_version["scopes"]["2000/county"]["sha256"]
    m3 = load_json_file(v3_dir / scope_ref["key"])
    m3_by_id = {item["featureId"]: item for item in m3["patches"]}
    assert set(m3_by_id) == {FID1, FID2}
    v1_manifest = load_json_file(v1_dir / v1_version["scopes"]["2000/county"]["key"])
    old_item = v1_manifest["patches"][0]
    assert m3_by_id[FID1] == old_item
    v3_files = snapshot_tree(v3_dir)
    assert old_item["key"] not in v3_files  # unchanged patch object reused from parent
    assert m3_by_id[FID2]["key"] in v3_files
    assert old_item["key"] in {
        obj["key"] for obj in s3["objects"] if obj["reused"]
    }
    assert snapshot_tree(v1_dir) == v1_snapshot

    # CAS: second batch targeting same identity from old base must fail; human coordination.
    rc, stdout, stderr, v4_dir = run_cli(
        "verified-list.step1.json", "mb4-old-base-same-identity", parent_args(v1_dir)
    )
    assert rc == 2 and stdout == ""
    assert parse_error(stderr)["error"] == "active_identity_base_mismatch"
    assert not v4_dir.exists() or not any(v4_dir.iterdir())
    assert snapshot_tree(v1_dir) == v1_snapshot
    print("PASS multibatch-cas-scope-reuse", "v1", v1_sha, "v2", v2_sha, "v3", v3_sha)


def test_source_snapshot_lock():
    expected = {
        SERVER_NF: "72e82550332bc94777f65d95f76ea084d17180b816fce400bdce93def32d7dd1",
        PRODUCER_NF: "f37468647bd5bbdc592dce9668b1cf2b15e38d95b84b6aabd401a80d7acbd005",
        BINDING_PY: "229794199058f03b2076a0b5fbf6e6cdf5d634b7c80235be27c3e157a1d42d95",
    }
    for path, pin in expected.items():
        normalized = path.read_bytes().replace(b"\r\n", b"\n")
        assert sha256(normalized) == pin, (path, sha256(normalized), pin)
    print("PASS source-snapshot-lock current-F producer+loader pins")


def setup_module(module=None):
    """pytest entry: create the per-run OUT root normally created in main()."""
    global OUT, _TEMP_ROOT
    if OUT is None:
        _TEMP_ROOT = tempfile.mkdtemp(prefix="ctamap-producer-normal-")
        OUT = Path(_TEMP_ROOT).resolve() / "out"
        OUT.mkdir(parents=True, exist_ok=True)
    os.environ["CTAMAP_PATHS_FILE"] = str(runtime_paths_file())


def teardown_module(module=None):
    global OUT, _TEMP_ROOT
    if _TEMP_ROOT is not None:
        shutil.rmtree(_TEMP_ROOT, ignore_errors=True)
        _TEMP_ROOT = None
        OUT = None


def main():
    global OUT
    with tempfile.TemporaryDirectory(prefix="ctamap-producer-normal-") as tmp:
        OUT = Path(tmp).resolve() / "out"
        OUT.mkdir(parents=True, exist_ok=True)
        os.environ["CTAMAP_PATHS_FILE"] = str(runtime_paths_file())
        snap_data = snapshot_tree(DATA)
        test_full_and_non_overwrite()
        test_refusals()
        test_duplicate_latest()
        test_multibatch_cas_and_scope_reuse()
        test_source_snapshot_lock()
        assert snapshot_tree(DATA) == snap_data
    print("ALL PASS")


if __name__ == "__main__":
    main()
