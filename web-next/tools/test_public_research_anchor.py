#!/usr/bin/env python3
"""Reusable tests for the public research projection and its VCS fixed point."""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import build_public_research as brm  # noqa: E402

EXPECTED_ALLOWLIST_SHA256 = "614ef4c7dce5513fa85dd179bbc141ca2c171dfc541a3dcb2bcd84c6fca30627"
EXPECTED_PUBLIC_LOCK_SHA256 = "497676b6bd720a9458fee751f2ed933fa2ba2f42f36c447ef54ec2e8a142d058"
EXPECTED_SUMMARY_SHA256 = "7acb6b1efd880c334d4034c1602ef7885d9eb8683ba7f5e351f89f196aa90398"
EXPECTED_SUMMARY_LF_SHA256 = "85c78c43c938179153b64e0871796b502f871a87856309112b83c256dcb82f23"
DISPLAY_SIGNAL_KEYS = re.compile(
    r"(?i)^(?:years?|year_elements|download|downloads|download_url|release|"
    r"published|published_release|new_release|notices|api|api_url)$"
)


def sha_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def walk_keys(obj):
    if isinstance(obj, dict):
        for key, value in obj.items():
            yield str(key)
            yield from walk_keys(value)
    elif isinstance(obj, (list, tuple)):
        for value in obj:
            yield from walk_keys(value)


def rewrite_digest(doc: dict) -> dict:
    body = {key: value for key, value in doc.items() if key != "content_sha256"}
    body["content_sha256"] = brm.canonical_digest(body)
    return body


class PublicResearchAnchorTests(unittest.TestCase):
    def setUp(self):
        self.repo = ROOT
        self.allowlist = self.repo / brm.DEFAULT_ALLOWLIST_REL
        self.summary = self.repo / brm.DEFAULT_SUMMARY_REL
        self.output_dir = self.repo / brm.DEFAULT_OUTPUT_REL
        self.lock_path = self.repo / brm.DEFAULT_LOCK_REL

    def test_committed_allowlist_and_summary_are_vcs_fixed_points(self):
        self.assertEqual(sha_bytes(self.allowlist.read_bytes()), EXPECTED_ALLOWLIST_SHA256)
        raw = self.summary.read_bytes()
        self.assertEqual(sha_bytes(raw), EXPECTED_SUMMARY_SHA256)
        lf = raw.replace(b"\r\n", b"\n")
        self.assertEqual(sha_bytes(lf), EXPECTED_SUMMARY_LF_SHA256)
        allowlist = json.loads(self.allowlist.read_text(encoding="utf-8"))
        self.assertEqual(allowlist["authorized_summary"]["sha256"], EXPECTED_SUMMARY_SHA256)
        self.assertEqual(allowlist["authorized_summary"]["sha256_lf"], EXPECTED_SUMMARY_LF_SHA256)
        self.assertEqual(allowlist["public_scope"]["authorized_categories"], [])
        self.assertEqual(allowlist["public_scope"]["authorized_item_ids"], {})

    def test_committed_public_lock_matches_allowlist_not_self_declared_scope(self):
        self.assertEqual(sha_bytes(self.lock_path.read_bytes()), EXPECTED_PUBLIC_LOCK_SHA256)
        lock = json.loads(self.lock_path.read_text(encoding="utf-8"))
        auth = lock["authorization"]
        self.assertEqual(auth["allowlist_sha256"], EXPECTED_ALLOWLIST_SHA256)
        self.assertEqual(auth["summary_sha256"], EXPECTED_SUMMARY_SHA256)
        self.assertEqual(auth["authorized_categories"], [])
        self.assertEqual(auth["authorized_item_ids"], {})
        expected = brm.build_expected(self.allowlist, self.summary)
        self.assertEqual(self.lock_path.read_bytes(), expected["lock_bytes"])

    def test_committed_anchor_verifies_cleanly(self):
        self.assertEqual(brm.verify_committed_anchor(self.repo), [])

    def test_crlf_and_lf_summary_inputs_produce_identical_public_output(self):
        raw = self.summary.read_bytes()
        self.assertIn(b"\r\n", raw)
        with tempfile.TemporaryDirectory(prefix="public-research-lf-") as tmp:
            lf_path = Path(tmp) / "aggregate_v2_lf.json"
            lf_path.write_bytes(raw.replace(b"\r\n", b"\n"))
            expected_raw = brm.build_expected(self.allowlist, self.summary)
            expected_lf = brm.build_expected(self.allowlist, lf_path)
            self.assertEqual(expected_raw["docs_raw"], expected_lf["docs_raw"])
            self.assertEqual(expected_raw["lock_bytes"], expected_lf["lock_bytes"])

    def test_public_projection_has_zero_internal_or_itemized_entries(self):
        allowlist = json.loads(self.allowlist.read_text(encoding="utf-8"))
        markers = [m.lower() for m in (allowlist.get("forbidden_markers") or brm.DEFAULT_FORBIDDEN_MARKERS)]
        for name in brm.ALL_ORDER:
            path = self.output_dir / f"research_manifest.{name}.json"
            text = path.read_text(encoding="utf-8")
            lowered = text.lower()
            for marker in markers:
                self.assertNotIn(marker, lowered, f"{name} leaked marker {marker}")
            self.assertNotRegex(text, r"(?<![A-Za-z0-9])[A-Za-z]:[\\/]")
            doc = json.loads(text)
            if name != "index":
                self.assertEqual(doc.get("reviewed_items"), [])
            for key in walk_keys(doc):
                self.assertIsNone(DISPLAY_SIGNAL_KEYS.match(key), f"display/release key {key} in {name}")
        index = json.loads((self.output_dir / "research_manifest.index.json").read_text(encoding="utf-8"))
        scope = index["public_scope"]
        self.assertEqual(scope["available_scope"]["authorized_categories"], [])
        self.assertEqual(scope["available_scope"]["authorized_item_ids"], {})
        self.assertEqual(scope["authorized_summary"]["sha256"], EXPECTED_SUMMARY_SHA256)
        self.assertEqual(scope["available_scope"]["itemized_notices"], "explicit_allowlist_only")

    def test_forged_lock_extra_item_denied_by_empty_committed_allowlist(self):
        with tempfile.TemporaryDirectory(prefix="public-research-forged-") as tmp:
            base = Path(tmp)
            allowlist = base / "allowlist.json"
            output_dir = base / "research-public"
            lock_path = base / "research-public-lock.json"
            shutil.copyfile(self.allowlist, allowlist)
            shutil.copytree(self.output_dir, output_dir)
            # Forge a public topology doc carrying an extra injected item.
            topo_path = output_dir / "research_manifest.topology.json"
            topo = json.loads(topo_path.read_text(encoding="utf-8"))
            topo["reviewed_items"] = [{
                "id": "injected-item",
                "source": "R1+NLD",
                "change": "forged extra item",
                "application": {"status": "effective_local_delivery"},
                "review": {"status": "approved"},
            }]
            topo = rewrite_digest(topo)
            topo_bytes = (brm.serialize(topo)).encode("utf-8")
            topo_path.write_bytes(topo_bytes)
            index_path = output_dir / "research_manifest.index.json"
            index = json.loads(index_path.read_text(encoding="utf-8"))
            index["category_manifests"]["topology"]["sha256"] = topo["content_sha256"]
            index = rewrite_digest(index)
            index_bytes = (brm.serialize(index)).encode("utf-8")
            index_path.write_bytes(index_bytes)
            # Self-sign a lock that pins the forged docs and authorizes the extra item.
            lock = json.loads(self.lock_path.read_text(encoding="utf-8"))
            lock["files"]["topology"]["bytes"] = len(topo_bytes)
            lock["files"]["topology"]["fileSha256"] = sha_bytes(topo_bytes)
            lock["files"]["topology"]["contentSha256"] = topo["content_sha256"]
            lock["files"]["index"]["bytes"] = len(index_bytes)
            lock["files"]["index"]["fileSha256"] = sha_bytes(index_bytes)
            lock["files"]["index"]["contentSha256"] = index["content_sha256"]
            lock["indexCategorySha256"]["topology"] = topo["content_sha256"]
            lock["authorization"]["authorized_item_ids"] = {"topology": ["injected-item"]}
            lock_path.write_text(
                json.dumps(lock, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
            errors = brm.verify_committed_anchor(
                self.repo,
                allowlist_path=allowlist,
                summary_path=self.summary,
                output_dir=output_dir,
                lock_path=lock_path,
            )
            self.assertIn("authorization_denied:lock_authorized_item_ids_mismatch", errors)
            self.assertIn("public_doc_bytes_mismatch:topology", errors)
            self.assertIn("public_doc_bytes_mismatch:index", errors)
            self.assertIn("lock_bytes_mismatch", errors)

    def test_tampered_public_doc_is_rejected(self):
        with tempfile.TemporaryDirectory(prefix="public-research-doc-") as tmp:
            base = Path(tmp)
            allowlist = base / "allowlist.json"
            output_dir = base / "research-public"
            lock_path = base / "research-public-lock.json"
            shutil.copyfile(self.allowlist, allowlist)
            shutil.copytree(self.output_dir, output_dir)
            shutil.copyfile(self.lock_path, lock_path)
            doc_path = output_dir / "research_manifest.topology.json"
            doc_path.write_text(
                doc_path.read_text(encoding="utf-8") + " \n", encoding="utf-8"
            )
            errors = brm.verify_committed_anchor(
                self.repo,
                allowlist_path=allowlist,
                summary_path=self.summary,
                output_dir=output_dir,
                lock_path=lock_path,
            )
            self.assertIn("public_doc_bytes_mismatch:topology", errors)


if __name__ == "__main__":
    unittest.main()
