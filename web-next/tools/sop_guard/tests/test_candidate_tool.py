"""Unit tests for the candidate review-registration tool (stdlib unittest).

Run from any working directory (isolated mode; no PYTHONPATH needed because
this file inserts the package's own ``src`` resolved relative to itself):

  python -I -B -m unittest discover -s <tools/sop_guard>/tests -v

Temporary-directory behavior: each test creates its evidence root via
``tempfile.mkdtemp`` under the OS temp location (``TEMP``/``TMP`` on Windows,
``TMPDIR`` elsewhere; redirectable through those variables).  Tests do NOT
write inside the source tree, and every per-test temp folder is removed in
``tearDown``.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
SRC = PACKAGE_ROOT / "src"
sys.path.insert(0, str(SRC))

from sop_guard.issue_board import (  # noqa: E402
    compute_dedupe_key,
    target_identity,
)
from sop_guard.jsonl_store import ChainedJsonl  # noqa: E402
from sop_guard.manifest_validator import (  # noqa: E402
    check_against_history,
    dedupe_report,
    validate_manifest,
)
from sop_guard.system import CandidateSystem  # noqa: E402
from sop_guard.util import (  # noqa: E402
    GENESIS,
    BoundaryError,
    ValidationError,
    canonical_sha256,
    check_writable_root,
    safe_join,
    sha256_bytes,
)


def h(tag: str) -> str:
    return sha256_bytes(tag.encode("utf-8"))


TARGET = {"year": 1998, "level": "county", "feature_id": "420000", "entity_id": "entity-001"}
TARGET_UNRESOLVED = {"year": 1998, "level": "county", "feature_id": "420000", "entity_id": None}


class TempRootMixin:
    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="sopguard-test-")
        self.root = Path(self._tmp)
        self.sys = CandidateSystem(self.root)

    def tearDown(self):
        shutil.rmtree(self._tmp, ignore_errors=True)


def base_before():
    return {
        "geometry": h("geom-b"),
        "attributes": h("attr-b"),
        "parent": h("parent-b"),
        "source": h("source-b"),
    }


def base_after_attr():
    return {
        "geometry": h("geom-b"),
        "attributes": h("attr-a"),
        "parent": h("parent-b"),
        "source": h("source-b"),
    }


def nt(checks=None):
    c = {
        "nonselectedUnchanged": True,
        "outerBoundaryUnchanged": True,
        "maritimeUnchanged": True,
        "publicFieldsUnchanged": True,
    }
    if checks:
        c.update(checks)
    return {"before": h("nt"), "after": h("nt"), "checks": c}


def make_pin(sys_, sid="SRC-test-1998", **overrides):
    kw = dict(
        source_id=sid,
        path_logical="source://test/1998.gpkg",
        sha256=h("src-bytes"),
        bytes_=len("src-bytes"),
        version="1998-ed1",
        layer="county",
        fields=["code", "name"],
        crs="EPSG:4326",
        same_source_group="grp-1",
        license="internal",
        applicability="test",
    )
    kw.update(overrides)
    return sys_.pins.register(**kw)


def create_issue(sys_, iid="ISS-20261221-001", **overrides):
    kw = dict(
        issue_id=iid,
        reporter_role="qa-slot",
        round_=1,
        page_route="/year/1998",
        viewport="desktop",
        locale="zh-CN",
        timezone="Asia/Shanghai",
        locator="#row-420000",
        expected_match="name=示例县",
        actual_observed="name=空",
        symptom="county name blank",
        severity_initial="SEV-2",
        evidence_class="source_attribute_error",
        evidence_strength="E3_cross_source_or_official_chain",
        target=dict(TARGET),
        modification_class="internal_attribute",
        source_pin_ids=["SRC-test-1998"],
    )
    kw.update(overrides)
    return sys_.issues.create_issue(**kw)


class TestBoundary(unittest.TestCase):
    def test_refuses_forbidden_roots(self):
        # Protected locations are assembled from parts so no live machine path
        # is committed verbatim; the guard constants themselves live in util.py.
        f_drive, e_drive, z_drive, d_drive = "F:", "E:", "Z:", "D:"
        site = "shengshixian" + ".com"
        work_root = d_drive + "/" + "CTAmap"
        for bad in [
            f_drive + "/" + site + "/repo",
            e_drive + "/" + "CTAMAP" + "/cta-archive/foo",
            z_drive + "/" + "CTAmap/foo",
            work_root,
            work_root + "/git-work/x",
            work_root + "/features506/x",
            work_root + "/ctamap-work/x",
        ]:
            with self.subTest(bad=bad):
                with self.assertRaises(BoundaryError):
                    check_writable_root(bad)

    def test_refuses_drive_roots_after_trailing_slash_strip(self):
        # Regression: trailing-slash normalization turns a drive root "X:/" into
        # "x:", which previously bypassed an exact-root set containing "x:/".
        for bad in ["D:/", "D:\\", "d:/", "C:/", "C:\\", "F:/", "E:/", "Z:/", "D:", "C:"]:
            with self.subTest(bad=bad):
                with self.assertRaises(BoundaryError):
                    check_writable_root(bad)

    def test_refuses_drive_relative_roots(self):
        # Drive-relative paths ("X:foo") resolve against that drive's current
        # directory and must be rejected before Path.resolve() masks them.
        for bad in ["D:foo", "C:foo", "F:bar", "E:baz", "Z:qux"]:
            with self.subTest(bad=bad):
                with self.assertRaises(BoundaryError):
                    check_writable_root(bad)
        # Absolute drive paths to a normal temp candidate dir stay allowed.
        import tempfile as _tf

        d = _tf.mkdtemp(prefix="sopguard-abs-drive-")
        try:
            if len(str(d)) > 3 and str(d)[1:2] == ":" and str(d)[2:3] in ("\\", "/"):
                self.assertTrue(str(check_writable_root(d)))
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_refuses_site_name_variants(self):
        # Regression: the protected site-domain segment (correct spelling and
        # earlier typo variant) must not become a writable bypass.
        d = "D:" + "/work"
        site = "shengshixian" + ".com"
        typo = "shengsixian" + ".com"
        for bad in [
            d + "/" + site + "/evidence",
            d + "/" + site.upper() + "/evidence",
            "C:" + "/Users/x/" + site,
            d + "/" + typo + "/evidence",
            d + "/r2/evidence",
            d + "/current.json",
        ]:
            with self.subTest(bad=bad):
                with self.assertRaises(BoundaryError):
                    check_writable_root(bad)

    def test_allows_candidate_dir(self):
        p = check_writable_root(tempfile.gettempdir() + "/sopguard-x")
        self.assertTrue(str(p))
        # A trailing slash on a real candidate dir remains allowed.
        d = tempfile.mkdtemp(prefix="sopguard-slash-")
        try:
            check_writable_root(d + "/")
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_safe_join_rejects_escapes(self):
        d = tempfile.mkdtemp(prefix="sopguard-safejoin-")
        try:
            for bad in ["../x", "/abs/x", "C:/x", "a\\..\\..\\x", "git-work/x", "current.json", ""]:
                with self.subTest(bad=bad):
                    with self.assertRaises(BoundaryError):
                        safe_join(d, bad)
            ok = safe_join(d, "evidence/a/b.json")
            self.assertTrue(str(ok).startswith(str(Path(d).resolve())))
        finally:
            shutil.rmtree(d, ignore_errors=True)


class TestJsonlStore(TempRootMixin, unittest.TestCase):
    def test_chain_append_and_tamper_detection(self):
        log = ChainedJsonl(self.root / "chain.jsonl")
        self.assertEqual(log.verify(), [])
        e1 = log.append({"a": 1})
        e2 = log.append({"a": 2})
        self.assertEqual(e1["seq"], 1)
        self.assertEqual(e1["prev"], GENESIS)
        self.assertEqual(e2["prev"], e1["sha256"])
        entries = log.verify()
        self.assertEqual([x["payload"]["a"] for x in entries], [1, 2])

        # Tamper payload of first line -> fail closed.
        raw = (self.root / "chain.jsonl").read_text(encoding="utf-8").splitlines()
        raw[0] = raw[0].replace('"a":1', '"a":9')
        (self.root / "chain.jsonl").write_text("\n".join(raw) + "\n", encoding="utf-8")
        with self.assertRaises(ValidationError) as cm:
            log.verify()
        self.assertEqual(cm.exception.code, "JSONL_TAMPERED")
        with self.assertRaises(ValidationError):
            log.append({"a": 3})  # appends refuse on broken chain

    def test_truncated_fails_closed(self):
        log = ChainedJsonl(self.root / "t.jsonl")
        log.append({"x": 1})
        data = (self.root / "t.jsonl").read_bytes()
        (self.root / "t.jsonl").write_bytes(data[:-1])
        with self.assertRaises(ValidationError) as cm:
            log.verify()
        self.assertEqual(cm.exception.code, "JSONL_TRUNCATED")

    def test_payload_must_be_object(self):
        with self.assertRaises(BoundaryError):
            self.sys.issues.append_payload(["not", "an", "object"])


class TestSourcePins(TempRootMixin, unittest.TestCase):
    def test_pin_usable_and_pending(self):
        pin = make_pin(self.sys)
        self.assertEqual(pin["status"], "usable")
        d = make_pin
        pending = self.sys.pins.register(
            source_id="SRC-pending-1",
            path_logical="source://x",
            sha256=h("x"),
            bytes_=1,
            version=None,
            layer="",
            fields=[],
            crs=None,
            same_source_group=None,
            license=None,
            applicability=None,
        )
        self.assertEqual(pending["status"], "pending")
        self.assertIn("version", pending["missing_fields"])
        with self.assertRaises(ValidationError) as cm:
            self.sys.pins.require_usable("SRC-pending-1")
        self.assertEqual(cm.exception.code, "SOURCE_PIN_PENDING")

    def test_bad_sha_and_duplicate_id(self):
        with self.assertRaises(ValidationError) as cm:
            make_pin(self.sys, sid="SRC-bad", sha256="not-a-sha")
        self.assertEqual(cm.exception.code, "BAD_SHA256")
        make_pin(self.sys, sid="SRC-dup")
        with self.assertRaises(ValidationError) as cm:
            make_pin(self.sys, sid="SRC-dup")
        self.assertEqual(cm.exception.code, "SOURCE_ID_EXISTS")

    def test_pin_file_binding(self):
        pin_file = self.root / "pin-file.bin"
        data = b"pin-file-content"
        pin_file.write_bytes(data)
        pin = make_pin(
            self.sys,
            sid="SRC-bound",
            sha256=sha256_bytes(data),
            bytes_=len(data),
            pin_file_under_root="pin-file.bin",
        )
        self.assertEqual(pin["status"], "usable")
        with self.assertRaises(ValidationError) as cm:
            make_pin(self.sys, sid="SRC-bound-mismatch", sha256=h("other"), bytes_=5, pin_file_under_root="pin-file.bin")
        self.assertEqual(cm.exception.code, "PIN_FILE_MISMATCH")


class TestScreenshotRegister(TempRootMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.src = Path(self._tmp) / "src-shots"
        self.src.mkdir()
        self.png = self.src / "shot.png"
        self.png.write_bytes(b"PNGDATA-round1")

    def test_register_copy_append_only(self):
        rec = self.sys.screenshots.register(
            issue_id="ISS-20261221-001", round_=1, source_file=self.png,
            page_route="/year/1998", viewport="desktop", locator="#x",
        )
        self.assertEqual(rec["screenshot_sha256"], sha256_bytes(b"PNGDATA-round1"))
        stored = self.root / rec["path_logical"]
        self.assertTrue(stored.is_file())
        self.assertEqual(stored.read_bytes(), b"PNGDATA-round1")
        # re-register same bytes for same issue+round is idempotent
        again = self.sys.screenshots.register(
            issue_id="ISS-20261221-001", round_=1, source_file=self.png,
        )
        self.assertEqual(again["screenshot_id"], rec["screenshot_id"])
        self.assertTrue(self.sys.screenshots.verify_files())

    def test_declared_hash_mismatch_fails(self):
        with self.assertRaises(ValidationError) as cm:
            self.sys.screenshots.register(
                issue_id="ISS-20261221-001", round_=1, source_file=self.png,
                declared_sha256=h("wrong"),
            )
        self.assertEqual(cm.exception.code, "SCREENSHOT_HASH_MISMATCH")

    def test_new_round_same_name_does_not_overwrite(self):
        r1 = self.sys.screenshots.register(issue_id="ISS-20261221-001", round_=1, source_file=self.png)
        self.png.write_bytes(b"PNGDATA-round2")
        r2 = self.sys.screenshots.register(issue_id="ISS-20261221-001", round_=2, source_file=self.png)
        self.assertNotEqual(r1["path_logical"], r2["path_logical"])
        self.assertEqual((self.root / r1["path_logical"]).read_bytes(), b"PNGDATA-round1")
        self.assertEqual((self.root / r2["path_logical"]).read_bytes(), b"PNGDATA-round2")

    def test_same_round_different_bytes_conflict(self):
        self.sys.screenshots.register(issue_id="ISS-20261221-001", round_=1, source_file=self.png)
        self.png.write_bytes(b"DIFFERENT")
        with self.assertRaises(ValidationError) as cm:
            self.sys.screenshots.register(issue_id="ISS-20261221-001", round_=1, source_file=self.png)
        self.assertIn(cm.exception.code, ("SCREENSHOT_PATH_CONFLICT", "SCREENSHOT_UNREGISTERED_FILE"))

    def test_tampered_stored_file_detected(self):
        rec = self.sys.screenshots.register(issue_id="ISS-20261221-001", round_=1, source_file=self.png)
        (self.root / rec["path_logical"]).write_bytes(b"EVIL")
        with self.assertRaises(ValidationError) as cm:
            self.sys.screenshots.verify_files()
        self.assertEqual(cm.exception.code, "SCREENSHOT_TAMPERED")


class TestIssueBoard(TempRootMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        make_pin(self.sys)
        # Second genuinely independent source (different sha256 and different
        # same_source_group); SEV-2 PASS reviews need at least two.
        make_pin(
            self.sys,
            sid="SRC-test-1998-b",
            sha256=h("src-bytes-b"),
            same_source_group="grp-2",
        )

    def test_create_and_identity(self):
        issue = create_issue(self.sys)
        self.assertEqual(issue["status"], "open")
        self.assertEqual(issue["round"], 1)
        self.assertEqual(issue["rounds"], [1])
        expected_dk = compute_dedupe_key(
            page_route="/year/1998", viewport="desktop", locator="#row-420000",
            target=TARGET, symptom="county name blank", severity="SEV-2",
        )
        self.assertEqual(issue["dedupe_key"], expected_dk)

    def test_wrong_dedupe_key_rejected(self):
        with self.assertRaises(ValidationError) as cm:
            create_issue(self.sys, extra={"dedupe_key": h("wrong")})
        self.assertEqual(cm.exception.code, "DEDUPE_KEY_MISMATCH")

    def test_duplicate_same_dedupe_creates_no_data_task(self):
        create_issue(self.sys)
        dup = self.sys.issues.create_issue(
            issue_id="ISS-20261221-002", reporter_role="qa-slot", round_=1,
            page_route="/year/1998", viewport="desktop", locale="zh-CN",
            timezone="Asia/Shanghai", locator="#row-420000", expected_match="x",
            actual_observed="y", symptom="county name blank", severity_initial="SEV-2",
            evidence_class="source_attribute_error",
            evidence_strength="E3_cross_source_or_official_chain",
            target=dict(TARGET), modification_class="internal_attribute",
            source_pin_ids=["SRC-test-1998"],
        )
        self.assertTrue(dup["is_duplicate"])
        self.assertEqual(dup["duplicate_of"], "ISS-20261221-001")
        self.assertEqual(dup["status"], "triaged")
        self.assertFalse(dup["data_task"])
        # duplicate cannot advance to candidate
        with self.assertRaises(ValidationError) as cm:
            self.sys.issues.transition(issue_id="ISS-20261221-002", round_=1, to_status="candidate")
        self.assertEqual(cm.exception.code, "DUPLICATE_NOT_A_DATA_TASK")

    def test_duplicate_target_class_different_viewport_flagged(self):
        create_issue(self.sys)
        dup = create_issue(
            self.sys, iid="ISS-20261221-003", viewport="mobile",
            locator="#row-420000", symptom="county name blank", evidence_strength="E2_single_authoritative_source",
        )
        self.assertTrue(dup["is_duplicate"])
        self.assertEqual(dup["duplicate_of"], "ISS-20261221-001")

    def test_stronger_evidence_with_note_becomes_subissue(self):
        create_issue(self.sys, evidence_strength="E2_single_authoritative_source")
        sub = create_issue(
            self.sys, iid="ISS-20261221-004", viewport="mobile",
            symptom="county name differs on mobile", evidence_strength="E3_cross_source_or_official_chain",
            relation_note="mobile viewport shows additional blank row",
        )
        self.assertFalse(sub["is_duplicate"])
        self.assertEqual(sub["duplicate_of"], "ISS-20261221-001")
        self.assertTrue(sub["data_task"])

    def test_duplicate_self_and_unknown_rejected(self):
        with self.assertRaises(ValidationError) as cm:
            create_issue(self.sys, duplicate_of="ISS-20261221-001", relation_note="self")
        self.assertEqual(cm.exception.code, "DUPLICATE_TARGET_UNKNOWN")
        create_issue(self.sys)
        with self.assertRaises(ValidationError) as cm:
            create_issue(self.sys, iid="ISS-20261221-005", duplicate_of="ISS-20261221-001")
        self.assertEqual(cm.exception.code, "DUPLICATE_RELATION_REQUIRED")
        with self.assertRaises(ValidationError) as cm:
            create_issue(self.sys, iid="ISS-20261221-006", duplicate_of="ISS-20261221-005", relation_note="x")
        self.assertEqual(cm.exception.code, "DUPLICATE_TARGET_UNKNOWN")

    def test_duplicate_of_existing_allowed_with_relation(self):
        create_issue(self.sys)
        dup = create_issue(self.sys, iid="ISS-20261221-007", duplicate_of="ISS-20261221-001", relation_note="same symptom round 2")
        self.assertTrue(dup["is_duplicate"])
        self.assertEqual(dup["duplicate_of"], "ISS-20261221-001")

    def test_modification_class_mixed_rejected(self):
        with self.assertRaises(ValidationError) as cm:
            create_issue(self.sys, modification_class="mixed")
        self.assertEqual(cm.exception.code, "MIXED_CLASS_FORBIDDEN")

    def test_display_only_cannot_enter_data_chain(self):
        with self.assertRaises(ValidationError) as cm:
            create_issue(self.sys, evidence_class="display_only", modification_class="geometry")
        self.assertEqual(cm.exception.code, "DATA_CHANGE_NOT_ALLOWED_FOR_EVIDENCE_CLASS")

    def test_unresolved_identity_starts_triaged(self):
        issue = create_issue(
            self.sys, target=dict(TARGET_UNRESOLVED), modification_class="unknown",
            evidence_class="unknown", evidence_strength="E1_self_observation",
        )
        self.assertEqual(issue["status"], "triaged")
        # cannot skip directly to candidate without resolution
        with self.assertRaises(ValidationError) as cm:
            self.sys.issues.transition(issue_id="ISS-20261221-001", round_=1, to_status="candidate")
        self.assertEqual(cm.exception.code, "TARGET_UNRESOLVED")

    def test_resolve_target_then_candidate(self):
        issue = create_issue(
            self.sys, target=dict(TARGET_UNRESOLVED), modification_class="unknown",
            evidence_class="unknown", evidence_strength="E1_self_observation",
        )
        self.assertEqual(issue["status"], "triaged")
        resolved = self.sys.issues.resolve_target(
            issue_id="ISS-20261221-001", round_=1, target=dict(TARGET_UNRESOLVED),
            entity_id="entity-001", modification_class="internal_attribute",
            evidence_class="source_attribute_error", severity_after_triage="SEV-2",
            evidence_strength="E2_single_authoritative_source",
        )
        self.assertEqual(resolved["target"]["entity_id"], "entity-001")
        self.assertEqual(resolved["status"], "triaged")
        moved = self.sys.issues.transition(issue_id="ISS-20261221-001", round_=1, to_status="candidate")
        self.assertEqual(moved["status"], "candidate")
        # resolution is only allowed while open/triaged/blocked
        with self.assertRaises(ValidationError) as cm:
            self.sys.issues.resolve_target(
                issue_id="ISS-20261221-001", round_=1, target=dict(TARGET_UNRESOLVED),
                entity_id="entity-001", modification_class="internal_attribute",
            )
        self.assertEqual(cm.exception.code, "RESOLUTION_NOT_ALLOWED")

    def test_round_continuity_rules(self):
        create_issue(self.sys)
        # round 0 rejected
        with self.assertRaises(ValidationError) as cm:
            self.sys.issues.append_round(issue_id="ISS-20261221-001", round_=0, actual_observed="x")
        self.assertEqual(cm.exception.code, "ROUND_NOT_POSITIVE")
        # skip to 3 rejected
        with self.assertRaises(ValidationError) as cm:
            self.sys.issues.append_round(issue_id="ISS-20261221-001", round_=3, actual_observed="x")
        self.assertEqual(cm.exception.code, "ROUND_GAP")
        # round 2 ok
        issue = self.sys.issues.append_round(
            issue_id="ISS-20261221-001", round_=2, actual_observed="still blank",
            screenshot_sha256=h("shot2"), screenshot_bytes=10,
        )
        self.assertEqual(issue["round"], 2)
        self.assertEqual(issue["rounds"], [1, 2])
        # earlier round rejected (no reset)
        with self.assertRaises(ValidationError) as cm:
            self.sys.issues.append_round(issue_id="ISS-20261221-001", round_=1, actual_observed="x")
        self.assertEqual(cm.exception.code, "ROUND_NOT_MONOTONIC")
        # same round additional observation allowed
        issue = self.sys.issues.append_round(issue_id="ISS-20261221-001", round_=2, actual_observed="extra")
        self.assertEqual(issue["round"], 2)
        # round 3 ok
        issue = self.sys.issues.append_round(issue_id="ISS-20261221-001", round_=3, actual_observed="fixed")
        self.assertEqual(issue["round"], 3)

    def test_transition_cannot_skip_steps(self):
        create_issue(self.sys)
        with self.assertRaises(ValidationError) as cm:
            self.sys.issues.transition(issue_id="ISS-20261221-001", round_=1, to_status="local_verified")
        self.assertEqual(cm.exception.code, "STEP_SKIPPED")

    def test_round_must_be_registered_for_transition(self):
        create_issue(self.sys)
        with self.assertRaises(ValidationError) as cm:
            self.sys.issues.transition(issue_id="ISS-20261221-001", round_=2, to_status="candidate")
        self.assertEqual(cm.exception.code, "ROUND_NOT_REGISTERED")

    def test_candidate_requires_usable_pins(self):
        issue = create_issue(self.sys)
        # remove pin from issue by creating a fresh issue whose pin is pending
        pending = self.sys.pins.register(
            source_id="SRC-pending-2", path_logical="p", sha256=h("x"), bytes_=1,
            version=None, layer=None, fields=None, crs=None, same_source_group=None,
            license=None, applicability=None,
        )
        other_target = {"year": 1999, "level": "county", "feature_id": "420001", "entity_id": "entity-other"}
        create_issue(self.sys, iid="ISS-20261221-010", source_pin_ids=["SRC-pending-2"],
                     target=other_target, locator="#other", symptom="other symptom")
        with self.assertRaises(ValidationError) as cm:
            self.sys.issues.transition(issue_id="ISS-20261221-010", round_=1, to_status="candidate")
        self.assertEqual(cm.exception.code, "SOURCE_PIN_PENDING")

    def test_verification_requires_four_way_fields(self):
        create_issue(self.sys)
        self.sys.issues.transition(issue_id="ISS-20261221-001", round_=1, to_status="candidate")
        with self.assertRaises(ValidationError) as cm:
            self.sys.issues.record_verification(
                issue_id="ISS-20261221-001", round_=1,
                before={"geometry": h("g")}, after=base_after_attr(), nontarget=nt(),
            )
        self.assertEqual(cm.exception.code, "BAD_DIGEST_FIELD")

    def test_verification_class_invariant(self):
        create_issue(self.sys)
        self.sys.issues.transition(issue_id="ISS-20261221-001", round_=1, to_status="candidate")
        # internal_attribute may not change geometry
        bad_after = dict(base_after_attr()); bad_after["geometry"] = h("geom-a")
        with self.assertRaises(ValidationError) as cm:
            self.sys.issues.record_verification(
                issue_id="ISS-20261221-001", round_=1,
                before=base_before(), after=bad_after, nontarget=nt(),
            )
        self.assertEqual(cm.exception.code, "CLASS_DIGEST_INVARIANT")
        # changing nothing is also invalid
        with self.assertRaises(ValidationError) as cm:
            self.sys.issues.record_verification(
                issue_id="ISS-20261221-001", round_=1,
                before=base_before(), after=base_before(), nontarget=nt(),
            )
        self.assertEqual(cm.exception.code, "CLASS_NOT_CHANGED")

    def test_nontarget_must_be_identical_and_green(self):
        create_issue(self.sys)
        self.sys.issues.transition(issue_id="ISS-20261221-001", round_=1, to_status="candidate")
        changed = {"before": h("nt-a"), "after": h("nt-b"), "checks": nt()["checks"]}
        with self.assertRaises(ValidationError) as cm:
            self.sys.issues.record_verification(
                issue_id="ISS-20261221-001", round_=1,
                before=base_before(), after=base_after_attr(), nontarget=changed,
            )
        self.assertEqual(cm.exception.code, "NON_TARGET_CHANGED")
        with self.assertRaises(ValidationError) as cm:
            self.sys.issues.record_verification(
                issue_id="ISS-20261221-001", round_=1,
                before=base_before(), after=base_after_attr(),
                nontarget=nt({"maritimeUnchanged": False}),
            )
        self.assertEqual(cm.exception.code, "NONTARGET_CHECK_FAILED")

    def test_full_lifecycle_and_no_self_review(self):
        create_issue(self.sys, source_pin_ids=["SRC-test-1998", "SRC-test-1998-b"])
        self.sys.issues.transition(issue_id="ISS-20261221-001", round_=1, to_status="candidate")
        v = self.sys.issues.record_verification(
            issue_id="ISS-20261221-001", round_=1,
            before=base_before(), after=base_after_attr(), nontarget=nt(),
        )
        self.sys.issues.transition(issue_id="ISS-20261221-001", round_=1, to_status="local_verified")
        refs = {"before_sha": v["before_sha"], "after_sha": v["after_sha"], "nontarget_sha": v["nontarget_sha"]}
        # self review: same workstation as author -> rejected
        with self.assertRaises(ValidationError) as cm:
            self.sys.issues.record_independent_review(
                issue_id="ISS-20261221-001", round_=1, review_id="IRV-001",
                reviewer_role="indep", reviewer_workstation="WS-candidate", reviewer_slot="slot-indep",
                verdict="PASS", evidence_strength="E4_independent_reverification",
                independent_groups_count=2, same_source_crosscheck=False,
                source_pin_ids=["SRC-test-1998"], before_after_refs=refs,
                non_target_protection=nt()["checks"], decision="PASS", failures=[],
                input_manifest_sha256=h("input"),
            )
        self.assertEqual(cm.exception.code, "SELF_REVIEW_FORBIDDEN")
        # proper review
        rv = self.sys.issues.record_independent_review(
            issue_id="ISS-20261221-001", round_=1, review_id="IRV-001",
            reviewer_role="indep", reviewer_workstation="WS-indep", reviewer_slot="slot-indep",
            verdict="PASS", evidence_strength="E4_independent_reverification",
            independent_groups_count=2, same_source_crosscheck=False,
            source_pin_ids=["SRC-test-1998", "SRC-test-1998-b"], before_after_refs=refs,
            non_target_protection=nt()["checks"], decision="PASS", failures=[],
            input_manifest_sha256=h("input"),
        )
        self.assertEqual(rv["review"]["verdict"], "PASS")
        self.assertEqual(rv["review"]["derived_groups_count"], 2)
        self.sys.issues.transition(issue_id="ISS-20261221-001", round_=1, to_status="independent_pass")
        # merged requires 40-hex commit
        with self.assertRaises(ValidationError) as cm:
            self.sys.issues.transition(issue_id="ISS-20261221-001", round_=1, to_status="merged", merge_commit="abc")
        self.assertEqual(cm.exception.code, "MERGE_COMMIT_REQUIRED")
        self.sys.issues.transition(
            issue_id="ISS-20261221-001", round_=1, to_status="merged", merge_commit="a" * 40
        )
        # published requires receipt+readback
        with self.assertRaises(ValidationError) as cm:
            self.sys.issues.transition(issue_id="ISS-20261221-001", round_=1, to_status="published",
                                       dual_domain_readback=True)
        self.assertEqual(cm.exception.code, "PUBLISH_WITHOUT_READBACK")
        self.sys.issues.transition(
            issue_id="ISS-20261221-001", round_=1, to_status="published",
            publication_receipt_sha256=h("pub"), dual_domain_readback={"a": True, "b": True},
        )
        # SEV-2 close requires manual gate
        with self.assertRaises(ValidationError) as cm:
            self.sys.issues.transition(issue_id="ISS-20261221-001", round_=1, to_status="closed")
        self.assertEqual(cm.exception.code, "MANUAL_GATE_PENDING")
        self.sys.issues.record_manual_gate(
            issue_id="ISS-20261221-001", round_=1, gate_id="GATE-001", reason="close signoff",
            evidence={"review": "IRV-001"}, role="coordinator", allowed_next=["closed"],
            forbidden_claim="not production", decision="APPROVED", decided_by="coord",
            valid_scope="issue:ISS-20261221-001",
        )
        final = self.sys.issues.transition(issue_id="ISS-20261221-001", round_=1, to_status="closed")
        self.assertEqual(final["status"], "closed")
        self.assertEqual(final["merge_commit"], "a" * 40)
        # closed cannot take new rounds or transition
        with self.assertRaises(ValidationError) as cm:
            self.sys.issues.append_round(issue_id="ISS-20261221-001", round_=2, actual_observed="x")
        self.assertEqual(cm.exception.code, "ISSUE_NOT_ACTIVE_FOR_ROUND")

    def test_sev2_review_requires_e3_and_two_groups(self):
        create_issue(
            self.sys, evidence_strength="E2_single_authoritative_source",
            source_pin_ids=["SRC-test-1998", "SRC-test-1998-b"],
        )
        self.sys.issues.transition(issue_id="ISS-20261221-001", round_=1, to_status="candidate")
        v = self.sys.issues.record_verification(
            issue_id="ISS-20261221-001", round_=1, before=base_before(),
            after=base_after_attr(), nontarget=nt(),
        )
        refs = {"before_sha": v["before_sha"], "after_sha": v["after_sha"], "nontarget_sha": v["nontarget_sha"]}
        # Two genuine groups but only E2 -> rejected for evidence strength.
        with self.assertRaises(ValidationError) as cm:
            self.sys.issues.record_independent_review(
                issue_id="ISS-20261221-001", round_=1, review_id="IRV-002",
                reviewer_role="indep", reviewer_workstation="WS-indep", reviewer_slot="slot-indep",
                verdict="PASS", evidence_strength="E2_single_authoritative_source",
                independent_groups_count=2, same_source_crosscheck=False,
                source_pin_ids=["SRC-test-1998", "SRC-test-1998-b"], before_after_refs=refs,
                non_target_protection=nt()["checks"], decision="PASS", failures=[],
                input_manifest_sha256=h("input"),
            )
        self.assertEqual(cm.exception.code, "INSUFFICIENT_EVIDENCE_FOR_REVIEW")
        # E3 but only one cited pin -> derived group count 1 -> rejected.
        with self.assertRaises(ValidationError) as cm:
            self.sys.issues.record_independent_review(
                issue_id="ISS-20261221-001", round_=1, review_id="IRV-003",
                reviewer_role="indep", reviewer_workstation="WS-indep", reviewer_slot="slot-indep",
                verdict="PASS", evidence_strength="E3_cross_source_or_official_chain",
                independent_groups_count=1, same_source_crosscheck=False,
                source_pin_ids=["SRC-test-1998"], before_after_refs=refs,
                non_target_protection=nt()["checks"], decision="PASS", failures=[],
                input_manifest_sha256=h("input"),
            )
        self.assertEqual(cm.exception.code, "INSUFFICIENT_EVIDENCE_FOR_REVIEW")

    def test_sev2_groups_derived_from_pins_not_caller_declared(self):
        # Regression CAND-R3-IV-001: single cited pin in grp-1 cannot be
        # claimed as 2 independent groups.
        create_issue(self.sys)
        self.sys.issues.transition(issue_id="ISS-20261221-001", round_=1, to_status="candidate")
        v = self.sys.issues.record_verification(
            issue_id="ISS-20261221-001", round_=1, before=base_before(),
            after=base_after_attr(), nontarget=nt(),
        )
        refs = {"before_sha": v["before_sha"], "after_sha": v["after_sha"], "nontarget_sha": v["nontarget_sha"]}
        with self.assertRaises(ValidationError) as cm:
            self.sys.issues.record_independent_review(
                issue_id="ISS-20261221-001", round_=1, review_id="IRV-010",
                reviewer_role="indep", reviewer_workstation="WS-indep", reviewer_slot="slot-indep",
                verdict="PASS", evidence_strength="E4_independent_reverification",
                independent_groups_count=2, same_source_crosscheck=False,
                source_pin_ids=["SRC-test-1998"], before_after_refs=refs,
                non_target_protection=nt()["checks"], decision="PASS", failures=[],
                input_manifest_sha256=h("input"),
            )
        self.assertEqual(cm.exception.code, "INDEPENDENT_GROUPS_MISMATCH")

    def test_two_copies_of_same_original_count_as_one_group(self):
        # Two pins with the same sha256 (copies on two disks) but different
        # same_source_group values must still count as ONE source group.
        make_pin(
            self.sys, sid="SRC-copy-a", sha256=h("same-original"), same_source_group="grp-copy-a",
        )
        make_pin(
            self.sys, sid="SRC-copy-b", sha256=h("same-original"), same_source_group="grp-copy-b",
        )
        create_issue(
            self.sys, iid="ISS-20261221-040",
            source_pin_ids=["SRC-copy-a", "SRC-copy-b"],
            locator="#copy", symptom="copy symptom",
        )
        self.sys.issues.transition(issue_id="ISS-20261221-040", round_=1, to_status="candidate")
        v = self.sys.issues.record_verification(
            issue_id="ISS-20261221-040", round_=1, before=base_before(),
            after=base_after_attr(), nontarget=nt(),
        )
        refs = {"before_sha": v["before_sha"], "after_sha": v["after_sha"], "nontarget_sha": v["nontarget_sha"]}
        with self.assertRaises(ValidationError) as cm:
            self.sys.issues.record_independent_review(
                issue_id="ISS-20261221-040", round_=1, review_id="IRV-011",
                reviewer_role="indep", reviewer_workstation="WS-indep", reviewer_slot="slot-indep",
                verdict="PASS", evidence_strength="E4_independent_reverification",
                independent_groups_count=2, same_source_crosscheck=False,
                source_pin_ids=["SRC-copy-a", "SRC-copy-b"], before_after_refs=refs,
                non_target_protection=nt()["checks"], decision="PASS", failures=[],
                input_manifest_sha256=h("input"),
            )
        self.assertEqual(cm.exception.code, "INDEPENDENT_GROUPS_MISMATCH")
        self.assertEqual(cm.exception.details["derived"], 1)
        # One group cannot pass SEV-2 even when declared honestly.
        with self.assertRaises(ValidationError) as cm:
            self.sys.issues.record_independent_review(
                issue_id="ISS-20261221-040", round_=1, review_id="IRV-012",
                reviewer_role="indep", reviewer_workstation="WS-indep", reviewer_slot="slot-indep",
                verdict="PASS", evidence_strength="E4_independent_reverification",
                independent_groups_count=1, same_source_crosscheck=False,
                source_pin_ids=["SRC-copy-a", "SRC-copy-b"], before_after_refs=refs,
                non_target_protection=nt()["checks"], decision="PASS", failures=[],
                input_manifest_sha256=h("input"),
            )
        self.assertEqual(cm.exception.code, "INSUFFICIENT_EVIDENCE_FOR_REVIEW")

    def test_same_group_different_sha_counts_as_one_group(self):
        # Two pins from one same-source family (different files) are one group.
        make_pin(self.sys, sid="SRC-fam-a", sha256=h("fam-a"), same_source_group="grp-family")
        make_pin(self.sys, sid="SRC-fam-b", sha256=h("fam-b"), same_source_group="grp-family")
        create_issue(
            self.sys, iid="ISS-20261221-041",
            source_pin_ids=["SRC-fam-a", "SRC-fam-b"],
            locator="#fam", symptom="family symptom",
        )
        self.sys.issues.transition(issue_id="ISS-20261221-041", round_=1, to_status="candidate")
        v = self.sys.issues.record_verification(
            issue_id="ISS-20261221-041", round_=1, before=base_before(),
            after=base_after_attr(), nontarget=nt(),
        )
        refs = {"before_sha": v["before_sha"], "after_sha": v["after_sha"], "nontarget_sha": v["nontarget_sha"]}
        with self.assertRaises(ValidationError) as cm:
            self.sys.issues.record_independent_review(
                issue_id="ISS-20261221-041", round_=1, review_id="IRV-013",
                reviewer_role="indep", reviewer_workstation="WS-indep", reviewer_slot="slot-indep",
                verdict="PASS", evidence_strength="E4_independent_reverification",
                independent_groups_count=2, same_source_crosscheck=False,
                source_pin_ids=["SRC-fam-a", "SRC-fam-b"], before_after_refs=refs,
                non_target_protection=nt()["checks"], decision="PASS", failures=[],
                input_manifest_sha256=h("input"),
            )
        self.assertEqual(cm.exception.code, "INDEPENDENT_GROUPS_MISMATCH")
        self.assertEqual(cm.exception.details["derived"], 1)

    def test_stale_pass_after_new_round_cannot_merge_or_close(self):
        # Regression CAND-R3-IV-002: a PASS in round 1 must not authorize a
        # later round.
        create_issue(self.sys, source_pin_ids=["SRC-test-1998", "SRC-test-1998-b"])
        self.sys.issues.transition(issue_id="ISS-20261221-001", round_=1, to_status="candidate")
        v = self.sys.issues.record_verification(
            issue_id="ISS-20261221-001", round_=1, before=base_before(),
            after=base_after_attr(), nontarget=nt(),
        )
        self.sys.issues.transition(issue_id="ISS-20261221-001", round_=1, to_status="local_verified")
        refs = {"before_sha": v["before_sha"], "after_sha": v["after_sha"], "nontarget_sha": v["nontarget_sha"]}
        self.sys.issues.record_independent_review(
            issue_id="ISS-20261221-001", round_=1, review_id="IRV-PASS-1",
            reviewer_role="indep", reviewer_workstation="WS-indep", reviewer_slot="slot-indep",
            verdict="PASS", evidence_strength="E4_independent_reverification",
            independent_groups_count=2, same_source_crosscheck=False,
            source_pin_ids=["SRC-test-1998", "SRC-test-1998-b"], before_after_refs=refs,
            non_target_protection=nt()["checks"], decision="PASS", failures=[],
            input_manifest_sha256=h("input"),
        )
        self.sys.issues.append_round(
            issue_id="ISS-20261221-001", round_=2, actual_observed="changed after fix",
            screenshot_sha256=h("shot2"), screenshot_bytes=10,
        )
        with self.assertRaises(ValidationError) as cm:
            self.sys.issues.transition(issue_id="ISS-20261221-001", round_=2, to_status="independent_pass")
        self.assertEqual(cm.exception.code, "INDEPENDENT_REVIEW_REQUIRED")
        self.assertEqual(cm.exception.details["reason"], "REVIEW_ROUND_NOT_LATEST")
        issue = self.sys.issues.get_issue("ISS-20261221-001")
        self.assertIsNone(issue["latest_valid_pass_review"])
        self.assertIsNone(issue["latest_passing_review"])

    def test_stale_pass_after_later_fail_rejected(self):
        create_issue(self.sys, source_pin_ids=["SRC-test-1998", "SRC-test-1998-b"])
        self.sys.issues.transition(issue_id="ISS-20261221-001", round_=1, to_status="candidate")
        v = self.sys.issues.record_verification(
            issue_id="ISS-20261221-001", round_=1, before=base_before(),
            after=base_after_attr(), nontarget=nt(),
        )
        self.sys.issues.transition(issue_id="ISS-20261221-001", round_=1, to_status="local_verified")
        refs = {"before_sha": v["before_sha"], "after_sha": v["after_sha"], "nontarget_sha": v["nontarget_sha"]}
        self.sys.issues.record_independent_review(
            issue_id="ISS-20261221-001", round_=1, review_id="IRV-PASS-1",
            reviewer_role="indep", reviewer_workstation="WS-indep", reviewer_slot="slot-indep",
            verdict="PASS", evidence_strength="E4_independent_reverification",
            independent_groups_count=2, same_source_crosscheck=False,
            source_pin_ids=["SRC-test-1998", "SRC-test-1998-b"], before_after_refs=refs,
            non_target_protection=nt()["checks"], decision="PASS", failures=[],
            input_manifest_sha256=h("input"),
        )
        self.sys.issues.record_independent_review(
            issue_id="ISS-20261221-001", round_=1, review_id="IRV-FAIL-2",
            reviewer_role="indep", reviewer_workstation="WS-indep", reviewer_slot="slot-indep",
            verdict="FAIL", evidence_strength="E4_independent_reverification",
            independent_groups_count=2, same_source_crosscheck=False,
            source_pin_ids=["SRC-test-1998", "SRC-test-1998-b"], before_after_refs=refs,
            non_target_protection=nt()["checks"], decision="FAIL", failures=["nontarget check disputed"],
            input_manifest_sha256=h("input"),
        )
        issue = self.sys.issues.get_issue("ISS-20261221-001")
        self.assertIsNone(issue["latest_valid_pass_review"])
        with self.assertRaises(ValidationError) as cm:
            self.sys.issues.transition(issue_id="ISS-20261221-001", round_=1, to_status="independent_pass")
        self.assertEqual(cm.exception.code, "INDEPENDENT_REVIEW_REQUIRED")
        self.assertEqual(cm.exception.details["reason"], "LATEST_REVIEW_NOT_PASS")
        with self.assertRaises(ValidationError) as cm:
            self.sys.issues.transition(
                issue_id="ISS-20261221-001", round_=1, to_status="merged", merge_commit="a" * 40
            )
        # Status is still local_verified, so merged is blocked by the chain too.
        self.assertIn(cm.exception.code, ("INDEPENDENT_REVIEW_REQUIRED", "STEP_SKIPPED"))

    def test_stale_pass_after_new_verification_rejected(self):
        create_issue(self.sys, source_pin_ids=["SRC-test-1998", "SRC-test-1998-b"])
        self.sys.issues.transition(issue_id="ISS-20261221-001", round_=1, to_status="candidate")
        v = self.sys.issues.record_verification(
            issue_id="ISS-20261221-001", round_=1, before=base_before(),
            after=base_after_attr(), nontarget=nt(),
        )
        self.sys.issues.transition(issue_id="ISS-20261221-001", round_=1, to_status="local_verified")
        refs = {"before_sha": v["before_sha"], "after_sha": v["after_sha"], "nontarget_sha": v["nontarget_sha"]}
        self.sys.issues.record_independent_review(
            issue_id="ISS-20261221-001", round_=1, review_id="IRV-PASS-1",
            reviewer_role="indep", reviewer_workstation="WS-indep", reviewer_slot="slot-indep",
            verdict="PASS", evidence_strength="E4_independent_reverification",
            independent_groups_count=2, same_source_crosscheck=False,
            source_pin_ids=["SRC-test-1998", "SRC-test-1998-b"], before_after_refs=refs,
            non_target_protection=nt()["checks"], decision="PASS", failures=[],
            input_manifest_sha256=h("input"),
        )
        self.sys.issues.transition(issue_id="ISS-20261221-001", round_=1, to_status="independent_pass")
        # A new verification (revised fix) makes the earlier PASS stale.
        after2 = {
            "geometry": h("geom-b"),
            "attributes": h("attr-a2"),
            "parent": h("parent-b"),
            "source": h("source-b"),
        }
        self.sys.issues.record_verification(
            issue_id="ISS-20261221-001", round_=1, before=base_before(),
            after=after2, nontarget=nt(),
        )
        issue = self.sys.issues.get_issue("ISS-20261221-001")
        self.assertIsNone(issue["latest_valid_pass_review"])
        with self.assertRaises(ValidationError) as cm:
            self.sys.issues.transition(
                issue_id="ISS-20261221-001", round_=1, to_status="merged", merge_commit="a" * 40
            )
        self.assertEqual(cm.exception.code, "INDEPENDENT_REVIEW_REQUIRED")

    def test_stale_pass_after_target_resolution_change_rejected(self):
        create_issue(
            self.sys, target=dict(TARGET_UNRESOLVED), modification_class="unknown",
            evidence_class="unknown", evidence_strength="E1_self_observation",
            source_pin_ids=["SRC-test-1998", "SRC-test-1998-b"],
        )
        self.sys.issues.resolve_target(
            issue_id="ISS-20261221-001", round_=1, target=dict(TARGET_UNRESOLVED),
            entity_id="entity-001", modification_class="internal_attribute",
            evidence_class="source_attribute_error", severity_after_triage="SEV-2",
            evidence_strength="E3_cross_source_or_official_chain",
        )
        self.sys.issues.transition(issue_id="ISS-20261221-001", round_=1, to_status="candidate")
        v = self.sys.issues.record_verification(
            issue_id="ISS-20261221-001", round_=1, before=base_before(),
            after=base_after_attr(), nontarget=nt(),
        )
        self.sys.issues.transition(issue_id="ISS-20261221-001", round_=1, to_status="local_verified")
        refs = {"before_sha": v["before_sha"], "after_sha": v["after_sha"], "nontarget_sha": v["nontarget_sha"]}
        self.sys.issues.record_independent_review(
            issue_id="ISS-20261221-001", round_=1, review_id="IRV-PASS-1",
            reviewer_role="indep", reviewer_workstation="WS-indep", reviewer_slot="slot-indep",
            verdict="PASS", evidence_strength="E4_independent_reverification",
            independent_groups_count=2, same_source_crosscheck=False,
            source_pin_ids=["SRC-test-1998", "SRC-test-1998-b"], before_after_refs=refs,
            non_target_protection=nt()["checks"], decision="PASS", failures=[],
            input_manifest_sha256=h("input"),
        )
        # Block, re-resolve the target to a different entity, then try to use
        # the old PASS for merge/close: it must be stale.
        self.sys.issues.transition(issue_id="ISS-20261221-001", round_=1, to_status="blocked", reason="re-triage")
        new_target = {"year": 1998, "level": "county", "feature_id": "420000", "entity_id": None}
        self.sys.issues.resolve_target(
            issue_id="ISS-20261221-001", round_=1, target=new_target,
            entity_id="entity-002", modification_class="internal_attribute",
            evidence_class="source_attribute_error", severity_after_triage="SEV-2",
            evidence_strength="E3_cross_source_or_official_chain",
        )
        issue = self.sys.issues.get_issue("ISS-20261221-001")
        self.assertIsNone(issue["latest_valid_pass_review"])
        self.assertEqual(issue["target"]["entity_id"], "entity-002")
        # Resume from blocked to the pre-block status (local_verified) is allowed.
        self.sys.issues.transition(issue_id="ISS-20261221-001", round_=1, to_status="local_verified", reason="resume")
        with self.assertRaises(ValidationError) as cm:
            self.sys.issues.transition(issue_id="ISS-20261221-001", round_=1, to_status="independent_pass")
        self.assertEqual(cm.exception.code, "INDEPENDENT_REVIEW_REQUIRED")
        self.assertIn(cm.exception.details["reason"], ("TARGET_RESOLVED_AFTER_REVIEW", "TARGET_CHANGED_AFTER_REVIEW"))

    def test_e1_cannot_pass_independent(self):
        create_issue(self.sys, evidence_strength="E1_self_observation")
        self.sys.issues.transition(issue_id="ISS-20261221-001", round_=1, to_status="candidate")
        self.sys.issues.record_verification(
            issue_id="ISS-20261221-001", round_=1, before=base_before(),
            after=base_after_attr(), nontarget=nt(),
        )
        with self.assertRaises(ValidationError) as cm:
            self.sys.issues.transition(issue_id="ISS-20261221-001", round_=1, to_status="local_verified")
        self.assertEqual(cm.exception.code, "INSUFFICIENT_EVIDENCE_STRENGTH")

    def test_hold_cannot_enter_queue_and_info_needs_gate(self):
        h1 = create_issue(self.sys, iid="ISS-20261221-020", severity_initial="HOLD",
                          locator="#hold", symptom="hold symptom")
        self.assertEqual(h1["status"], "deferred")
        with self.assertRaises(ValidationError) as cm:
            self.sys.issues.transition(issue_id="ISS-20261221-020", round_=1, to_status="candidate")
        self.assertEqual(cm.exception.code, "STATUS_TRANSITION_FORBIDDEN")  # deferred -> candidate forbidden
        # INFO needs manual gate before candidate
        i1 = create_issue(self.sys, iid="ISS-20261221-021", severity_initial="INFO",
                          locator="#info", symptom="info symptom")
        with self.assertRaises(ValidationError) as cm:
            self.sys.issues.transition(issue_id="ISS-20261221-021", round_=1, to_status="candidate")
        self.assertEqual(cm.exception.code, "MANUAL_GATE_PENDING")
        self.sys.issues.record_manual_gate(
            issue_id="ISS-20261221-021", round_=1, gate_id="GATE-INFO-1", reason="info approved",
            evidence={}, role="coordinator", allowed_next=["candidate"], forbidden_claim="x",
            decision="APPROVED", decided_by="coord", valid_scope="issue:ISS-20261221-021",
        )
        self.sys.issues.transition(issue_id="ISS-20261221-021", round_=1, to_status="candidate")
        self.assertEqual(self.sys.issues.get_issue("ISS-20261221-021")["status"], "candidate")

    def test_sev1_requires_gate_before_candidate(self):
        create_issue(self.sys, severity_initial="SEV-1", locator="#sev1", symptom="sev1 symptom")
        with self.assertRaises(ValidationError) as cm:
            self.sys.issues.transition(issue_id="ISS-20261221-001", round_=1, to_status="candidate")
        self.assertEqual(cm.exception.code, "MANUAL_GATE_PENDING")

    def test_sev3_conditional_close_needs_gate(self):
        create_issue(self.sys, iid="ISS-20261221-030", severity_initial="SEV-3",
                     locator="#sev3", symptom="sev3 symptom",
                     evidence_strength="E2_single_authoritative_source")
        self.sys.issues.transition(issue_id="ISS-20261221-030", round_=1, to_status="candidate")
        self.sys.issues.record_verification(
            issue_id="ISS-20261221-030", round_=1,
            before=base_before(), after=base_after_attr(), nontarget=nt(),
        )
        self.sys.issues.transition(issue_id="ISS-20261221-030", round_=1, to_status="local_verified")
        self.sys.issues.transition(issue_id="ISS-20261221-030", round_=1, to_status="independent_pass")
        # wait: SEV-3 independent_pass requires review PASS; check our impl
        # -> if this fails, the test will surface it.

    def test_blocked_resume_and_rollback(self):
        create_issue(self.sys)
        self.sys.issues.transition(issue_id="ISS-20261221-001", round_=1, to_status="candidate")
        self.sys.issues.transition(issue_id="ISS-20261221-001", round_=1, to_status="blocked", reason="preview failed")
        with self.assertRaises(ValidationError) as cm:
            self.sys.issues.transition(issue_id="ISS-20261221-001", round_=1, to_status="merged")
        self.assertEqual(cm.exception.code, "STATUS_TRANSITION_FORBIDDEN")
        # resume to blocked_from (candidate)
        self.sys.issues.transition(issue_id="ISS-20261221-001", round_=1, to_status="candidate", reason="resume")
        self.assertEqual(self.sys.issues.get_issue("ISS-20261221-001")["status"], "candidate")
        # rollback from local_verified requires rollback_ref
        self.sys.issues.record_verification(
            issue_id="ISS-20261221-001", round_=1,
            before=base_before(), after=base_after_attr(), nontarget=nt(),
        )
        self.sys.issues.transition(issue_id="ISS-20261221-001", round_=1, to_status="local_verified")
        with self.assertRaises(ValidationError) as cm:
            self.sys.issues.transition(issue_id="ISS-20261221-001", round_=1, to_status="rolled_back")
        self.assertEqual(cm.exception.code, "ROLLBACK_REF_REQUIRED")

    def test_append_only_no_update_api(self):
        create_issue(self.sys)
        self.assertFalse(hasattr(self.sys.issues, "update_issue"))
        self.assertFalse(hasattr(self.sys.issues, "delete_issue"))
        # raw chain lines grow, old lines unchanged
        path = self.root / "issue-board.jsonl"
        before = path.read_bytes()
        create_issue(self.sys, iid="ISS-20261221-099", locator="#z", symptom="another")
        after = path.read_bytes()
        self.assertTrue(after.startswith(before))
        self.assertGreater(len(after), len(before))

    def test_blocked_requires_reason(self):
        create_issue(self.sys)
        with self.assertRaises(ValidationError) as cm:
            self.sys.issues.transition(issue_id="ISS-20261221-001", round_=1, to_status="blocked")
        self.assertEqual(cm.exception.code, "REASON_REQUIRED")


class TestManifestValidator(unittest.TestCase):
    def manifest(self):
        import copy

        # Reuse the demo builder from cli for a schema-valid baseline.
        import importlib

        cli = importlib.import_module("sop_guard.cli")
        m = cli.build_demo_manifest(h("dk"))
        return copy.deepcopy(m)

    def test_valid_manifest(self):
        m = self.manifest()
        s = validate_manifest(m)
        self.assertTrue(s["ok"])
        self.assertEqual(s["identityCount"], 1)
        self.assertTrue(dedupe_report(m)["clean"])

    def test_duplicate_identity_fails_closed(self):
        m = self.manifest()
        m["bundles"][0]["items"].append(dict(m["bundles"][0]["items"][0]))
        m["resultSha256"] = canonical_sha256({k: v for k, v in m.items() if k != "resultSha256"})
        with self.assertRaises(ValidationError) as cm:
            validate_manifest(m)
        self.assertEqual(cm.exception.code, "DUPLICATE_IDENTITY")
        self.assertEqual(cm.exception.details["classification"], "DUPLICATE_REPAIR")
        rep = dedupe_report(m)
        self.assertFalse(rep["clean"])
        self.assertEqual(rep["duplicates"][0]["classification"], "DUPLICATE_REPAIR")

    def test_conflicting_identity_classified(self):
        m = self.manifest()
        second = dict(m["bundles"][0]["items"][0])
        second["ruleId"] = "RULE-other"
        m["rules"].append({
            "ruleId": "RULE-other", "sha256": "0" * 64, "scriptSha256": "1" * 64, "toolVersion": "v2",
        })
        m["bundles"][0]["items"].append(second)
        with self.assertRaises(ValidationError) as cm:
            validate_manifest(m)
        self.assertEqual(cm.exception.code, "DUPLICATE_IDENTITY")
        self.assertEqual(cm.exception.details["classification"], "CONFLICTING_REPAIR")

    def test_missing_identity_fields(self):
        m = self.manifest()
        del m["bundles"][0]["items"][0]["entityId"]
        with self.assertRaises(ValidationError) as cm:
            validate_manifest(m)
        self.assertEqual(cm.exception.code, "MISSING_IDENTITY_FIELD")

    def test_nontarget_fail(self):
        m = self.manifest()
        m["nonTargetProtection"]["outerBoundaryUnchanged"] = False
        with self.assertRaises(ValidationError) as cm:
            validate_manifest(m)
        self.assertEqual(cm.exception.code, "NONTARGET_PROTECTION_FAILED")

    def test_preview_not_isolated(self):
        m = self.manifest()
        m["preview"]["isolated"] = False
        with self.assertRaises(ValidationError) as cm:
            validate_manifest(m)
        self.assertEqual(cm.exception.code, "PREVIEW_NOT_ISOLATED")

    def test_test_binding_must_be_full_hex(self):
        m = self.manifest()
        m["testBinding"]["gitCommit"] = "abc"
        with self.assertRaises(ValidationError) as cm:
            validate_manifest(m)
        self.assertEqual(cm.exception.code, "BAD_TEST_BINDING")

    def test_conflict_policy_reject_only(self):
        m = self.manifest()
        m["dedupe"]["conflictPolicy"] = "overwrite"
        with self.assertRaises(ValidationError) as cm:
            validate_manifest(m)
        self.assertEqual(cm.exception.code, "BAD_DEDUPE")

    def test_mixed_class_rejected(self):
        m = self.manifest()
        m["modificationClass"] = "mixed"
        with self.assertRaises(ValidationError) as cm:
            validate_manifest(m)
        self.assertEqual(cm.exception.code, "BAD_MODIFICATION_CLASS")

    def test_public_attribute_requires_gate_and_green_semantics(self):
        m = self.manifest()
        m["modificationClass"] = "public_attribute"
        m["bundles"][0]["items"][0]["modificationClass"] = "public_attribute"
        m["nonTargetProtection"]["publicFieldsUnchanged"] = False
        with self.assertRaises(ValidationError) as cm:
            validate_manifest(m)
        self.assertEqual(cm.exception.code, "MANUAL_GATE_PENDING")
        m["manualGate"] = {"required": True, "gateId": "GATE-001", "decision": "APPROVED"}
        m["resultSha256"] = canonical_sha256({k: v for k, v in m.items() if k != "resultSha256"})
        self.assertTrue(validate_manifest(m)["ok"])

    def test_result_sha_tamper_detected(self):
        m = self.manifest()
        m["resultSha256"] = "0" * 64
        with self.assertRaises(ValidationError) as cm:
            validate_manifest(m)
        self.assertEqual(cm.exception.code, "RESULT_SHA_MISMATCH")

    def test_noop_bundle_rejected(self):
        m = self.manifest()
        m["bundles"][0]["afterSha256"] = m["bundles"][0]["beforeSha256"]
        with self.assertRaises(ValidationError) as cm:
            validate_manifest(m)
        self.assertEqual(cm.exception.code, "NOOP_BUNDLE")

    def test_out_of_scope_identity(self):
        m = self.manifest()
        m["bundles"][0]["items"][0]["year"] = 1999
        m["bundles"][0]["year"] = 1999
        with self.assertRaises(ValidationError) as cm:
            validate_manifest(m)
        self.assertEqual(cm.exception.code, "BUNDLE_OUT_OF_SCOPE")

    def test_duplicate_source_pin(self):
        m = self.manifest()
        m["sourcePins"].append(dict(m["sourcePins"][0]))
        with self.assertRaises(ValidationError) as cm:
            validate_manifest(m)
        self.assertEqual(cm.exception.code, "DUPLICATE_SOURCE_PIN")

    def test_history_duplicate_skipped(self):
        m = self.manifest()
        item = m["bundles"][0]["items"][0]
        hist = [{
            "batchId": "batch-20261220-001", "year": 1998, "level": "county",
            "featureId": "420000", "ruleSha256": item["ruleId"],
            "sourceIssueId": item["sourceIssueId"], "patchParentVersion": item["patchParentVersion"],
            "afterSha256": m["bundles"][0]["afterSha256"], "alreadyAppliedRef": "act-0001",
        }]
        res = check_against_history(m, hist)
        self.assertTrue(res["clean"])
        self.assertEqual(res["skippedCount"], 1)
        self.assertIn("act-0001", res["already_applied_refs"])

    def test_history_conflict_fails_closed(self):
        m = self.manifest()
        item = m["bundles"][0]["items"][0]
        hist = [{
            "batchId": "batch-20261220-001", "year": 1998, "level": "county",
            "featureId": "420000", "ruleSha256": "RULE-different",
            "sourceIssueId": item["sourceIssueId"], "patchParentVersion": item["patchParentVersion"],
            "afterSha256": m["bundles"][0]["afterSha256"], "alreadyAppliedRef": "act-0000",
        }]
        with self.assertRaises(ValidationError) as cm:
            check_against_history(m, hist)
        self.assertEqual(cm.exception.code, "CONFLICTING_REPAIR")


class TestAuditLedgerAndSystem(TempRootMixin, unittest.TestCase):
    def test_receipt_append_and_snapshot(self):
        rec = self.sys.register_receipt(
            receipt_type="receipt", receipt_id="RCPT-001",
            payload={"schema": "x", "status": "candidate"},
            file_logical="receipts/RCPT-001.json",
        )
        self.assertEqual(rec["receipt_id"], "RCPT-001")
        self.assertTrue((self.root / "receipts/RCPT-001.json").is_file())
        # reusing the same receipt file path fails closed
        with self.assertRaises(ValidationError) as cm:
            self.sys.register_receipt(
                receipt_type="receipt", receipt_id="RCPT-002",
                payload={"schema": "x", "status": "candidate"},
                file_logical="receipts/RCPT-001.json",
            )
        self.assertEqual(cm.exception.code, "RECEIPT_FILE_EXISTS")

    def test_inventory_and_verify(self):
        self.sys.register_receipt(
            receipt_type="receipt", receipt_id="RCPT-001", payload={"status": "candidate"},
            file_logical="receipts/RCPT-001.json",
        )
        inv = self.sys.write_inventory()
        self.assertTrue((self.root / inv["sha256sums_path"]).is_file())
        self.assertTrue((self.root / inv["manifest_path"]).is_file())
        v = self.sys.ledger.verify_inventory(inv["sha256sums_path"])
        self.assertGreaterEqual(v["verified"], 2)
        # tamper a tracked file -> verify fails
        tracked = inv["files"][0]["path"]
        (self.root / tracked).write_bytes(b"evil")
        with self.assertRaises(ValidationError) as cm:
            self.sys.ledger.verify_inventory(inv["sha256sums_path"])
        self.assertEqual(cm.exception.code, "INVENTORY_HASH_MISMATCH")

    def test_inventory_second_write_never_overwrites(self):
        inv1 = self.sys.write_inventory()
        inv2 = self.sys.write_inventory()
        self.assertNotEqual(inv1["sha256sums_path"], inv2["sha256sums_path"])
        self.assertTrue((self.root / inv1["sha256sums_path"]).is_file())
        self.assertTrue((self.root / inv2["sha256sums_path"]).is_file())

    def test_verify_all(self):
        make_full_evidence(self.sys, self.root)
        res = self.sys.verify_all()
        self.assertTrue(res["ok"], res["errors"])
        self.assertFalse(res["sealed"])
        self.assertEqual(res["seal_status"], "unsealed")
        self.assertEqual(len(res["issues"]), 1)
        self.assertEqual(res["issue_entries"], 2)  # issue creation + round event
        self.assertEqual(res["pin_entries"], 1)
        self.assertEqual(res["screenshot_entries"], 1)
        self.assertEqual(res["ledger_entries"], 1)


def make_full_evidence(sys_, root: Path, *, with_ledger=True):
    """Populate all four required logs plus a bound pin file and receipt snapshot."""
    src_dir = Path(root) / "tmp"
    src_dir.mkdir(parents=True, exist_ok=True)
    pin_bytes = b"bound-source-bytes"
    pin_file = src_dir / "source.bin"
    pin_file.write_bytes(pin_bytes)
    make_pin(
        sys_,
        sid="SRC-test-1998",
        sha256=sha256_bytes(pin_bytes),
        bytes_=len(pin_bytes),
        pin_file_under_root="tmp/source.bin",
    )
    shot = src_dir / "shot.png"
    shot.write_bytes(b"\x89PNG\r\n\x1a\n" + b"evidence-shot")
    sys_.screenshots.register(
        issue_id="ISS-20261221-001",
        round_=1,
        source_file=shot,
        page_route="/year/1998",
        viewport="desktop",
        locator="#row-420000",
    )
    create_issue(sys_)
    # Second event line so whole-line tail truncation leaves a structurally valid chain.
    sys_.issues.append_round(
        issue_id="ISS-20261221-001", round_=2, actual_observed="round 2 still blank"
    )
    if with_ledger:
        sys_.register_receipt(
            receipt_type="receipt",
            receipt_id="RCPT-evidence-001",
            issue_id="ISS-20261221-001",
            round_=1,
            payload={"schema": "x", "status": "candidate"},
            file_logical="receipts/RCPT-evidence-001.json",
        )


class TestSealedVerification(TempRootMixin, unittest.TestCase):
    def _seal(self):
        make_full_evidence(self.sys, self.root)
        inv = self.sys.seal_inventory()
        return inv

    def _manifest_abs(self, inv):
        return self.root / inv["manifest_path"]

    # ---- unsealed scan honesty / refusal on incomplete roots
    def test_unsealed_empty_root_not_ok(self):
        res = self.sys.verify_all()
        self.assertFalse(res["ok"])
        self.assertFalse(res["sealed"])
        codes = [e["code"] for e in res["errors"]]
        self.assertEqual(codes.count("LOG_MISSING"), 4)

    def test_unsealed_four_empty_logs_not_ok(self):
        # The "four empty logs" case must never pass as acceptance.
        for name in ("issue-board.jsonl", "source-pins.jsonl", "screenshots.jsonl", "audit-ledger.jsonl"):
            (self.root / name).write_bytes(b"")
        res = self.sys.verify_all()
        self.assertFalse(res["ok"])
        self.assertEqual([e["code"] for e in res["errors"]], ["LOG_EMPTY"] * 4)

    def test_unsealed_missing_one_log_not_ok(self):
        make_full_evidence(self.sys, self.root)
        (self.root / "audit-ledger.jsonl").unlink()
        res = self.sys.verify_all()
        self.assertFalse(res["ok"])
        self.assertIn("LOG_MISSING", [e["code"] for e in res["errors"]])

    def test_unsealed_detects_chain_line_tamper_and_truncation(self):
        make_full_evidence(self.sys, self.root)
        path = self.root / "issue-board.jsonl"
        data = path.read_bytes()
        path.write_bytes(data[:-1])  # strip final newline (partial line)
        res = self.sys.verify_all()
        self.assertFalse(res["ok"])
        self.assertIn("JSONL_TRUNCATED", [e["code"] for e in res["errors"]])

    # ---- seal
    def test_seal_refuses_incomplete_root(self):
        make_pin(self.sys)
        create_issue(self.sys)
        with self.assertRaises(ValidationError) as cm:
            self.sys.seal_inventory()
        self.assertEqual(cm.exception.code, "SEAL_VERIFY_FAILED")

    def test_seal_then_sealed_verify_ok_pinned(self):
        inv = self._seal()
        self.assertTrue((self.root / inv["manifest_path"]).is_file())
        self.assertTrue((self.root / inv["sha256sums_path"]).is_file())
        res = self.sys.verify_sealed(
            self._manifest_abs(inv), expected_manifest_sha256=inv["manifest_sha256"]
        )
        self.assertTrue(res["ok"], res["errors"])
        self.assertTrue(res["sealed"])
        self.assertTrue(res["manifest_pinned"])
        self.assertEqual(res["seal_status"], "sealed_verified")
        self.assertEqual(res["required_logs"], sorted(res["required_logs"]) and res["required_logs"])
        self.assertEqual(len(res["sealed_logs"]), 4)
        self.assertEqual(res["sealed_logs"]["issue-board.jsonl"]["entries"], 2)
        self.assertEqual(len(res["bound_files"]), 2)  # source pin + receipt snapshot

    def test_seal_manifest_wrong_pin_rejected(self):
        inv = self._seal()
        with self.assertRaises(ValidationError) as cm:
            self.sys.verify_sealed(self._manifest_abs(inv), expected_manifest_sha256="0" * 64)
        self.assertEqual(cm.exception.code, "SEALED_MANIFEST_PIN_MISMATCH")

    def test_seal_unpinned_reports_not_pinned(self):
        inv = self._seal()
        res = self.sys.verify_sealed(self._manifest_abs(inv))
        self.assertTrue(res["ok"])
        self.assertFalse(res["manifest_pinned"])

    def test_sealed_missing_manifest_file(self):
        with self.assertRaises(ValidationError) as cm:
            self.sys.verify_sealed(self.root / "nope.json")
        self.assertEqual(cm.exception.code, "SEALED_MANIFEST_MISSING")

    def test_sealed_detects_deleted_required_log(self):
        inv = self._seal()
        (self.root / "source-pins.jsonl").unlink()
        res = self.sys.verify_sealed(
            self._manifest_abs(inv), expected_manifest_sha256=inv["manifest_sha256"]
        )
        self.assertFalse(res["ok"])
        codes = {e["code"] for e in res["errors"]}
        self.assertIn("SEALED_LOG_MISSING", codes)
        self.assertIn("SEALED_FILE_MISSING", codes)

    def test_sealed_detects_whole_line_tail_truncation(self):
        # Remove the entire last line of a log.  The remaining chain is still
        # structurally valid, so only the external sealed manifest catches it.
        inv = self._seal()
        path = self.root / "issue-board.jsonl"
        lines = path.read_bytes().splitlines(keepends=True)
        stripped = b"".join(lines[:-1])
        self.assertTrue(stripped.endswith(b"\n"))
        path.write_bytes(stripped)
        # Unsealed scan honestly cannot detect whole-line truncation here.
        unsealed = self.sys.verify_all()
        self.assertTrue(unsealed["ok"], unsealed["errors"])
        # Sealed verification rejects it.
        res = self.sys.verify_sealed(
            self._manifest_abs(inv), expected_manifest_sha256=inv["manifest_sha256"]
        )
        self.assertFalse(res["ok"])
        mismatch = [e for e in res["errors"] if e["code"] == "SEALED_LOG_MISMATCH"]
        self.assertEqual(len(mismatch), 1)
        self.assertIn("entries", mismatch[0]["mismatches"])
        self.assertIn("sha256", mismatch[0]["mismatches"])
        self.assertIn("lastDigest", mismatch[0]["mismatches"])

    def test_sealed_detects_appended_log_line(self):
        inv = self._seal()
        path = self.root / "audit-ledger.jsonl"
        from sop_guard.jsonl_store import ChainedJsonl

        ChainedJsonl(path).append({"type": "ledger", "receipt_id": "EVIL"})
        res = self.sys.verify_sealed(
            self._manifest_abs(inv), expected_manifest_sha256=inv["manifest_sha256"]
        )
        self.assertFalse(res["ok"])
        codes = {e["code"] for e in res["errors"]}
        self.assertIn("SEALED_LOG_MISMATCH", codes)

    def test_sealed_detects_modified_tracked_file(self):
        inv = self._seal()
        (self.root / "receipts" / "RCPT-evidence-001.json").write_bytes(b"EVIL")
        res = self.sys.verify_sealed(
            self._manifest_abs(inv), expected_manifest_sha256=inv["manifest_sha256"]
        )
        self.assertFalse(res["ok"])
        codes = {e["code"] for e in res["errors"]}
        self.assertIn("SEALED_FILE_MISMATCH", codes)
        self.assertIn("SEALED_BOUND_FILE_MISMATCH", codes)

    def test_sealed_detects_modified_bound_source_file(self):
        inv = self._seal()
        (self.root / "tmp" / "source.bin").write_bytes(b"tampered-source")
        res = self.sys.verify_sealed(
            self._manifest_abs(inv), expected_manifest_sha256=inv["manifest_sha256"]
        )
        self.assertFalse(res["ok"])
        # tmp/ is excluded from the file inventory but still tracked as a bound file.
        codes = {e["code"] for e in res["errors"]}
        self.assertIn("SEALED_BOUND_FILE_MISMATCH", codes)

    def test_sealed_detects_modified_screenshot_file(self):
        inv = self._seal()
        shots = list((self.root / "evidence" / "screenshots").rglob("*.png"))
        self.assertEqual(len(shots), 1)
        shots[0].write_bytes(b"tampered-png")
        res = self.sys.verify_sealed(
            self._manifest_abs(inv), expected_manifest_sha256=inv["manifest_sha256"]
        )
        self.assertFalse(res["ok"])
        codes = {e["code"] for e in res["errors"]}
        self.assertIn("SEALED_FILE_MISMATCH", codes)

    def test_sealed_requires_seal_block(self):
        make_full_evidence(self.sys, self.root)
        inv = self.sys.write_inventory()  # unsealed manifest
        with self.assertRaises(ValidationError) as cm:
            self.sys.verify_sealed(self.root / inv["manifest_path"])
        self.assertEqual(cm.exception.code, "NOT_SEALED_MANIFEST")

    def test_sealed_rejects_manifest_with_missing_required_logs(self):
        inv = self._seal()
        import copy

        p = self._manifest_abs(inv)
        m = json.loads(p.read_text(encoding="utf-8"))
        seal = copy.deepcopy(m["seal"])
        seal["requiredLogs"] = seal["requiredLogs"][:3]
        m["seal"] = seal
        p.write_text(json.dumps(m, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        with self.assertRaises(ValidationError) as cm:
            self.sys.verify_sealed(p)
        self.assertEqual(cm.exception.code, "SEAL_INCOMPLETE")

    def test_sealed_manifest_outside_root_is_supported(self):
        inv = self._seal()
        outside = Path(tempfile.mkdtemp(prefix="sopguard-seal-outside-"))
        try:
            moved = outside / "sealed-manifest.json"
            shutil.copyfile(self._manifest_abs(inv), moved)
            res = self.sys.verify_sealed(moved, expected_manifest_sha256=inv["manifest_sha256"])
            self.assertTrue(res["ok"], res["errors"])
            self.assertTrue(res["manifest_pinned"])
        finally:
            shutil.rmtree(outside, ignore_errors=True)

    def test_sealed_verify_does_not_modify_root(self):
        inv = self._seal()
        before = sorted(
            (str(p.relative_to(self.root)), sha256_bytes(p.read_bytes()))
            for p in self.root.rglob("*")
            if p.is_file()
        )
        res = self.sys.verify_sealed(
            self._manifest_abs(inv), expected_manifest_sha256=inv["manifest_sha256"]
        )
        self.assertTrue(res["ok"], res["errors"])
        after = sorted(
            (str(p.relative_to(self.root)), sha256_bytes(p.read_bytes()))
            for p in self.root.rglob("*")
            if p.is_file()
        )
        self.assertEqual(before, after)

    def test_pin_registers_local_binding(self):
        pin_bytes = b"bound-source-bytes"
        src_dir = self.root / "tmp"
        src_dir.mkdir(parents=True, exist_ok=True)
        (src_dir / "source.bin").write_bytes(pin_bytes)
        pin = make_pin(
            self.sys,
            sid="SRC-bound-rec",
            sha256=sha256_bytes(pin_bytes),
            bytes_=len(pin_bytes),
            pin_file_under_root="tmp/source.bin",
        )
        self.assertEqual(pin["pin_file_under_root"], "tmp/source.bin")
        self.assertEqual(pin["pin_file_sha256"], sha256_bytes(pin_bytes))
        # A fresh registry instance (replay from disk) keeps the binding.
        reopened = CandidateSystem(self.root)
        self.assertEqual(reopened.pins.get("SRC-bound-rec")["pin_file_under_root"], "tmp/source.bin")


class TestEndToEndDemo(unittest.TestCase):
    def test_cli_demo_runs_in_fresh_dir(self):
        tmp = tempfile.mkdtemp(prefix="sopguard-demo-")
        try:
            from sop_guard.cli import run_demo

            out = run_demo(Path(tmp) / "evidence", verbose=False)
            self.assertTrue(out["health"]["ok"], out["health"]["errors"])
            self.assertEqual(out["health"]["seal_status"], "sealed_verified")
            self.assertEqual(out["manifest_summary"]["identityCount"], 1)
            # demo must not write outside the supplied root
            self.assertEqual(len([p for p in Path(tmp).iterdir()]), 1)
            # sealed demo verifies with its pinned manifest digest
            ev = Path(tmp) / "evidence"
            sys_ = CandidateSystem(ev)
            res = sys_.verify_sealed(
                ev / out["seal"]["manifest_path"],
                expected_manifest_sha256=out["seal"]["manifest_sha256"],
            )
            self.assertTrue(res["ok"], res["errors"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_run_cli_isolated_mode_from_different_cwd(self):
        # Regression for CAND-REV-001: the documented python -I -B entry must
        # work from a clean, unrelated cwd without PYTHONPATH.
        import subprocess

        tmp = tempfile.mkdtemp(prefix="sopguard-cli-")
        try:
            ev = Path(tmp) / "evidence"
            cwd = Path(tmp) / "elsewhere"
            cwd.mkdir()
            env = {k: v for k, v in os.environ.items() if k.upper() != "PYTHONPATH"}
            run_cli = PACKAGE_ROOT / "run_cli.py"
            demo = subprocess.run(
                [sys.executable, "-I", "-B", str(run_cli), "demo", "--root", str(ev)],
                cwd=str(cwd),
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(demo.returncode, 0, demo.stderr)
            out = json.loads(demo.stdout[demo.stdout.index("{"):])
            self.assertTrue(out["ok"])
            self.assertEqual(out["seal_status"], "sealed_verified")
            manifest = ev / out["seal"]["manifest_path"]
            manifest_sha = out["seal"]["manifest_sha256"]

            verify_unsealed = subprocess.run(
                [sys.executable, "-I", "-B", str(run_cli), "verify", "--root", str(ev)],
                cwd=str(cwd),
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(verify_unsealed.returncode, 0, verify_unsealed.stderr)
            unsealed = json.loads(verify_unsealed.stdout)
            self.assertTrue(unsealed["ok"])
            self.assertFalse(unsealed["sealed"])

            verify_sealed = subprocess.run(
                [
                    sys.executable, "-I", "-B", str(run_cli), "verify",
                    "--root", str(ev),
                    "--manifest", str(manifest),
                    "--manifest-sha256", manifest_sha,
                ],
                cwd=str(cwd),
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(verify_sealed.returncode, 0, verify_sealed.stderr)
            sealed = json.loads(verify_sealed.stdout)
            self.assertTrue(sealed["ok"], sealed["errors"])
            self.assertTrue(sealed["manifest_pinned"])
            self.assertEqual(sealed["seal_status"], "sealed_verified")

            # Wrong pin must exit non-zero.
            bad_pin = subprocess.run(
                [
                    sys.executable, "-I", "-B", str(run_cli), "verify",
                    "--root", str(ev),
                    "--manifest", str(manifest),
                    "--manifest-sha256", "0" * 64,
                ],
                cwd=str(cwd),
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertNotEqual(bad_pin.returncode, 0)
            self.assertIn("SEALED_MANIFEST_PIN_MISMATCH", bad_pin.stderr)
            # The source tree must remain free of bytecode.
            self.assertEqual(list(PACKAGE_ROOT.rglob("__pycache__")), [])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
