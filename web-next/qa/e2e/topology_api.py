#!/usr/bin/env python3
"""Contract tests for the local topology API, using only an isolated harness DB.

Run: python -B qa/e2e/topology_api.py
The topology service must use CTAMAP_PROPOSALS_DB, as the existing harness does.
"""
from __future__ import annotations

import http.cookiejar
import json
import time
import unittest
import urllib.error
import urllib.request
from collections import defaultdict

from harness import IsolatedSite, PROJECT_ROOT

EDIT_LAYER = PROJECT_ROOT / "runtime" / "edit-layers" / "2026" / "features" / "county" / "440000.json"

QUERY = "/api/topology?year=2026&level=county&province=440000"
REVIEWS = "/api/topology/reviews"


class Session:
    """A separate cookie jar for each submitting/reviewing browser session."""

    def __init__(self, site):
        self.site = site
        self.cookies = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.cookies)
        )

    def request(self, method, path, body=None, token=None):
        headers = {"Accept": "application/json"}
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        if token is not None:
            headers["X-Review-Token"] = token
        req = urllib.request.Request(self.site.base_url + path, data=data,
                                     headers=headers, method=method)
        started = time.monotonic()
        outcome = "error/timeout"
        label = body.get("decision", "submit") if method == "POST" and body else ""
        try:
            try:
                response = self.opener.open(req, timeout=180)
            except urllib.error.HTTPError as exc:
                response = exc
            with response:
                raw = response.read()
                try:
                    payload = json.loads(raw.decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    payload = raw.decode("utf-8", "replace")
                outcome = str(response.status)
                return response.status, payload
        finally:
            print(f"HTTP {method} {path} {label} {outcome} {time.monotonic() - started:.2f}s", flush=True)


def rings(geometry):
    if geometry["type"] == "Polygon":
        yield from geometry["coordinates"]
    elif geometry["type"] == "MultiPolygon":
        for polygon in geometry["coordinates"]:
            yield from polygon


def feature_id(feature):
    return feature["properties"]["featureId"]


def shared_vertex(features):
    """Find a real shared edge and an interior vertex shared by exactly two units."""
    vertices = defaultdict(set)
    edges = defaultdict(set)
    incident = defaultdict(set)
    for feature in features:
        fid = feature_id(feature)
        for ring in rings(feature["geometry"]):
            for point in ring:
                vertices[tuple(point[:2])].add(fid)
            for a, b in zip(ring, ring[1:]):
                a, b = tuple(a[:2]), tuple(b[:2])
                if a != b:
                    edge = tuple(sorted((a, b)))
                    edges[edge].add(fid)
                    incident[a].add(edge)
                    incident[b].add(edge)
    for (a, b), owners in edges.items():
        if len(owners) == 2:
            for point in (a, b):
                # Avoid junctions and endpoints on the outer provincial boundary.
                if (vertices[point] == owners and len(incident[point]) == 2
                        and all(edges[e] == owners for e in incident[point])):
                    return sorted(owners), list(point)
    raise AssertionError("2026 Guangdong counties have no shared two-unit boundary vertex")


class TopologyAPI(unittest.TestCase):
    def run(self, result=None):
        started = time.monotonic()
        try:
            return super().run(result)
        finally:
            print(f"TEST {self._testMethodName} {time.monotonic() - started:.2f}s", flush=True)

    @classmethod
    def setUpClass(cls):
        cls.site = IsolatedSite()
        cls.site.start()

    @classmethod
    def tearDownClass(cls):
        cls.site.stop()

    def setUp(self):
        self.author = Session(self.site)
        self.reviewer = Session(self.site)
        # Establish independent sessions before submission.
        self.features = self.fetch(self.author)
        self.fetch(self.reviewer)
        author_cookies = {c.name: c.value for c in self.author.cookies}
        reviewer_cookies = {c.name: c.value for c in self.reviewer.cookies}
        self.assertIn("ctamap_topology_session", author_cookies)
        self.assertIn("ctamap_topology_session", reviewer_cookies)
        self.assertNotEqual(author_cookies["ctamap_topology_session"],
                            reviewer_cookies["ctamap_topology_session"])
        self.ids, self.point = shared_vertex(self.features)
        self.before = {feature_id(f): f for f in self.features}
        self.target = [self.point[0] + 0.00001, self.point[1] + 0.00001]

    def fetch(self, session):
        status, data = session.request("GET", QUERY)
        self.assertEqual(status, 200, data)
        self.assertIsInstance(data, dict)
        self.assertEqual(data.get("type"), "FeatureCollection")
        self.assertIsInstance(data.get("features"), list)
        self.assertTrue(data["features"])
        for feature in data["features"]:
            self.assertIn("version", feature["properties"])
            self.assertIsInstance(feature["properties"]["version"], int)
        return data["features"]

    def submit(self, versions=None, point=None, target=None):
        body = {"year": 2026, "level": "county", "province": "440000",
                "selectedId": self.ids[0],
                "ops": [{"type": "move", "from": point or self.point,
                         "to": target or self.target}],
                "versions": versions if versions is not None else {
                    fid: self.before[fid]["properties"]["version"] for fid in self.ids},
                "reason": "端到端测试共享边界", "source": "isolated e2e"}
        return self.author.request("POST", "/api/topology", body)

    def decision(self, session, proposal_id, decision, token=True):
        return session.request("POST", REVIEWS,
                               {"id": proposal_id, "decision": decision,
                                "reason": "isolated e2e review"},
                               self.site.review_token if token else None)

    def assert_unchanged(self):
        current = {feature_id(f): f for f in self.fetch(self.reviewer)}
        for fid in self.ids:
            self.assertEqual(current[fid]["geometry"], self.before[fid]["geometry"])
            self.assertEqual(current[fid]["properties"]["version"],
                             self.before[fid]["properties"]["version"])

    def test_01_default_versions_and_review_auth(self):
        self.assertTrue(all(f["properties"]["version"] == 0 for f in self.features))
        with EDIT_LAYER.open(encoding="utf-8") as stream:
            layer = json.load(stream)
        self.assertEqual(layer.get("type"), "FeatureCollection")
        expected = {feature_id(f): f["geometry"] for f in layer["features"]}
        actual = {feature_id(f): f["geometry"] for f in self.features}
        self.assertEqual(set(actual), set(expected))
        # Island corrections can supersede edit-layer geometry for affected units.
        for fid in self.ids:
            self.assertEqual(actual[fid], expected[fid],
                             "chosen neighboring units must use the current edit layer")
        for token in (None, "incorrect-token"):
            status, data = self.reviewer.request("GET", REVIEWS + "?status=pending", token=token)
            self.assertIn(status, (401, 403), data)
            status, data = self.decision(self.reviewer, 1, "accept", token=False)
            self.assertIn(status, (401, 403), data)

    def test_02_reject_does_not_change_geometry(self):
        status, result = self.submit()
        self.assertIn(status, (200, 201), result)
        self.assertEqual(result.get("status"), "pending")
        pid = result["id"]
        self.assert_unchanged()
        status, data = self.decision(self.reviewer, pid, "reject")
        self.assertEqual(status, 200, data)
        self.assert_unchanged()

    def test_03_accept_conflict_refresh_and_revert(self):
        status, result = self.submit()
        self.assertIn(status, (200, 201), result)
        self.assertEqual(result.get("status"), "pending")
        pid = result["id"]
        status, listing = self.reviewer.request("GET", REVIEWS + "?status=pending",
                                                token=self.site.review_token)
        self.assertEqual(status, 200, listing)
        self.assertIsInstance(listing.get("items"), list)
        item = next((x for x in listing["items"] if x.get("id") == pid), None)
        self.assertIsNotNone(item, listing)
        self.assertTrue(item.get("changes"), item)
        self.assert_unchanged()

        status, data = self.decision(self.author, pid, "accept")
        self.assertIn(status, (403, 409), f"author must not review own proposal: {data}")
        self.assert_unchanged()
        status, data = self.decision(self.reviewer, pid, "accept")
        self.assertEqual(status, 200, data)
        current = {feature_id(f): f for f in self.fetch(Session(self.site))}
        for fid in self.ids:
            self.assertNotEqual(current[fid]["geometry"], self.before[fid]["geometry"], fid)
            self.assertEqual(current[fid]["properties"]["version"],
                             self.before[fid]["properties"]["version"] + 1, fid)
            coords = [tuple(p[:2]) for ring in rings(current[fid]["geometry"]) for p in ring]
            self.assertIn(tuple(self.target), coords, fid)
            self.assertNotIn(tuple(self.point), coords, fid)

        # Reuse stale versions while targeting the current vertex; no write may occur.
        status, data = self.submit(point=self.target,
                                   target=[self.target[0] + 0.00001, self.target[1]])
        self.assertEqual(status, 409, data)
        after_conflict = {feature_id(f): f for f in self.fetch(self.reviewer)}
        for fid in self.ids:
            self.assertEqual(after_conflict[fid]["geometry"], current[fid]["geometry"])
            self.assertEqual(after_conflict[fid]["properties"]["version"],
                             current[fid]["properties"]["version"])

        status, data = self.decision(self.reviewer, pid, "revert")
        self.assertEqual(status, 200, data)
        reverted = {feature_id(f): f for f in self.fetch(Session(self.site))}
        for fid in self.ids:
            self.assertEqual(reverted[fid]["geometry"], self.before[fid]["geometry"], fid)
            self.assertGreater(reverted[fid]["properties"]["version"],
                               current[fid]["properties"]["version"], fid)


if __name__ == "__main__":
    unittest.main(verbosity=2)
