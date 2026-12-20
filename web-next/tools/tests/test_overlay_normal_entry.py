#!/usr/bin/env python3
"""Clean-checkout synthetic regression for cumulative history overlay normal entry.

Runs the current checkout's ctamap_native_publish_ops.py and reproject_overlay.py
against an embedded fake S3 CLI, using a tiny synthetic 78-year thin search index
and synthetic update packages in TemporaryDirectory. No network/cloud/D1 writes,
no 52MB read, no geometry read, no production data is touched. The checkout is
selected by CTAMAP_CURRENT_F_REPO or auto-detected from cwd/ancestors.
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


def find_repo() -> Path:
    env = os.environ.get("CTAMAP_CURRENT_F_REPO")
    if env:
        repo = Path(env).resolve()
        if not (repo / "web-next/tools/ctamap_native_publish_ops.py").is_file():
            raise SystemExit("CTAMAP_CURRENT_F_REPO does not contain current ops CLI")
        return repo
    for base in [Path.cwd(), *HERE.parents]:
        if (base / "web-next/tools/ctamap_native_publish_ops.py").is_file():
            return base.resolve()
    raise SystemExit("set CTAMAP_CURRENT_F_REPO to the current F checkout")


REPO = find_repo()
OPS = REPO / "web-next/tools/ctamap_native_publish_ops.py"
REPROJECT = REPO / "web-next/tools/reproject_overlay.py"
F_TEST = REPO / "web-next/tools/test_ctamap_native_publish_ops.py"
WORK = None
BUCKET = "ctamap-overlay-test"
ENDPOINT = "https://0123456789abcdef0123456789abcdef.r2.cloudflarestorage.com"
UPDATE_SCHEMA = "ctamap-native-feature-updates-v1"
MANIFEST_SCHEMA = "ctamap-native-feature-update-manifest-v1"
PATCH_SCHEMA = "ctamap-native-feature-patch-v1"
SUMMARY_SCHEMA = "ctamap-native-feature-patch-build-summary-v1"
CURRENT_KEY = "native-features/updates/current.json"
OVERLAY_SCHEMA = "ctamap.search-history-overlay.v1"
META_SCHEMA = "ctamap.search-history-overlay-meta.v1"
HISTORY_PREFIX = "search-history/v1/"


def sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def canonical(obj) -> bytes:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def load_test_helper():
    spec = importlib.util.spec_from_file_location("ctamap_ops_test_helper", str(F_TEST))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


HELPER = None


def helper():
    global HELPER
    if HELPER is None:
        HELPER = load_test_helper()
    return HELPER


if "--fake-aws" in sys.argv:
    idx = sys.argv.index("--fake-aws")
    raise SystemExit(helper().fake_aws_main(sys.argv[idx + 1:]))


def row(fid: str, name: str, code: str = "110101", year: int = 2000,
        level: str = "county", prov: str = "110000", pname: str = "北京市", kind: str = "县"):
    return {"featureId": fid, "code": code, "name": name, "level": level,
            "provinceCode": prov, "provinceName": pname, "year": year, "kind": kind}


def make_thin_source(root: Path, root_sha: str, overrides: dict[int, list[dict]]):
    if root.exists():
        shutil.rmtree(root)
    (root / "packages").mkdir(parents=True)
    manifest = {
        "schema": "ctamap.native-search-index-manifest.v1",
        "rootIndexSha256": root_sha,
        "updatedYears": [str(y) for y in range(1949, 2027)],
        "years": {},
    }
    for year in range(1949, 2027):
        rows = overrides.get(year) if year in overrides else [row(f"auto-{year}", f"默认{year}县", "990000", year)]
        rows = [dict(r, year=year) for r in rows]
        raw = canonical({"results": rows})
        pkg = root / "packages" / str(year)
        pkg.mkdir(parents=True)
        (pkg / "search.json").write_bytes(raw)
        levels = {lv: sum(1 for r in rows if r["level"] == lv) for lv in ("province", "prefecture", "county")}
        manifest["years"][str(year)] = {
            "key": f"packages/{year}/search.json", "bytes": len(raw), "sha256": sha(raw),
            "rows": len(rows), "levels": levels, "duplicateIds": 0,
        }
    mraw = canonical(manifest)
    (root / "search-index-manifest.json").write_bytes(mraw)
    return mraw


class PackageBuilder:
    def __init__(self, base_version: str, root_sha: str, manifest_sha: str, scope: str = "2000/county"):
        self.base_version = base_version
        self.root_sha = root_sha
        self.manifest_sha = manifest_sha
        self.scope = scope
        self.version_sha = None
        self.entries = {}
        self.summary_path = None
        self.pkg_dir = None

    def build(self, name: str, parent=None, changed: dict[str, dict | None] | None = None):
        changed = changed or {}
        pkg = WORK / "packages" / name
        if pkg.exists():
            shutil.rmtree(pkg)
        pkg.mkdir(parents=True)
        entries = {}
        if parent is not None:
            for fid, entry in parent.entries.items():
                if fid in changed:
                    continue
                entries[fid] = dict(entry, reused=True)
        objects = []
        for fid, props in changed.items():
            source_table = "T2000_county"
            year = 2000
            if props is None:
                to = None
            else:
                row_fields = {k: props[k] for k in (
                    "featureId", "code", "name", "level", "provinceCode", "provinceName", "year", "kind")}
                to = {
                    "provinceCode": row_fields["provinceCode"], "bbox": [0, 0, 1, 1],
                    "featureSha256": "1" * 64,
                    "feature": {
                        "type": "Feature", "properties": row_fields,
                        "geometry": {"type": "Polygon", "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 1], [0, 0]]]},
                    },
                }
            patch = {
                "schema": PATCH_SCHEMA, "featureId": fid, "sourceTable": source_table,
                "year": year, "level": "county", "sourceFid": {"base": 1, "next": 1},
                "baseFeatureSha256": "0" * 64,
                "from": {"provinceCode": "110000", "bbox": [0, 0, 1, 1], "featureSha256": "0" * 64},
                "to": to,
            }
            pbytes = canonical(patch)
            psha = sha(pbytes)
            pkey = f"native-features/patches/2000/county/{psha}.json"
            (pkg / pkey).parent.mkdir(parents=True, exist_ok=True)
            (pkg / pkey).write_bytes(pbytes)
            entries[fid] = {
                "patchId": psha, "key": pkey, "bytes": len(pbytes), "sha256": psha,
                "featureId": fid, "sourceTable": source_table, "reused": False,
            }
        items = []
        summary_objects = []
        for fid, entry in sorted(entries.items()):
            item = {
                "patchId": entry["patchId"], "key": entry["key"], "bytes": entry["bytes"],
                "sha256": entry["sha256"], "featureId": entry["featureId"],
                "sourceTable": entry["sourceTable"], "sourceFid": {"base": 1, "next": 1}, "op": "update",
            }
            items.append(item)
            summary_objects.append({
                "key": entry["key"], "kind": "patch", "bytes": entry["bytes"],
                "sha256": entry["sha256"], "reused": bool(entry.get("reused")),
            })
            if not entry.get("reused"):
                p = pkg / entry["key"]
                assert p.is_file() and sha(p.read_bytes()) == entry["sha256"]
        manifest_doc = {
            "schema": MANIFEST_SCHEMA, "year": 2000, "level": "county",
            "base": {"baseVersion": self.base_version, "rootIndexSha256": self.root_sha,
                     "manifestSha256": self.manifest_sha},
            "patches": items,
        }
        mraw = canonical(manifest_doc)
        msha = sha(mraw)
        mkey = f"native-features/updates/manifests/2000/county/{msha}.json"
        (pkg / mkey).parent.mkdir(parents=True, exist_ok=True)
        (pkg / mkey).write_bytes(mraw)
        version_doc = {
            "schema": UPDATE_SCHEMA, "baseVersion": self.base_version,
            "parentVersion": parent.version_sha if parent is not None else None,
            "scopes": {"2000/county": {"key": mkey, "bytes": len(mraw), "sha256": msha}},
        }
        vraw = canonical(version_doc)
        vsha = sha(vraw)
        vkey = f"native-features/updates/versions/{vsha}.json"
        (pkg / vkey).parent.mkdir(parents=True, exist_ok=True)
        (pkg / vkey).write_bytes(vraw)
        summary_objects += [
            {"key": mkey, "kind": "manifest", "bytes": len(mraw), "sha256": msha, "reused": False},
            {"key": vkey, "kind": "version", "bytes": len(vraw), "sha256": vsha, "reused": False},
        ]
        summary = {
            "schema": SUMMARY_SCHEMA,
            "fixture": False,
            "baseVersion": self.base_version,
            "parentVersion": parent.version_sha if parent is not None else None,
            "version": {"key": vkey, "bytes": len(vraw), "sha256": vsha},
            "scopes": version_doc["scopes"],
            "objects": summary_objects,
            "rollback": {"toParentVersion": parent.version_sha if parent is not None else None,
                         "toBaseVersion": self.base_version},
            "warnings": [],
        }
        summary_path = WORK / "packages" / f"{name}-summary.json"
        summary_path.write_bytes(canonical(summary) + b"\n")
        self.version_sha = vsha
        self.entries = entries
        self.summary_path = summary_path
        self.pkg_dir = pkg
        return self


def run_ops(state, subcommand, extra, extra_env=None):
    args = [
        sys.executable, str(OPS), subcommand,
        "--bucket", BUCKET, "--endpoint-url", ENDPOINT,
        "--aws-cli", json.dumps([sys.executable, str(Path(__file__).resolve()), "--fake-aws"]),
        "--work-dir", str(WORK / "tmp"), *extra,
    ]
    (WORK / "tmp").mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env["CTAMAP_FAKE_S3_STATE"] = str(state.root)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if extra_env:
        env.update(extra_env)
    proc = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, timeout=120)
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


def ok(run):
    assert run["rc"] == 0, f"rc={run['rc']} stderr={run['stderr']} stdout={run['stdout']}"
    assert isinstance(run["json"], dict) and run["json"].get("ok") is True, run
    return run["json"]


def err(run, code):
    assert isinstance(run["json"], dict) and run["json"].get("ok") is False, f"expected error {code}: {run['stderr']} {run['stdout']}"
    assert run["json"].get("error", {}).get("code") == code, f"expected {code}, got {run['json']}"
    return run["json"]


def state_objects(state):
    return state.objects()


def main():
    global WORK
    WORK = Path(tempfile.mkdtemp(prefix="ctamap-overlay-normal-")).resolve()
    try:
        return _run()
    finally:
        shutil.rmtree(WORK, ignore_errors=True)


def _run():
    if WORK.exists():
        shutil.rmtree(WORK)
    WORK.mkdir(parents=True)
    (WORK / "tmp").mkdir()

    # Base root/manifest + pinned 78-year thin search source.
    root_doc = {
        "format": "ctamap-native-features", "precision": "native",
        "scope": "fixture-overlay", "fullCoverage": False,
        "years": {"2000": {"key": "native-features/index/2000.json", "bytes": 2, "sha256": "0" * 64}},
    }
    root_bytes = canonical(root_doc)
    root_sha = sha(root_bytes)
    manifest_doc = {
        "format": "ctamap-native-features", "precision": "native",
        "entryIndex": {"key": "native-features/index.json", "bytes": len(root_bytes), "sha256": root_sha},
        "scope": "fixture-overlay", "fullCoverage": False,
    }
    manifest_bytes = canonical(manifest_doc)
    manifest_sha = sha(manifest_bytes)
    base_version = sha(f"manifest:{manifest_sha}:root:{root_sha}".encode())

    base_rows_2000 = [
        row("fid-old", "旧名县", "110101", 2000),
        row("fid-same-1", "同名县", "110106", 2000),
        row("fid-same-2", "同名县", "110106", 2000),
        row("fid-geom", "几何县", "110107", 2000),
    ]
    source_root = WORK / "thin-source"
    source_manifest = source_root / "search-index-manifest.json"
    source_manifest_raw = make_thin_source(source_root, root_sha, {2000: base_rows_2000})
    source_manifest_sha = sha(source_manifest_raw)
    history_version = "fixture-history-v1"

    def history_extra(parent_meta=None, out_dir=None):
        args = [
            "--history-source-root", str(source_root),
            "--history-source-manifest", str(source_manifest),
            "--history-source-manifest-sha256", source_manifest_sha,
            "--history-version", history_version,
        ]
        if parent_meta:
            args += ["--history-parent-meta", str(parent_meta)]
        if out_dir:
            args += ["--history-overlay-out", str(out_dir)]
        return args

    def new_state(name):
        state = helper().FakeS3State(WORK / "states" / name)
        state.seed_object("native-features/index.json", root_bytes)
        state.seed_object(".native-features-manifest.json", manifest_bytes)
        return state

    # --- Scenario 1: gen1 public changes, gen2 geometry-only inherits cumulative, gen3 multi-gen update, rollback + errors.
    state = new_state("main")
    gen1_changed = {
        "fid-old": row("fid-old", "新名甲县", "110102", 2000),
        "fid-same-1": row("fid-same-1", "异名县", "110108", 2000),
    }
    p1 = PackageBuilder(base_version, root_sha, manifest_sha).build("p1", changed=gen1_changed)
    outA = WORK / "overlay-out-A"
    dry1 = ok(run_ops(state, "dry-run", [
        "--package-dir", str(p1.pkg_dir), "--verified-list", str(p1.summary_path),
        "--version-sha", p1.version_sha, *history_extra(out_dir=outA),
    ]))
    ho1 = dry1["history_overlay"]
    assert ho1["activeVersion"] == p1.version_sha
    assert ho1["parentMetaMode"] == "absent_parent_null"
    assert ho1["overlay"]["key"].endswith(f"/overlays/{p1.version_sha}.json")
    assert ho1["meta"]["key"].endswith(f"/overlays/{p1.version_sha}.meta.json")
    metaA = json.loads((outA / "overlay-meta.json").read_text(encoding="utf-8"))
    assert metaA["schema"] == META_SCHEMA and len(metaA["cumulativeChanges"]) == 2
    assert len(metaA["handledTargets"]) == 2
    # Standalone producer CLI (reproject_overlay.py new mode) produces identical overlay bytes.
    cli_out = WORK / "cli-overlay-out-A"
    cli = subprocess.run([
        sys.executable, str(REPROJECT),
        "--source-root", str(source_root), "--source-manifest", str(source_manifest),
        "--source-manifest-sha256", source_manifest_sha, "--root-index-sha256", root_sha,
        "--version", history_version, "--base-version", base_version,
        "--base-manifest-sha256", manifest_sha, "--version-sha", p1.version_sha,
        "--active-version", p1.version_sha,
        "--update-package-dir", str(p1.pkg_dir), "--out", str(cli_out),
    ], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
    assert cli.returncode == 0, cli.stderr.decode() + cli.stdout.decode()
    assert (cli_out / "overlay.json").read_bytes() == (outA / "overlay.json").read_bytes()
    assert (cli_out / "overlay-meta.json").read_bytes() == (outA / "overlay-meta.json").read_bytes()
    # Version JSON stays legacy 4 keys (no overlay hash cycle).
    vraw = (p1.pkg_dir / f"native-features/updates/versions/{p1.version_sha}.json").read_bytes()
    assert set(json.loads(vraw).keys()) == {"schema", "baseVersion", "parentVersion", "scopes"}
    overlayA = json.loads((outA / "overlay.json").read_text(encoding="utf-8"))
    assert overlayA["schema"] == OVERLAY_SCHEMA and overlayA["activeVersion"] == p1.version_sha
    assert overlayA["baseRootIndexSha256"] == root_sha and overlayA["baseVersion"] == base_version
    assert overlayA["sourceManifestSha256"] == source_manifest_sha and overlayA["version"] == history_version
    assert len(overlayA["rows"]) == 3
    assert metaA["overlayRawSha256"] == sha((outA / "overlay.json").read_bytes())
    content_sha = sha(json.dumps({k: v for k, v in overlayA.items() if k != "activeVersion"}, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    assert metaA["overlayContentSha256"] == content_sha
    pub1 = ok(run_ops(state, "publish", [
        "--package-dir", str(p1.pkg_dir), "--verified-list", str(p1.summary_path),
        "--version-sha", p1.version_sha, "--apply", "--plan-sha256", dry1["plan_sha256"],
        *history_extra(out_dir=outA),
    ]))
    assert pub1["history_overlay"]["overlay"]["key"] == ho1["overlay"]["key"]
    assert pub1["history_overlay"]["parent_binding"]["required"] is False
    assert pub1["history_overlay"]["readback"]["readback_count"] == 2
    objs = state_objects(state)
    assert ho1["overlay"]["key"] in objs and ho1["meta"]["key"] in objs
    calls = state.calls()
    assert any(c["op"] == "put-object" and c["key"] == ho1["overlay"]["key"] and c["ifNoneMatch"] == "*" for c in calls)
    assert any(c["op"] == "get-object" and c["key"] == ho1["overlay"]["key"] for c in calls)
    assert any(c["op"] == "put-object" and c["key"] == ho1["meta"]["key"] and c["ifNoneMatch"] == "*" for c in calls)
    # Same-name multi-ID preserved: unaffected fid-same-2 remains as same identity row.
    assert {r["featureId"] for r in overlayA["rows"]} == {"fid-old", "fid-same-1", "fid-same-2"}

    # --- gen2 geometry-only on new feature; must inherit gen1 cumulative changes and bind new activeVersion.
    p2 = PackageBuilder(base_version, root_sha, manifest_sha).build(
        "p2", parent=p1, changed={"fid-geom": row("fid-geom", "几何县", "110107", 2000)})
    outB = WORK / "overlay-out-B"
    dry2 = ok(run_ops(state, "dry-run", [
        "--package-dir", str(p2.pkg_dir), "--verified-list", str(p2.summary_path),
        "--version-sha", p2.version_sha, *history_extra(outA / "overlay-meta.json", outB),
    ]))
    ho2 = dry2["history_overlay"]
    assert ho2["activeVersion"] == p2.version_sha and ho2["parentMetaMode"] == "explicit"
    metaB = json.loads((outB / "overlay-meta.json").read_text(encoding="utf-8"))
    assert len(metaB["cumulativeChanges"]) == 2, "geometry-only gen2 must inherit parent cumulative public changes"
    assert any(t["featureId"] == "fid-geom" for t in metaB["handledTargets"])
    overlayB = json.loads((outB / "overlay.json").read_text(encoding="utf-8"))
    assert overlayB["activeVersion"] == p2.version_sha
    assert overlayB["rows"] == overlayA["rows"]
    assert overlayB["suppressIdentities"] == overlayA["suppressIdentities"]
    pub2 = ok(run_ops(state, "publish", [
        "--package-dir", str(p2.pkg_dir), "--verified-list", str(p2.summary_path),
        "--version-sha", p2.version_sha, "--apply", "--plan-sha256", dry2["plan_sha256"],
        *history_extra(outA / "overlay-meta.json", outB),
    ]))
    assert pub2["history_overlay"]["parent_binding"]["strong_binding"] is True

    # --- gen3 updates same fid again; cumulative change replaces not duplicates.
    p3 = PackageBuilder(base_version, root_sha, manifest_sha).build(
        "p3", parent=p2, changed={
            "fid-old": row("fid-old", "新名乙县", "110103", 2000),
            # Same-target change back to base public fields must drop the cumulative change.
            "fid-same-1": row("fid-same-1", "同名县", "110106", 2000),
        })
    outC = WORK / "overlay-out-C"
    dry3 = ok(run_ops(state, "dry-run", [
        "--package-dir", str(p3.pkg_dir), "--verified-list", str(p3.summary_path),
        "--version-sha", p3.version_sha, *history_extra(outB / "overlay-meta.json", outC),
    ]))
    metaC = json.loads((outC / "overlay-meta.json").read_text(encoding="utf-8"))
    assert len(metaC["cumulativeChanges"]) == 1
    by_fid = {c["featureId"]: c for c in metaC["cumulativeChanges"]}
    assert set(by_fid) == {"fid-old"}
    assert any(t["featureId"] == "fid-same-1" for t in metaC["handledTargets"])
    assert by_fid["fid-old"]["fields"]["name"] == "新名乙县" and by_fid["fid-old"]["fields"]["code"] == "110103"
    overlayC = json.loads((outC / "overlay.json").read_text(encoding="utf-8"))
    old_row = next(r for r in overlayC["rows"] if r["featureId"] == "fid-old")
    assert old_row["name"] == "新名乙县" and old_row["code"] == "110103"
    assert not any(r["featureId"] == "fid-same-1" and r["name"] == "异名县" for r in overlayC["rows"])
    pub3 = ok(run_ops(state, "publish", [
        "--package-dir", str(p3.pkg_dir), "--verified-list", str(p3.summary_path),
        "--version-sha", p3.version_sha, "--apply", "--plan-sha256", dry3["plan_sha256"],
        *history_extra(outB / "overlay-meta.json", outC),
    ]))
    assert pub3["history_overlay"]["overlay"]["key"].endswith(f"/overlays/{p3.version_sha}.json")

    # rollback to gen1 reuses retained gen1 overlay/meta (no overlay upload/deletion).
    before_calls = len(state.calls())
    rb1 = ok(run_ops(state, "rollback", ["--version-sha", p1.version_sha, "--apply"]))
    ro = rb1["history_overlay"]
    assert ro["required"] is True and ro["strongBinding"] is True
    assert ro["overlayKey"] == ho1["overlay"]["key"] and ro["metaKey"] == ho1["meta"]["key"]
    assert ro["overlayRawSha256"] == metaA["overlayRawSha256"]
    rb_calls = state.calls()[before_calls:]
    assert not any(c["op"] == "put-object" and "/overlays/" in (c.get("key") or "") for c in rb_calls)
    # rollback to gen2 also reuses retained gen2 overlay.
    rb2 = ok(run_ops(state, "rollback", ["--version-sha", p2.version_sha, "--apply"]))
    assert rb2["history_overlay"]["overlayKey"] == ho2["overlay"]["key"]

    # Missing overlay on non-empty target fails before CAS (current is gen2; target gen1).
    objs_now = state_objects(state)
    saved_overlay_bytes = objs_now[ho1["overlay"]["key"]]["bytes"]
    state.delete_object(ho1["overlay"]["key"])
    cur_before = state_objects(state)[CURRENT_KEY]["bytes"]
    bad_rb = run_ops(state, "rollback", ["--version-sha", p1.version_sha, "--apply"])
    err(bad_rb, "rollback_overlay_missing")
    assert state_objects(state)[CURRENT_KEY]["bytes"] == cur_before
    state.seed_object(ho1["overlay"]["key"], saved_overlay_bytes)
    # Tampered overlay bytes rejected via meta strict binding.
    tampered = saved_overlay_bytes + b" "
    state.seed_object(ho1["overlay"]["key"], tampered)
    err(run_ops(state, "rollback", ["--version-sha", p1.version_sha, "--apply"]), "history_overlay_meta_invalid")
    state.seed_object(ho1["overlay"]["key"], saved_overlay_bytes)
    # Restore gen3 current for further tests not required.

    # --- Scenario 2: true empty-equivalent overlay (first version geometry-only with no parent public changes).
    state_empty = new_state("empty-geom")
    pe = PackageBuilder(base_version, root_sha, manifest_sha).build(
        "p-geom-only", changed={"fid-geom": row("fid-geom", "几何县", "110107", 2000)})
    outE = WORK / "overlay-out-E"
    dryE = ok(run_ops(state_empty, "dry-run", [
        "--package-dir", str(pe.pkg_dir), "--verified-list", str(pe.summary_path),
        "--version-sha", pe.version_sha, *history_extra(out_dir=outE),
    ]))
    overlayE = json.loads((outE / "overlay.json").read_text(encoding="utf-8"))
    metaE = json.loads((outE / "overlay-meta.json").read_text(encoding="utf-8"))
    assert overlayE["suppressIdentities"] == [] and overlayE["rows"] == []
    assert overlayE["counts"]["changes"] == 0 and metaE["cumulativeChanges"] == []
    pubE = ok(run_ops(state_empty, "publish", [
        "--package-dir", str(pe.pkg_dir), "--verified-list", str(pe.summary_path),
        "--version-sha", pe.version_sha, "--apply", "--plan-sha256", dryE["plan_sha256"],
        *history_extra(out_dir=outE),
    ]))
    assert dryE["history_overlay"]["overlay"]["key"] in state_objects(state_empty)

    # --- Scenario 3: base-snapshot parent (empty scopes) -> publish no parent meta; rollback to empty target needs no overlay.
    state_base = new_state("base-snapshot")
    base_snapshot_version = {
        "schema": UPDATE_SCHEMA, "baseVersion": base_version, "parentVersion": None, "scopes": {},
    }
    bsv = canonical(base_snapshot_version)
    bsv_sha = sha(bsv)
    state_base.seed_object(f"native-features/updates/versions/{bsv_sha}.json", bsv)
    state_base.seed_object(CURRENT_KEY, canonical({
        "schema": UPDATE_SCHEMA, "generation": 1, "version": bsv_sha, "activatedVersions": [bsv_sha],
    }))
    # Build package manually parented to base snapshot using parent object with no entries.
    class EmptyParent:
        version_sha = bsv_sha
        entries = {}
    pb = PackageBuilder(base_version, root_sha, manifest_sha).build(
        "p-base-edit", parent=EmptyParent(), changed={"fid-old": row("fid-old", "基线上新县", "110109", 2000)})
    outD = WORK / "overlay-out-D"
    dryD = ok(run_ops(state_base, "dry-run", [
        "--package-dir", str(pb.pkg_dir), "--verified-list", str(pb.summary_path),
        "--version-sha", pb.version_sha, *history_extra(out_dir=outD),
    ]))
    assert dryD["history_overlay"]["parentMetaMode"] == "absent_parent_nonnull_assumed_empty"
    pubD = ok(run_ops(state_base, "publish", [
        "--package-dir", str(pb.pkg_dir), "--verified-list", str(pb.summary_path),
        "--version-sha", pb.version_sha, "--apply", "--plan-sha256", dryD["plan_sha256"],
        *history_extra(out_dir=outD),
    ]))
    assert pubD["history_overlay"]["parent_binding"]["reason"] == "parent_empty_scopes_no_overlay"
    # Rollback base snapshot target has empty scopes -> no overlay required.
    rb_base = ok(run_ops(state_base, "rollback", ["--version-sha", bsv_sha, "--apply"]))
    assert rb_base["history_overlay"]["required"] is False
    assert rb_base["history_overlay"]["reason"] == "empty_scopes_base_snapshot"
    assert state_objects(state_base)[CURRENT_KEY]["bytes"] == canonical({
        "schema": UPDATE_SCHEMA, "generation": 3, "version": bsv_sha,
        "activatedVersions": [pb.version_sha],
    })

    # --- Scenario 4: preexisting conflicting overlay object -> immutable conflict before current CAS.
    state_conflict = new_state("conflict")
    state_conflict.seed_object(f"{HISTORY_PREFIX}{root_sha}/overlays/{p1.version_sha}.json", b"conflict")
    dry_c = ok(run_ops(state_conflict, "dry-run", [
        "--package-dir", str(p1.pkg_dir), "--verified-list", str(p1.summary_path),
        "--version-sha", p1.version_sha, *history_extra(out_dir=outA),
    ]))
    # compute key prefix actually uses fixture history prefix constant; use descriptor key
    key1 = dry_c["history_overlay"]["overlay"]["key"]
    # seed actual conflict key (dry-run did not write remote)
    state_conflict.seed_object(key1, b"conflict")
    pub_c = run_ops(state_conflict, "publish", [
        "--package-dir", str(p1.pkg_dir), "--verified-list", str(p1.summary_path),
        "--version-sha", p1.version_sha, "--apply", "--plan-sha256", dry_c["plan_sha256"],
        *history_extra(out_dir=outA),
    ])
    err(pub_c, "history_overlay_immutable_conflict")
    assert CURRENT_KEY not in state_objects(state_conflict)
    assert len(state_conflict.calls()) > 0

    # --- Scenario 5: non-empty parent without retained meta fails closed.
    # Reused parent patch absent from local package cannot be projected without parent meta (dry-run fail closed).
    dry_nm = run_ops(state, "dry-run", [
        "--package-dir", str(p2.pkg_dir), "--verified-list", str(p2.summary_path),
        "--version-sha", p2b_version_placeholder if False else p2.version_sha, *history_extra(),
    ]) if False else None
    p2b = PackageBuilder(base_version, root_sha, manifest_sha).build(
        "p2b", parent=p2, changed={"fid-geom": row("fid-geom", "几何县", "110107", 2000)})
    state_missingmeta = new_state("missing-parent-meta")
    for key, data in state.snapshot_objects().items():
        state_missingmeta.seed_object(key, data)
    # p2b manifest reuses parent fid-old/fid-same-1 patch not present locally: build fails closed.
    dry_nm = run_ops(state_missingmeta, "dry-run", [
        "--package-dir", str(p2b.pkg_dir), "--verified-list", str(p2b.summary_path),
        "--version-sha", p2b.version_sha, *history_extra(),
    ])
    err(dry_nm, "history_overlay_build_failed")
    # No-history caller on non-fixture package fails closed at dry-run/publish (bypass rejected).
    nohist_args = ["--package-dir", str(p2b.pkg_dir), "--verified-list", str(p2b.summary_path),
                   "--version-sha", p2b.version_sha]
    err(run_ops(state_missingmeta, "dry-run", nohist_args), "history_overlay_args_required")
    err(run_ops(state_missingmeta, "publish", nohist_args + ["--apply", "--plan-sha256", "0" * 64]),
        "history_overlay_args_required")
    # Even a fixture-marked summary cannot bypass the trusted-root full/default guard at publish.
    fixture_summary = WORK / "packages" / "p2b-fixture-summary.json"
    summary_doc = json.loads(p2b.summary_path.read_text(encoding="utf-8"))
    summary_doc["fixture"] = True
    fixture_summary.write_text(json.dumps(summary_doc, ensure_ascii=False, separators=(",", ":")) + chr(10), encoding="utf-8")
    fixture_dry = ok(run_ops(state_missingmeta, "dry-run", [
        "--package-dir", str(p2b.pkg_dir), "--verified-list", str(fixture_summary),
        "--version-sha", p2b.version_sha,
    ]))
    err(run_ops(state_missingmeta, "publish", [
        "--package-dir", str(p2b.pkg_dir), "--verified-list", str(fixture_summary),
        "--version-sha", p2b.version_sha, "--apply", "--plan-sha256", fixture_dry["plan_sha256"],
    ]), "history_overlay_required")
    # All cumulative patches local, non-empty parent, meta omitted: dry-run assumes base snapshot then publish rejects before CAS/upload.
    p2c = PackageBuilder(base_version, root_sha, manifest_sha).build(
        "p2c", parent=p2, changed={
            "fid-old": row("fid-old", "新名乙县", "110103", 2000),
            "fid-same-1": row("fid-same-1", "异名县", "110108", 2000),
            "fid-geom": row("fid-geom", "几何县", "110107", 2000),
        })
    dry_mm = ok(run_ops(state_missingmeta, "dry-run", [
        "--package-dir", str(p2c.pkg_dir), "--verified-list", str(p2c.summary_path),
        "--version-sha", p2c.version_sha, *history_extra(),
    ]))
    pub_mm = run_ops(state_missingmeta, "publish", [
        "--package-dir", str(p2c.pkg_dir), "--verified-list", str(p2c.summary_path),
        "--version-sha", p2c.version_sha, "--apply", "--plan-sha256", dry_mm["plan_sha256"],
        *history_extra(),
    ])
    err(pub_mm, "parent_overlay_meta_required")
    assert state_objects(state_missingmeta)[CURRENT_KEY]["bytes"] == state_objects(state)[CURRENT_KEY]["bytes"]

    # --- Scenario 6: genuine trusted phase runtime with non-fixture producer summary and no history args remains compatible. ---
    phase_state = new_state("phase-nonfixture")
    p_phase = PackageBuilder(base_version, root_sha, manifest_sha).build(
        "p-phase-nonfixture", changed={"fid-old": row("fid-old", "阶段甲县", "110115", 2000)})
    phase_env = {"NATIVE_FEATURES_PHASE_ROOT_SHA256": "a" * 64}
    phase_dry = ok(run_ops(phase_state, "dry-run", [
        "--package-dir", str(p_phase.pkg_dir), "--verified-list", str(p_phase.summary_path),
        "--version-sha", p_phase.version_sha,
    ], extra_env=phase_env))
    assert phase_dry["plan"].get("history_overlay") is None
    phase_pub = ok(run_ops(phase_state, "publish", [
        "--package-dir", str(p_phase.pkg_dir), "--verified-list", str(p_phase.summary_path),
        "--version-sha", p_phase.version_sha, "--apply", "--plan-sha256", phase_dry["plan_sha256"],
    ], extra_env=phase_env))
    assert CURRENT_KEY in state_objects(phase_state)
    assert not any("/overlays/" in key for key in state_objects(phase_state))

    print(json.dumps({
        "ok": True,
        "checks": [
            "gen1 publish with cumulative changes and same-name multi-ID preservation",
            "gen2 geometry-only inherits parent cumulative changes and binds new activeVersion",
            "gen3 multi-generation same feature replaces cumulative change without duplicate",
            "rollback gen1/gen2 reuses retained overlay/meta without overlay writes",
            "missing/tampered non-empty target overlay rejected before CAS",
            "first geometry-only version produces explicit empty overlay",
            "empty-scopes base snapshot parent publish and rollback-to-base require no overlay",
            "preexisting conflicting overlay object rejected immutable_conflict before current CAS",
            "non-empty parent without retained meta rejected parent_overlay_meta_required before CAS",
            "trusted phase runtime with non-fixture summary and no history args remains compatible",
        ],
        "state_current": json.loads(state_objects(state)[CURRENT_KEY]["bytes"].decode()),
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
