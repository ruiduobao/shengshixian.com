#!/usr/bin/env python3
"""Portable regression tests for r3 private metadata consumer pin + hooks.

Runs from the repository tree (or a staged copy) with only stdlib. It builds a
minimal synthetic 1994 one-target package/report/sidecar/catalog/diff fixture
in a temp directory and exercises:
  * config.reportTrustedSha256 vs trusted pin.reportSha256 binding;
  * env config pair presence semantics in all four normal consumer hooks
    (both absent = legacy, single/empty = fail closed);
  * legal catalog manifest fixture: /api/catalog and /api/features return 200
    with a valid pin, wrong base returns 409;
  * diff build check and serve diff hook; review/author export hook;
  * no version field injected into catalog/diff artifacts and no writes on
    failed pin checks.
"""
from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import types
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
WEB_NEXT = TOOLS.parent
ROOT = WEB_NEXT
GENV = "CTAMAP_METADATA_CONSUMER_CONFIG"
GENV_SHA = "CTAMAP_METADATA_CONSUMER_CONFIG_SHA256"
BASE_VERSION = "1" * 64
ROOT_INDEX = "2" * 64
BASE_MANIFEST = "3" * 64
FEATURE_ID = "portable-fid-1"
PRE_SHA = "a" * 64
POST_SHA = "b" * 64
GEOM_SHA = "c" * 64
PRE_CODE = "379025"
POST_CODE = "372402"


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _canon(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _load_module(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, str(path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _write_json(path: Path, value):
    raw = (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    return raw


def _write_cfg(path: Path, cfg: dict):
    raw = (json.dumps(cfg, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    path.write_bytes(raw)
    return _sha(raw)


class _FakeHandler:
    def __init__(self):
        self.status = None
        self.headers = {}
        self.wfile = io.BytesIO()

    def send_response(self, code, message=None):
        self.status = code

    def send_header(self, key, value):
        self.headers[key] = value

    def end_headers(self):
        pass


class PortableR3ConsumerHookTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp_obj = tempfile.TemporaryDirectory(prefix="ctamap-r3-hooks-")
        cls.tmp = Path(cls.tmp_obj.name)
        cls.consumer = _load_module(TOOLS / "native_metadata_consumer_pin.py", "portable_consumer_pin")
        cls.fixture = cls._build_fixture(cls.tmp / "fixture")

    @classmethod
    def tearDownClass(cls):
        cls.tmp_obj.cleanup()

    @staticmethod
    def _build_fixture(work: Path):
        work.mkdir(parents=True, exist_ok=True)
        # Source root + manifest.
        source_root = work / "source_root"
        source_root.mkdir()
        protected = source_root / "protected-rule.json"
        protected.write_text('{"synthetic": true, "rule": "portable"}\n', encoding="utf-8")
        official = source_root / "official-anchor.txt"
        official.write_text("SYNTHETIC TEST ONLY\n", encoding="utf-8")
        sources = [
            {"kind": "protected_local_file", "ref": "protected-rule.json",
             "sha256": _sha(protected.read_bytes())},
            {"kind": "official_document", "ref": "official-anchor.txt",
             "sha256": _sha(official.read_bytes()), "docNo": "N/A"},
        ]
        source_manifest_path = work / "source-manifest.json"
        source_manifest_raw = _write_json(source_manifest_path, {
            "schema": "ctamap.native-metadata-source-manifest.v1",
            "sourceSelection": "portable-local-r1",
            "files": [
                {"ref": "protected-rule.json", "kind": "protected_local_file",
                 "sha256": _sha(protected.read_bytes()), "bytes": protected.stat().st_size},
                {"ref": "official-anchor.txt", "kind": "official_document",
                 "sha256": _sha(official.read_bytes()), "bytes": official.stat().st_size, "docNo": "N/A"},
            ],
        })
        source_manifest_sha = _sha(source_manifest_raw)

        pkg = work / "package"
        pre_props = {"featureId": FEATURE_ID, "code": PRE_CODE, "name": "乐陵市", "level": "county",
                     "provinceCode": "370000", "provinceName": "山东省", "year": 1994, "kind": "县级市"}
        post_props = dict(pre_props, code=POST_CODE)
        bbox = [116.0, 37.0, 116.1, 37.1]
        patch = {
            "schema": "ctamap-native-feature-patch-v1", "sourceTable": "T1994_county",
            "year": 1994, "level": "county", "featureId": FEATURE_ID,
            "sourceFid": {"base": 2627, "next": 2627}, "baseFeatureSha256": PRE_SHA,
            "from": {"provinceCode": "370000", "bbox": bbox, "featureSha256": PRE_SHA},
            "to": {"provinceCode": "370000", "bbox": bbox, "featureSha256": POST_SHA,
                   "feature": {"type": "Feature", "properties": post_props, "geometry": None}},
        }
        patch_raw = _canon(patch)
        patch_sha = _sha(patch_raw)
        patch_key = f"native-features/patches/1994/county/{patch_sha}.json"
        (pkg / patch_key).parent.mkdir(parents=True, exist_ok=True)
        (pkg / patch_key).write_bytes(patch_raw)
        manifest = {
            "schema": "ctamap-native-feature-update-manifest-v1", "year": 1994, "level": "county",
            "base": {"baseVersion": BASE_VERSION, "rootIndexSha256": ROOT_INDEX, "manifestSha256": BASE_MANIFEST},
            "patches": [{"patchId": patch_sha, "key": patch_key, "bytes": len(patch_raw),
                         "sha256": patch_sha, "featureId": FEATURE_ID, "sourceTable": "T1994_county",
                         "op": "update"}],
        }
        manifest_raw = _canon(manifest)
        manifest_sha = _sha(manifest_raw)
        manifest_key = f"native-features/updates/manifests/1994/county/{manifest_sha}.json"
        (pkg / manifest_key).parent.mkdir(parents=True, exist_ok=True)
        (pkg / manifest_key).write_bytes(manifest_raw)
        version = {
            "schema": "ctamap-native-feature-updates-v1", "baseVersion": BASE_VERSION,
            "parentVersion": None,
            "scopes": {"1994/county": {"key": manifest_key, "bytes": len(manifest_raw), "sha256": manifest_sha}},
        }
        version_raw = _canon(version)
        version_sha = _sha(version_raw)
        version_key = f"native-features/updates/versions/{version_sha}.json"
        (pkg / version_key).parent.mkdir(parents=True, exist_ok=True)
        (pkg / version_key).write_bytes(version_raw)
        parent_entity = {
            "base": {"mode": "parent_group_proof", "parentLevel": "prefecture", "year": 1994,
                     "code": "379000", "name": "省直辖县级行政区划", "memberCount": 1, "memberFids": [2627]},
            "next": {"mode": "entity_row", "parentLevel": "prefecture", "year": 1994,
                     "code": "372400", "name": "德州地区", "fid": 910994, "featureId": "parent-fid-1994"},
        }
        row = {
            "year": 1994, "level": "county", "featureId": FEATURE_ID, "fid": 2627,
            "sourceTable": "T1994_county", "op": "update", "public8Changed": True,
            "public8PreSha256": PRE_SHA, "public8PostSha256": POST_SHA,
            "geometryBlobSha256": GEOM_SHA, "patchSha256": patch_sha, "manifestSha256": manifest_sha,
            "parentCode": {"pre": "379000", "post": "372400"},
            "parentName": {"pre": "省直辖县级行政区划", "post": "德州地区"},
            "parentFid": None, "sources": sources, "parentEntity": parent_entity,
            "catalogFeatureId": FEATURE_ID, "catalogGeometryId": GEOM_SHA,
            "catalogBaseParentCode": "379000", "catalogNextParentCode": "372400",
        }
        sidecar = {
            "schema": "ctamap.private.parent-link-overlay.v1", "baseVersion": BASE_VERSION,
            "activeVersion": version_sha, "parentVersion": None,
            "publicContract": {"fields": self_fields(), "unchanged": True},
            "sourceManifestSha256": source_manifest_sha, "sourceSelection": "portable-local-r1",
            "geometryProof": {"schema": "ctamap.native-metadata-geometry-proof.v1", "sha256": "d" * 64, "mode": "recompute"},
            "parentImagesSha256": "e" * 64,
            "manifestSha256ByScope": {"1994/county": manifest_sha}, "rows": [row],
        }
        sidecar_raw = (json.dumps(sidecar, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
        sidecar_path = work / "sidecar.json"
        sidecar_path.write_bytes(sidecar_raw)
        sidecar_sha = _sha(sidecar_raw)
        named = {
            "year": 1994, "level": "county", "featureId": FEATURE_ID, "fid": 2627,
            "parentCode": row["parentCode"], "parentName": row["parentName"], "parentFid": None,
            "sources": sources, "parentEntity": parent_entity,
            "catalogFeatureId": FEATURE_ID, "catalogGeometryId": GEOM_SHA,
            "catalogBaseParentCode": "379000", "catalogNextParentCode": "372400",
        }
        report = {
            "schema": "ctamap-native-feature-update-plan-v1", "command": "plan",
            "baselineRoot": {"baseVersion": BASE_VERSION, "rootIndexSha256": ROOT_INDEX, "manifestSha256": BASE_MANIFEST},
            "producer": {"schema": "ctamap-native-feature-patch-build-summary-v1",
                         "baseVersion": BASE_VERSION, "parentVersion": None,
                         "version": {"key": version_key, "bytes": len(version_raw), "sha256": version_sha},
                         "scopes": version["scopes"], "objects": [], "rollback": {}, "warnings": []},
            "affected": [{"featureId": FEATURE_ID, "year": 1994, "level": "county", "op": "update",
                          "oldFid": 2627, "newFid": 2627, "oldFeatureSha256": PRE_SHA,
                          "newFeatureSha256": POST_SHA, "oldGeometrySha256": GEOM_SHA,
                          "newGeometrySha256": GEOM_SHA, "provinceCode": "370000"}],
            "validation": {"ok": True, "conclusion": "accepted", "errors": [], "warnings": []},
            "metadataProof": {
                "geometryProofSha256": "d" * 64, "parentImagesSha256": "e" * 64,
                "sourceManifestSha256": source_manifest_sha, "sourceSelection": "portable-local-r1",
                "privateParentLink": {"sha256": sidecar_sha, "bytes": len(sidecar_raw)},
                "scopes": {"1994/county": {"targets": {"2627": {
                    "featureId": FEATURE_ID, "baseFid": 2627, "nextFid": 2627,
                    "baseGeomBlobSha256": GEOM_SHA, "nextGeomBlobSha256": GEOM_SHA}}}},
                "parentImages": {"namedParentImages": [named]},
            },
        }
        report_raw = (json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
        report_path = work / "report.json"
        report_path.write_bytes(report_raw)
        report_sha = _sha(report_raw)

        # Legal private catalog fixture with manifest/geometry/feature tables.
        catalog_path = work / "catalog.sqlite"
        con = sqlite3.connect(str(catalog_path))
        con.execute("CREATE TABLE feature (year INTEGER, level TEXT, province TEXT, fid INTEGER, "
                    "feature_id TEXT, geometry_id TEXT, properties TEXT)")
        con.execute("CREATE UNIQUE INDEX idx_feature_feature_id ON feature(feature_id)")
        con.execute("CREATE TABLE geometry (geometry_id TEXT PRIMARY KEY, body TEXT)")
        con.execute("CREATE TABLE manifest (body TEXT)")
        props = dict(post_props)
        props["identity"] = {"nativeFid": 2627, "parentCode": "372400"}
        con.execute("INSERT INTO feature VALUES (?,?,?,?,?,?,?)",
                    (1994, "county", "370000", 2627, FEATURE_ID, GEOM_SHA,
                     json.dumps(props, ensure_ascii=False, separators=(",", ":"))))
        con.execute("INSERT INTO geometry VALUES (?,?)", (GEOM_SHA, "null"))
        manifest_body = {
            "schemaVersion": 2, "mode": "local", "label": "portable test catalog",
            "years": [{"year": 1994, "sourceYear": 1994, "inherited": False,
                       "levels": {"province": [], "prefecture": [],
                                  "county": [{"code": "370000", "name": "山东省", "count": 1,
                                              "bbox": [116.0, 37.0, 116.1, 37.1]}]}}],
        }
        con.execute("INSERT INTO manifest VALUES (?)", (json.dumps(manifest_body, ensure_ascii=False),))
        con.commit(); con.close()

        diff_root = work / "diff_root"
        diffs = [(diff_root / "changes" / "diffs" / "1994.json")]
        diffs[0].parent.mkdir(parents=True, exist_ok=True)
        diff_raw = b"[]\n"
        diffs[0].write_bytes(diff_raw)

        # Build pin via candidate CLI.
        pin_path = work / "pin.json"
        env = dict(os.environ)
        proc = __import__("subprocess").run(
            [sys.executable, "-I", "-B", "-X", "utf8", str(TOOLS / "native_metadata_consumer_pin.py"), "build-pin",
             "--report", str(report_path), "--trusted-report-sha256", report_sha,
             "--sidecar", str(sidecar_path), "--package-dir", str(pkg),
             "--source-root", str(source_root), "--source-manifest", str(source_manifest_path),
             "--trusted-source-manifest-sha256", source_manifest_sha,
             "--private-catalog", str(catalog_path), "--diff-root", str(diff_root),
             "--diff-years", "1994", "--out", str(pin_path)],
            cwd=str(WEB_NEXT), env=env, capture_output=True, text=True, encoding="utf-8",
        )
        if proc.returncode != 0:
            raise AssertionError(f"build-pin failed: {proc.stderr} {proc.stdout}")
        pin_sha = json.loads(proc.stdout)["pinSha256"]
        base_cfg = {
            "schema": "ctamap.private.metadata-consumer-config.v1",
            "expectedActiveVersion": version_sha, "expectedBaseVersion": BASE_VERSION,
            "expectedSourceSelection": "portable-local-r1",
            "reportPath": str(report_path), "reportTrustedSha256": report_sha,
            "sidecarPath": str(sidecar_path), "packageDir": str(pkg),
            "pinPath": str(pin_path), "pinTrustedSha256": pin_sha,
            "sourceRoot": str(source_root), "sourceManifestPath": str(source_manifest_path),
            "sourceManifestTrustedSha256": source_manifest_sha,
            "privateCatalogPath": str(catalog_path), "diffRoot": str(diff_root),
            "staticDiffYears": [1994],
        }
        return {
            "work": work, "version_sha": version_sha, "feature_id": FEATURE_ID,
            "report_path": report_path, "sidecar_path": sidecar_path,
            "package_dir": pkg, "catalog_path": catalog_path, "diff_root": diff_root,
            "pin_path": pin_path, "base_cfg": base_cfg, "source_root": source_root,
            "source_manifest_path": source_manifest_path, "source_manifest_sha": source_manifest_sha,
        }

    def test_00_repo_root_resolution_no_hardcoded_local_fallback(self):
        plan_mod = _load_module(TOOLS / "native_metadata_update_plan.py",
                                "portable_metadata_plan_repo_root")
        saved_env = os.environ.pop("CTAMAP_REPO_ROOT", None)
        try:
            # No flag/env -> source-relative root (never a machine-specific path).
            self.assertEqual(Path(plan_mod._resolve_repo_root(None)).resolve(), WEB_NEXT.resolve())
            explicit = self.fixture["work"] / "explicit-repo"
            explicit.mkdir(exist_ok=True)
            self.assertEqual(Path(plan_mod._resolve_repo_root(str(explicit))).resolve(),
                             explicit.resolve())
            os.environ["CTAMAP_REPO_ROOT"] = str(explicit)
            self.assertEqual(Path(plan_mod._resolve_repo_root(None)).resolve(), explicit.resolve())
            os.environ.pop("CTAMAP_REPO_ROOT", None)
            # Copied tree without sibling producer: no implicit fallback; clear failure, zero writes.
            lone = self.fixture["work"] / "lone_tree"
            lone_tools = lone / "tools"
            lone_tools.mkdir(parents=True)
            for name in ("native_metadata_update_plan.py", "native_metadata_guard.py"):
                shutil.copy2(TOOLS / name, lone_tools / name)
            lone_mod = _load_module(lone_tools / "native_metadata_update_plan.py",
                                    "portable_metadata_plan_lone")
            lone_root = Path(lone_mod._resolve_repo_root(None)).resolve()
            self.assertEqual(lone_root, lone.resolve())
            self.assertFalse(any(lone_root.glob("native-features*")))
            with self.assertRaises(lone_mod.MetadataPlanError) as cm:
                lone_mod.load_producer(lone_root)
            self.assertEqual(cm.exception.code, "repo_invalid")
            self.assertIn("--repo-root", cm.exception.message)
            self.assertIn("CTAMAP_REPO_ROOT", cm.exception.message)
            self.assertEqual(sorted(p.name for p in lone.iterdir()), ["tools"])
        finally:
            if saved_env is not None:
                os.environ["CTAMAP_REPO_ROOT"] = saved_env
            else:
                os.environ.pop("CTAMAP_REPO_ROOT", None)

    def test_01_config_report_trusted_sha_mismatch_fails_closed(self):
        cfg_path = self.fixture["work"] / "cfg-report-mismatch.json"
        cfg = json.loads(json.dumps(self.fixture["base_cfg"]))
        cfg["reportTrustedSha256"] = "1" * 64
        cfg_sha = _write_cfg(cfg_path, cfg)  # recompute config pin as attacker would
        with self.assertRaises(self.consumer.GUARD.MetadataPlanError) as cm:
            self.consumer.verify_consumer_config(str(cfg_path), cfg_sha, "catalog")
        self.assertEqual(cm.exception.code, "report_trusted_sha_mismatch")
        # Valid config still works.
        good_path = self.fixture["work"] / "cfg-good.json"
        good_sha = _write_cfg(good_path, self.fixture["base_cfg"])
        ok = self.consumer.verify_consumer_config(str(good_path), good_sha, "catalog")
        self.assertTrue(ok["ok"])

    def _write_build_tree(self, path: Path):
        rows_by_year = {1994: []}
        (path / "public" / "changes" / "diffs").mkdir(parents=True, exist_ok=True)
        for year in range(1949, 2027):
            pkg = path / "runtime" / "cloud-release" / "packages" / str(year)
            pkg.mkdir(parents=True, exist_ok=True)
            rows = [{"featureId": f"f-{year}", "year": year, "level": "county",
                     "provinceCode": "370000", "name": "x", "code": "000000"}]
            _write_json(pkg / "search.json", {"results": rows})
            diff_src = self.fixture["diff_root"] / "changes" / "diffs" / f"{year}.json"
            dst_diff = path / "public" / "changes" / "diffs" / f"{year}.json"
            dst_diff.write_bytes(diff_src.read_bytes() if diff_src.exists() else b"[]\n")

    def _load_hook(self, rel: str, name: str):
        return _load_module(ROOT / rel, name)

    def test_02_env_pair_and_normal_catalog_diff_build_review_hooks(self):
        # Local paths config for frozen server modules.
        example = json.loads((ROOT / "runtime" / "paths.example.json").read_text(encoding="utf-8"))
        anydir = self.fixture["work"] / "empty-dir"
        anydir.mkdir(exist_ok=True)
        paths_cfg = {}
        for key in example:
            paths_cfg[key] = str(self.fixture["catalog_path"] if key == "CTAMAP_CATALOG" else anydir)
        paths_file = self.fixture["work"] / "paths.json"
        _write_json(paths_file, paths_cfg)

        saved = {k: os.environ.get(k) for k in (
            GENV, GENV_SHA, "CTAMAP_CATALOG", "CTAMAP_PATHS_FILE")}
        try:
            for k in (GENV, GENV_SHA):
                os.environ.pop(k, None)
            os.environ["CTAMAP_CATALOG"] = str(self.fixture["catalog_path"])
            os.environ["CTAMAP_PATHS_FILE"] = str(paths_file)

            # --- build checker ---
            build_root = self.fixture["work"] / "build_tree"
            self._write_build_tree(build_root)
            cfg_build = json.loads(json.dumps(self.fixture["base_cfg"]))
            cfg_build["diffRoot"] = str(build_root / "public")
            cfg_build_path = self.fixture["work"] / "cfg-build.json"
            cfg_build_sha = _write_cfg(cfg_build_path, cfg_build)
            chk = self._load_hook("qa/check_change_context.py", "portable_check_context")
            chk.ROOT = build_root
            chk.check_diffs()  # both absent = legacy
            os.environ[GENV] = str(cfg_build_path)
            with self.assertRaises(ValueError) as cm:
                chk.check_diffs()
            self.assertIn("metadata_consumer_config_incomplete", str(cm.exception))
            os.environ.pop(GENV, None)
            os.environ[GENV_SHA] = cfg_build_sha
            with self.assertRaises(ValueError):
                chk.check_diffs()
            os.environ[GENV] = ""
            os.environ[GENV_SHA] = ""
            with self.assertRaises(ValueError):
                chk.check_diffs()
            os.environ[GENV] = str(cfg_build_path)
            os.environ[GENV_SHA] = cfg_build_sha
            chk.check_diffs()  # valid config

            # --- catalog handler (valid manifest fixture => 200) ---
            for k in (GENV, GENV_SHA):
                os.environ.pop(k, None)
            if str(ROOT / "server") not in sys.path:
                sys.path.insert(0, str(ROOT / "server"))
            cat = self._load_hook("server/catalog.py", "portable_catalog")
            self.assertIsNone(cat._metadata_consumer_pin_error())
            cfg_cat_path = self.fixture["work"] / "cfg-cat.json"
            cfg_cat_sha = _write_cfg(cfg_cat_path, self.fixture["base_cfg"])
            os.environ[GENV] = str(cfg_cat_path)
            self.assertEqual(cat._metadata_consumer_pin_error(), "metadata_consumer_config_incomplete")
            os.environ.pop(GENV, None)
            os.environ[GENV_SHA] = cfg_cat_sha
            self.assertEqual(cat._metadata_consumer_pin_error(), "metadata_consumer_config_incomplete")
            os.environ[GENV] = str(cfg_cat_path)
            os.environ[GENV_SHA] = cfg_cat_sha
            self.assertIsNone(cat._metadata_consumer_pin_error())
            h = _FakeHandler()
            cat._handle_catalog(h, {"year": "1994"})
            self.assertEqual(h.status, 200)
            self.assertEqual(json.loads(h.wfile.getvalue().decode("utf-8"))["year"], 1994)
            hf = _FakeHandler()
            cat._handle_features(hf, {"year": "1994", "level": "county", "province": "370000"})
            self.assertEqual(hf.status, 200)
            bad_cfg = json.loads(json.dumps(self.fixture["base_cfg"]))
            bad_cfg["expectedBaseVersion"] = "9" * 64
            bad_path = self.fixture["work"] / "cfg-bad.json"
            bad_sha = _write_cfg(bad_path, bad_cfg)
            os.environ[GENV] = str(bad_path)
            os.environ[GENV_SHA] = bad_sha
            hb = _FakeHandler()
            cat._handle_catalog(hb, {"year": "1994"})
            self.assertEqual(hb.status, 409)
            self.assertEqual(json.loads(hb.wfile.getvalue().decode("utf-8"))["code"], "wrong_base_version")

            # --- serve diff hook ---
            serve = self._load_hook("server/serve.py", "portable_serve")
            dummy = types.SimpleNamespace(server=types.SimpleNamespace(dist_root=self.fixture["diff_root"]))
            for k in (GENV, GENV_SHA):
                os.environ.pop(k, None)
            self.assertIsNone(serve.PreviewHandler._metadata_consumer_diff_error(dummy, 1994))
            cfg_serve_path = self.fixture["work"] / "cfg-serve.json"
            cfg_serve_sha = _write_cfg(cfg_serve_path, self.fixture["base_cfg"])
            os.environ[GENV] = str(cfg_serve_path)
            self.assertEqual(serve.PreviewHandler._metadata_consumer_diff_error(dummy, 1994),
                             "metadata_consumer_config_incomplete")
            os.environ.pop(GENV, None)
            os.environ[GENV_SHA] = cfg_serve_sha
            self.assertEqual(serve.PreviewHandler._metadata_consumer_diff_error(dummy, 1994),
                             "metadata_consumer_config_incomplete")
            os.environ[GENV] = str(cfg_serve_path)
            os.environ[GENV_SHA] = cfg_serve_sha
            self.assertIsNone(serve.PreviewHandler._metadata_consumer_diff_error(dummy, 1994))
            # tamper diff file -> mismatch (restore after)
            diff_file = self.fixture["diff_root"] / "changes" / "diffs" / "1994.json"
            original = diff_file.read_bytes()
            diff_file.write_bytes(b"[1]\n")
            self.assertEqual(serve.PreviewHandler._metadata_consumer_diff_error(dummy, 1994), "diff_pin_mismatch")
            diff_file.write_bytes(original)

            # --- export_reviewed hook ---
            props_db = self.fixture["work"] / "proposals.sqlite"
            con = sqlite3.connect(str(props_db))
            con.execute("CREATE TABLE proposals (id INTEGER PRIMARY KEY, year INTEGER, level TEXT, province TEXT, "
                        "feature_id TEXT, name TEXT, field TEXT, old_value TEXT, new_value TEXT, status TEXT, "
                        "reason TEXT, source TEXT, dedupe_key TEXT, created_at TEXT)")
            con.execute("INSERT INTO proposals VALUES (1,1994,'county','370000',?,'乐陵市','name','乐陵市','乐陵市',"
                        "'accepted','','','k','2026-01-01')", (FEATURE_ID,))
            con.commit(); con.close()
            exp = self._load_hook("tools/export_reviewed.py", "portable_export_reviewed")
            out_m = self.fixture["work"] / "out_missing"
            out_m.mkdir()
            for k in (GENV, GENV_SHA):
                os.environ.pop(k, None)
            legacy = exp.export_reviewed(str(props_db), str(self.fixture["catalog_path"]),
                                          str(out_m), version="legacy")
            self.assertEqual(legacy["revision"], "legacy")
            out_b = self.fixture["work"] / "out_bad"
            out_b.mkdir()
            cfg_exp_path = self.fixture["work"] / "cfg-exp.json"
            cfg_exp_sha = _write_cfg(cfg_exp_path, self.fixture["base_cfg"])
            os.environ[GENV] = str(cfg_exp_path)
            with self.assertRaises(exp.ExportError) as cm:
                exp.export_reviewed(str(props_db), str(self.fixture["catalog_path"]),
                                    str(out_b), version="m")
            self.assertIn("metadata_consumer_config_incomplete", str(cm.exception))
            self.assertFalse(any(out_b.iterdir()))
            os.environ[GENV_SHA] = cfg_exp_sha
            ok = exp.export_reviewed(str(props_db), str(self.fixture["catalog_path"]),
                                     str(out_b), version="ok")
            self.assertEqual(ok["revision"], "ok")
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


def self_fields():
    return ["featureId", "code", "name", "level", "provinceCode", "provinceName", "year", "kind"]


if __name__ == "__main__":
    unittest.main(verbosity=2)
