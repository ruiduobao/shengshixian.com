#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tools/build_year_pages.py 的自测（标准库 unittest，本地只读）。

运行：
  python -I -B -X utf8 tools/test_year_pages.py -v
"""

from __future__ import annotations

import copy
import hashlib
import html
import json
import os
import re
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from pathlib import Path
from unittest import mock

TOOLS_DIR = Path(__file__).resolve().parent
SITE_ROOT = TOOLS_DIR.parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))
if str(SITE_ROOT) not in sys.path:
    sys.path.insert(0, str(SITE_ROOT))

import build_year_pages as byp  # noqa: E402

SITE_ORIGIN = "https://www.shengshixian.com"
YEARS = tuple(range(1949, 2027))
LEVELS = ("province", "prefecture", "county")


class _LinkCollector(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.hrefs = []
        self.scripts = []

    def handle_starttag(self, tag, attrs):
        attrd = dict(attrs)
        if tag == "a" and "href" in attrd:
            self.hrefs.append(attrd["href"])
        if tag == "script":
            self.scripts.append(attrd)


def _text_of(page: str) -> str:
    body = page.split("<body", 1)[1] if "<body" in page else page
    body = re.sub(r"<script.*?</script>", " ", body, flags=re.S)
    body = re.sub(r"<style.*?</style>", " ", body, flags=re.S)
    text = re.sub(r"<[^>]+>", " ", body)
    return html.unescape(re.sub(r"\s+", " ", text))


def _stat(page: str, level: str) -> tuple[int, int]:
    m = re.search(
        rf'id="stat-{level}"\s+data-count="(\d+)"\s+data-native="(\d+)"', page
    )
    if not m:
        raise AssertionError(f"未找到 stat-{level}：{level}")
    return int(m.group(1)), int(m.group(2))


def _resolve_sources():
    catalog = byp.get_config_path("CTAMAP_CATALOG")
    r1_dir = byp.get_config_path("CTAMAP_R1_GPKG_DIR")
    graded = byp.get_config_path("CTAMAP_GRADED_DIR")
    r2 = byp.get_config_path("CTAMAP_R2_GPKG_DIR")
    year_db = byp.resolve_year_db_path(None, r1_dir)
    return catalog, year_db, r1_dir, graded, r2


class AnnualDownloadLinksTest(unittest.TestCase):
    def test_local_and_public_pages_offer_all_direct_formats(self):
        available_1949 = {
            "schema": "ctamap.public-availability-contract.v1",
            "map": {"years": [1949]},
            "files": {"availableYears": [1949], "downloadsEnabled": True},
        }
        for year in (1949, 1995, 2026):
            base = {
                "year": year, "display": dict.fromkeys(LEVELS, 0),
                "provinces": [], "others": [],
            }
            local = dict(base, native=dict.fromkeys(LEVELS, 0), snapshot="",
                         edition="", quality="", evidence_status="", basis="",
                         notes="", annex_events=0, annex_verified=0, annex_pending=0)
            contract = {
                "schema": "ctamap.public-availability-contract.v1",
                "map": {"years": [year]},
                "files": {"availableYears": [year], "downloadsEnabled": True},
            }
            local_page = byp.render_year_html(local, availability_contract=contract)
            for page in (local_page, byp.render_public_year_html(base, availability_contract=contract)):
                parser = _LinkCollector()
                parser.feed(page)
                expected = [f"/api/download?year={year}&format={fmt}"
                            for fmt in ("gpkg", "shp", "kml", "geojson")]
                self.assertEqual([url for url in parser.hrefs if url.startswith('/api/download?')], expected)
                self.assertIn('class="btn btn-primary" href="' + html.escape(expected[0], quote=True), page)
                self.assertIn("省、地、县三级 ZIP", page)

    def test_1949_default_contract_is_conservative_and_has_png_figure(self):
        base = {
            "year": 1949, "display": dict.fromkeys(LEVELS, 0),
            "provinces": [], "others": [],
        }
        local = dict(base, native=dict.fromkeys(LEVELS, 0), snapshot="1949 分区建国初期（日期分区待核）",
                     edition="earlymerge R6 frozen R5 reference", quality="reference",
                     evidence_status="reference", basis="partitioned_not_unified_jan1",
                     notes="", annex_events=0, annex_verified=0, annex_pending=0)
        page = byp.render_year_html(local)
        self.assertNotIn("/api/download?year=1949", page)
        self.assertNotIn("/download/?year=1949", page)
        self.assertNotIn("/atlas/?year=1949", page)
        self.assertIn('href="/atlas/"', page)
        self.assertIn('href="/download/"', page)
        self.assertIn('data-map-available="false"', page)
        self.assertIn('data-files-available="false"', page)
        self.assertIn("fig-1949-partition-timeline.png", page)
        self.assertNotIn("fig-1949-partition-timeline.svg", page)
        self.assertNotIn("<svg", page)
        self.assertIn("1949 年公开范围状态（按实际 map/files 合同）", _text_of(page))
        self.assertIn("不是全国统一元旦状态", _text_of(page))
        self.assertIn("不把县面当法定界线", _text_of(page))
        self.assertIn("同团队 1949–2026", _text_of(page))


class YearPagesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog_path, cls.year_db_path, cls.r1_dir, cls.graded_dir, cls.r2_dir = (
            _resolve_sources()
        )
        if cls.catalog_path is None or not Path(cls.catalog_path).is_file():
            raise unittest.SkipTest("CTAMAP_CATALOG 不可用，跳过依赖真实目录的测试")
        if not Path(cls.year_db_path).is_file():
            raise unittest.SkipTest("本地年库不可用，跳过依赖真实年库的测试")
        cls.tmp = tempfile.TemporaryDirectory(prefix="ctamap_year_pages_")
        cls.dist = Path(cls.tmp.name) / "dist"
        cls.dist.mkdir(parents=True, exist_ok=True)
        # 旧站/现有产物哨兵：生成器不得修改或清理它们。
        cls.old_sitemap = cls.dist / "sitemap.xml"
        cls.old_sitemap.write_text("<urlset>OLD-SITEMAP-SENTINEL</urlset>", encoding="utf-8")
        cls.old_index = cls.dist / "index.html"
        cls.old_index.write_text("OLD-INDEX-SENTINEL", encoding="utf-8")
        cls.old_assets = cls.dist / "assets"
        cls.old_assets.mkdir(exist_ok=True)
        (cls.old_assets / "app.js").write_text("// old asset", encoding="utf-8")

        cls.all_data = byp.collect_year_data(
            catalog_path=cls.catalog_path,
            year_db_path=cls.year_db_path,
            r1_gpkg_dir=cls.r1_dir,
            graded_dir=cls.graded_dir,
            r2_dir=cls.r2_dir,
        )
        fixture_contract = {
            "schema": "ctamap.public-availability-contract.v1",
            "map": {"years": list(YEARS)},
            "files": {"availableYears": list(YEARS), "downloadsEnabled": True},
        }
        cls.result = byp.write_outputs(cls.all_data, cls.dist, fixture_contract)
        cls.pages = {
            year: (cls.dist / "years" / str(year) / "index.html").read_text(
                encoding="utf-8"
            )
            for year in YEARS
        }
        cls.sitemap = (cls.dist / "sitemap-years.xml").read_text(encoding="utf-8")
        cls.by_year = {item["year"]: item for item in cls.all_data}

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    # ---- 输出范围与旧站不冲突 ----

    def test_78_pages_and_sitemap_generated(self):
        self.assertEqual(self.result["pages"], 78)
        files = sorted(
            p.relative_to(self.dist).as_posix()
            for p in (self.dist / "years").rglob("*")
            if p.is_file()
        )
        expected = sorted(f"years/{y}/index.html" for y in YEARS)
        self.assertEqual(files, expected)
        self.assertTrue((self.dist / "sitemap-years.xml").is_file())

    def test_existing_sitemap_and_assets_untouched(self):
        self.assertEqual(
            self.old_sitemap.read_text(encoding="utf-8"),
            "<urlset>OLD-SITEMAP-SENTINEL</urlset>",
        )
        self.assertEqual(self.old_index.read_text(encoding="utf-8"), "OLD-INDEX-SENTINEL")
        self.assertEqual(
            (self.old_assets / "app.js").read_text(encoding="utf-8"), "// old asset"
        )
        # 只写 sitemap-years.xml，不生成/替换 sitemap.xml。
        self.assertNotIn("sitemap.xml", self.sitemap)
        self.assertTrue(self.sitemap.lstrip().startswith('<?xml version="1.0"'))

    def test_deterministic_and_only_writes_year_outputs(self):
        with tempfile.TemporaryDirectory(prefix="ctamap_year_pages_a_") as a, tempfile.TemporaryDirectory(
            prefix="ctamap_year_pages_b_"
        ) as b:
            byp.write_outputs(self.all_data, Path(a))
            byp.write_outputs(self.all_data, Path(b))
            self.assertEqual(
                (Path(a) / "years" / "1949" / "index.html").read_bytes(),
                (Path(b) / "years" / "1949" / "index.html").read_bytes(),
            )
            self.assertEqual(
                (Path(a) / "sitemap-years.xml").read_bytes(),
                (Path(b) / "sitemap-years.xml").read_bytes(),
            )

    # ---- 数量真实性与 SEO 基础 ----

    def test_counts_match_catalog_and_year_db_for_all_years(self):
        catalog = byp.load_catalog_manifest(Path(self.catalog_path))
        _meta, native = byp.load_year_db(Path(self.year_db_path))
        for year in YEARS:
            page = self.pages[year]
            display = byp.level_totals(catalog[year])
            for level in LEVELS:
                got_display, got_native = _stat(page, level)
                self.assertEqual(got_display, display[level], f"{year} {level} 展示数")
                self.assertEqual(got_native, native[year][level], f"{year} {level} 原生数")
            if year in byp.GRADE_YEARS:
                grade = self.by_year[year]["grade"]
                self.assertIsNotNone(grade, f"{year} 缺分级报告")
                self.assertEqual(grade["main"] + grade["limited"], display["county"])
                self.assertEqual(
                    grade["main"] + grade["limited"] + grade["catalog_native"],
                    native[year]["county"],
                )
            self.assertEqual(
                sum(p["prefecture"] for p in self.by_year[year]["provinces"])
                + sum(o["prefecture"] for o in self.by_year[year]["others"]),
                display["prefecture"],
                f"{year} 省级目录地级合计",
            )
            self.assertEqual(
                sum(p["county"] for p in self.by_year[year]["provinces"])
                + sum(o["county"] for o in self.by_year[year]["others"]),
                display["county"],
                f"{year} 省级目录县级合计",
            )

    def test_key_year_counts(self):
        self.assertEqual(_stat(self.pages[1949], "province"), (51, 51))
        self.assertEqual(_stat(self.pages[1949], "prefecture"), (523, 523))
        self.assertEqual(_stat(self.pages[1949], "county"), (2248, 2632))
        self.assertEqual(_stat(self.pages[1959], "county"), (2150, 2234))
        self.assertEqual(_stat(self.pages[1995], "province"), (30, 30))
        self.assertEqual(_stat(self.pages[2026], "county"), (2854, 2854))
        self.assertIn("2632", _text_of(self.pages[1949]))
        self.assertIn("2248", _text_of(self.pages[1949]))

    def test_r2_counts_for_1995_to_1999(self):
        expected = {
            1995: (34, 361, 2854),
            1996: (34, 344, 2858),
            1997: (34, 346, 2867),
            1998: (36, 346, 2871),
            1999: (35, 348, 2871),
        }
        r2 = byp.load_r2_counts(Path(self.r2_dir))
        for year, want in expected.items():
            got = tuple(r2[year][level] for level in LEVELS)
            self.assertEqual(got, want, f"{year} R2 行数")
            page = self.pages[year]
            self.assertIn("R2 下载与 R1 展示差异", page)
            self.assertIn("R2_CARRIER_PATCH", page)
            text = _text_of(page)
            for value in want:
                self.assertIn(str(value), text)
        text1995 = _text_of(self.pages[1995])
        self.assertIn("5 处", text1995)
        self.assertIn("占位码 0", text1995)
        text2026 = _text_of(self.pages[2026])
        self.assertIn("本年不在 R2 修正范围内", text2026)

    def test_grade_reference_and_early_exception(self):
        text1949 = _text_of(self.pages[1949])
        self.assertIn("1949 年建国初期例外", text1949)
        self.assertIn("不是全国统一元旦状态", text1949)
        self.assertIn("原生县面存在严重错位", text1949)
        self.assertIn("1615", text1949)
        self.assertIn("633", text1949)
        self.assertIn("384", text1949)
        self.assertIn("分级参考限制与位置说明（1949–1979）", text1949)
        self.assertIn("法定用途", text1949)
        text1959 = _text_of(self.pages[1959])
        self.assertIn("2150", text1959)
        self.assertIn("84", text1959)
        text1980 = _text_of(self.pages[1980])
        self.assertIn("仅覆盖 1949–1979 年", text1980)
        self.assertNotIn("1949 年建国初期例外", text1980)

    def test_canonical_title_description_and_searchability(self):
        titles = set()
        descriptions = set()
        for year in YEARS:
            page = self.pages[year]
            canonical = f"{SITE_ORIGIN}/years/{year}/"
            self.assertIn(f'<link rel="canonical" href="{canonical}">', page)
            self.assertIn('name="viewport" content="width=device-width', page)
            self.assertIn('name="theme-color" content="#faf9f5"', page)
            self.assertIn('name="robots" content="index,follow"', page)
            title_m = re.search(r"<title>(.*?)</title>", page, re.S)
            self.assertIsNotNone(title_m)
            title = html.unescape(title_m.group(1))
            self.assertIn(f"{year} 年", title)
            titles.add(title)
            desc_m = re.search(r'<meta name="description" content="(.*?)">', page)
            self.assertIsNotNone(desc_m)
            desc = html.unescape(desc_m.group(1))
            self.assertGreater(len(desc), 40)
            descriptions.add(desc)
            self.assertIn(f'name="keywords"', page)
            self.assertIn(f'<meta property="og:url" content="{canonical}">', page)
            self.assertIn('<meta property="og:locale" content="zh_CN">', page)
            self.assertIn(f'<meta name="twitter:title" content="{html.escape(title, quote=True)}">', page)
            self.assertIn(f'<meta name="twitter:description" content="{html.escape(desc, quote=True)}">', page)
            # JSON-LD 可解析且 URL 一致
            ld = re.search(
                r'<script type="application/ld\+json">(.*?)</script>', page, re.S
            )
            self.assertIsNotNone(ld)
            payload = json.loads(ld.group(1))
            self.assertEqual(payload["@type"], "Dataset")
            self.assertEqual(payload["url"], canonical)
            self.assertEqual(payload["temporalCoverage"], str(year))
        self.assertEqual(len(titles), 78)
        self.assertEqual(len(descriptions), 78)

    def test_visual_tokens_and_mobile_css(self):
        page = self.pages[2017]
        for token in ("#faf9f5", "#142f40", "#087f78", "max-width:720px", "grid-template-columns"):
            self.assertIn(token, page)
        self.assertNotIn("http://", page)

    # ---- 入口链接、翻年与省级目录 ----

    def test_entry_links_and_prev_next(self):
        for year in YEARS:
            page = self.pages[year]
            self.assertIn('href="/"', page)
            self.assertIn(f'href="/atlas/?year={year}"', page)
            self.assertIn(f'href="/download/?year={year}"', page)
            self.assertIn(f'href="/edit/?year={year}"', page)
            self.assertIn('href="/guide/"', page)
            parser = _LinkCollector()
            parser.feed(page)
            if year > 1949:
                self.assertIn(f"/years/{year - 1}/", parser.hrefs)
                self.assertNotIn("/years/1948/", parser.hrefs)
            if year < 2026:
                self.assertIn(f"/years/{year + 1}/", parser.hrefs)
                self.assertNotIn("/years/2027/", parser.hrefs)
            if year == 1949:
                self.assertNotIn("/years/1948/", page)
                self.assertIn("已是起始年度", page)
            if year == 2026:
                self.assertNotIn("/years/2027/", page)
                self.assertIn("已是最后年度", page)

    def test_province_directory_links_are_real(self):
        catalog = byp.load_catalog_manifest(Path(self.catalog_path))
        for year in YEARS:
            page = self.pages[year]
            section = re.search(
                r'<section class="card" id="provinces".*?</section>', page, re.S
            )
            self.assertIsNotNone(section, f"{year} 缺省级目录")
            expected_codes = []
            for item in catalog[year]["levels"]["province"]:
                code = str(item.get("code") or "")
                if re.match(r"^[0-9]{6}$", code) and code != "000000":
                    expected_codes.append(code)
            links = re.findall(
                rf'href="/atlas/\?year={year}&amp;province=([0-9]{{6}})&amp;level=county"',
                section.group(0),
            )
            self.assertEqual(len(links), len(expected_codes), f"{year} 省级链接数")
            self.assertEqual(set(links), set(expected_codes))
            text = _text_of(section.group(0))
            self.assertIn(f"{year} 年省级目录", text)
            self.assertIn("共 ", text)
        # 抽查真实名称与链接
        self.assertIn(
            'href="/atlas/?year=1949&amp;province=110000&amp;level=county">北京市</a>',
            self.pages[1949],
        )
        self.assertIn(
            'href="/atlas/?year=2026&amp;province=110000&amp;level=county">北京市</a>',
            self.pages[2026],
        )

    # ---- 转义与安全 ----

    def test_esc_helper(self):
        self.assertEqual(byp.esc('<a href="x">&'), "&lt;a href=&quot;x&quot;&gt;&amp;")
        self.assertEqual(byp.esc(None), "")

    def test_static_content_is_html_escaped(self):
        sample = copy.deepcopy(self.by_year[1949])
        sample["snapshot"] = '<script>alert("snap")</script>'
        sample["edition"] = '"><svg/onload=alert(2)>'
        sample["quality"] = "<img src=x onerror=alert(3)>"
        sample["evidence_status"] = "<script>alert(4)</script>"
        sample["basis"] = "<script>alert(5)</script>"
        sample["notes"] = "<script>alert(6)</script>"
        sample["provinces"][0]["name"] = '<b onmouseover=alert(7)>北京市</b>'
        sample["others"].append(
            {
                "code": "<script>alert(8)</script>",
                "name": '<img src=x onerror=alert(9)>',
                "prefecture": 1,
                "county": 2,
                "link": False,
            }
        )
        rendered = byp.render_year_html(sample, [sample])
        for forbidden in (
            '<script>alert("snap")',
            "<script>alert(4)",
            "<script>alert(5)",
            "<script>alert(6)",
            "<script>alert(8)",
            "<img src=x",
            "<svg/onload",
            "<b onmouseover",
        ):
            self.assertNotIn(forbidden, rendered)
        self.assertIn("&lt;script&gt;alert(&quot;snap&quot;)&lt;/script&gt;", rendered)
        self.assertIn("&lt;img src=x onerror=alert(3)&gt;", rendered)
        self.assertEqual(rendered.count("<script"), 1)
        self.assertEqual(rendered.count("</script>"), 1)
        self.assertIn('<script type="application/ld+json">', rendered)
        # 注入后 JSON-LD 仍必须是合法 JSON，且 < 已被转成 \u003c
        ld = re.search(
            r'<script type="application/ld\+json">(.*?)</script>', rendered, re.S
        )
        self.assertIsNotNone(ld)
        self.assertNotIn("<", ld.group(1))
        payload = json.loads(ld.group(1))
        self.assertEqual(payload["@type"], "Dataset")

    def test_no_published_claim_or_comment_threads(self):
        for year in (1949, 1995, 2026):
            text = _text_of(self.pages[year])
            for phrase in ("已发布", "正式上线", "已上线", "评论", "留言"):
                self.assertNotIn(phrase, text, f"{year} 出现 {phrase}")

    # ---- sitemap ----

    def test_sitemap_years_xml(self):
        root = ET.fromstring(self.sitemap)
        ns = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}
        urls = root.findall("sm:url", ns)
        self.assertEqual(len(urls), 78)
        locs = [u.find("sm:loc", ns).text for u in urls]
        self.assertEqual(locs, [f"{SITE_ORIGIN}/years/{y}/" for y in YEARS])
        self.assertEqual(len(set(locs)), 78)

    # ---- 路径与 CLI ----

    def test_no_hardcoded_drive_letters_and_uses_local_paths(self):
        source = (TOOLS_DIR / "build_year_pages.py").read_text(encoding="utf-8")
        self.assertIsNone(
            re.search(r"(?<![A-Za-z])[A-Za-z]:[\\/]", source),
            "生成器不应包含硬编码盘符",
        )
        self.assertIn("local_paths.get_path", source)
        self.assertIn("CTAMAP_CATALOG", source)
        self.assertIn("CTAMAP_R1_GPKG_DIR", source)
        self.assertIn("CTAMAP_R2_GPKG_DIR", source)
        self.assertIn("CTAMAP_GRADED_DIR", source)
        # 不向外发数据：生成器不含网络客户端。
        for token in ("urllib", "requests", "http.client", "socket"):
            self.assertNotIn(token, source)

    def test_gpkg_fallback_for_single_year(self):
        if self.r1_dir is None:
            self.skipTest("无 CTAMAP_R1_GPKG_DIR")
        entry = byp.load_catalog_from_gpkg(Path(self.r1_dir), 1949)
        totals = byp.level_totals(entry)
        self.assertEqual(totals, {"province": 51, "prefecture": 523, "county": 2632})
        provinces, others = byp.build_province_directory(entry)
        self.assertEqual(len(provinces), 51)
        self.assertTrue(any(o["code"] == "000000" for o in others))

    def test_cli_main_with_dist_argument(self):
        with tempfile.TemporaryDirectory(prefix="ctamap_year_pages_cli_") as tmp:
            out = Path(tmp) / "out"
            rc = byp.main(["--dist", str(out)])
            self.assertEqual(rc, 0)
            self.assertEqual(len(list((out / "years").glob("*/index.html"))), 78)
            self.assertTrue((out / "sitemap-years.xml").is_file())

    # ---- 不向用户暴露内伶仃岛专项说明、标识与文件名后缀 ----

    def test_no_user_facing_island_special_content(self):
        for year in (1949, 1995, 2020, 2026):
            page = self.pages[year]
            text = _text_of(page)
            self.assertNotIn("island", page.lower())
            for token in (
                "内伶仃",
                "NLD",
                "neilingding-island",
                "island-correction",
                "data-island",
                "修正年份标注",
                "归属修正",
            ):
                self.assertNotIn(token, page)
                self.assertNotIn(token, text)

        # 即使注入历史 island 字段，渲染也不得输出专项说明或标识。
        sample = copy.deepcopy(self.by_year[2020])
        sample["island"] = {"year": 2020, "version": "R1", "approved": True}
        rendered = byp.render_year_html(sample, [sample])
        self.assertNotIn("island", rendered.lower())
        for token in ("内伶仃", "neilingding-island", "修正年份标注", "归属修正"):
            self.assertNotIn(token, rendered)

        source = (TOOLS_DIR / "build_year_pages.py").read_text(encoding="utf-8")
        for token in (
            "CTAMAP_ISLAND_DIR",
            "island_dir",
            "load_island_corrections",
            "--island-dir",
            "island-correction",
            "data-island",
            "内伶仃岛",
            "修正年份标注",
        ):
            self.assertNotIn(token, source)

    # ---- 云端公开目录版（--public-root） ----

    @staticmethod
    def _write_json(path: Path, obj):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")

    def _make_public_fixture(self, root: Path):
        self._write_json(
            root / "packages" / "1949" / "catalog.json",
            {
                "year": 1949,
                "sourceYear": 1949,
                "inherited": False,
                "private_note": "SECRET_CATALOG",
                "levels": {
                    "province": [
                        {"code": "110000", "name": "北京市", "count": 1, "bbox": [0, 0, 1, 1]},
                        {"code": "130000", "name": "河北省", "count": 1, "bbox": [0, 0, 1, 1]},
                    ],
                    "prefecture": [
                        {"code": "110000", "name": "北京市", "count": 1},
                        {"code": "130000", "name": "河北省", "count": 9},
                    ],
                    "county": [
                        {"code": "110000", "name": "北京市", "count": 9},
                        {"code": "130000", "name": "河北省", "count": 120},
                    ],
                },
            },
        )
        self._write_json(
            root / "packages" / "1950" / "catalog.json",
            {
                "year": 1950,
                "sourceYear": 1949,
                "inherited": True,
                "levels": {
                    "province": [
                        {"code": "110000", "name": "北京市", "count": 1},
                        {"code": "130000", "name": "河北省", "count": 1},
                    ],
                    "prefecture": [
                        {"code": "110000", "name": "北京市", "count": 1},
                        {"code": "130000", "name": "河北省", "count": 9},
                    ],
                    "county": [
                        {"code": "110000", "name": "北京市", "count": 9},
                        {"code": "130000", "name": "河北省", "count": 121},
                    ],
                },
            },
        )
        downloads_index = {
            "files": [
                {
                    "year": 1949,
                    "name": "ctamap_1949_public.gpkg",
                    "bytes": 2048,
                    "version": "R1",
                    "url": "downloads/ctamap_1949_public.gpkg",
                    "sha256": "SECRET_SHA",
                    "local_path": "D:/secret/private.gpkg",
                    "private_note": "SECRET_NOTE",
                },
                {
                    "year": 1950,
                    "name": "ctamap_1950_public.zip",
                    "bytes": 2097152,
                    "version": "public",
                    "url": "/downloads/ctamap_1950_public.zip",
                },
                {
                    "year": 1950,
                    "name": "../secret.zip",
                    "bytes": 1,
                    "url": "file:///D:/secret/private.zip",
                },
                {
                    "year": 1950,
                    "name": "bad.gpkg",
                    "url": "javascript:alert(1)",
                },
                {
                    "year": 1951,
                    "name": "ctamap_1951_public.gpkg",
                    "url": "https://example.org/ctamap_1951_public.gpkg",
                },
            ]
        }
        self._write_json(root / "downloads" / "index.json", downloads_index)
        return downloads_index

    def test_public_mode_generates_simplified_pages_without_private_data(self):
        with tempfile.TemporaryDirectory(prefix="ctamap_public_root_") as tmp:
            root = Path(tmp)
            original_index = self._make_public_fixture(root)
            # 公开模式不得读取本机私有配置（即使环境变量存在）
            with mock.patch.dict(
                os.environ, {"CTAMAP_CATALOG": "SHOULD-NOT-BE-USED"}
            ), mock.patch.object(
                byp,
                "get_config_path",
                side_effect=AssertionError("public mode must not read local config"),
            ):
                rc = byp.main(["--public-root", str(root)])
            self.assertEqual(rc, 0)
            pages = sorted((root / "years").glob("*/index.html"))
            self.assertEqual([p.parent.name for p in pages], ["1949", "1950"])
            self.assertTrue((root / "sitemap-years.xml").is_file())
            self.assertFalse((root / "years" / "1951").exists())
            # 不修改公开根目录中的原始数据
            self.assertEqual(
                json.loads((root / "downloads" / "index.json").read_text(encoding="utf-8")),
                original_index,
            )

            page1949 = (root / "years" / "1949" / "index.html").read_text(encoding="utf-8")
            page1950 = (root / "years" / "1950" / "index.html").read_text(encoding="utf-8")
            self.assertIn('data-page-mode="public"', page1949)
            self.assertIn('id="stat-province" data-count="2"', page1949)
            self.assertIn('id="stat-prefecture" data-count="10"', page1949)
            self.assertIn('id="stat-county" data-count="129"', page1949)
            self.assertIn('id="stat-county" data-count="130"', page1950)
            self.assertNotIn("data-native=", page1949)

            # 未提供合同时，1949 与 1950 都保守呈现并导到动态总页
            text1949 = _text_of(page1949)
            self.assertIn("1949 年公开范围状态（按实际 map/files 合同）", text1949)
            self.assertIn("1949 年省级目录", text1949)
            self.assertIn("分区建国初期名义快照", text1949)
            self.assertNotIn("公开简化", text1949)
            self.assertNotIn("/atlas/?year=1949", page1949)
            self.assertNotIn("/download/?year=1949", page1949)
            self.assertNotIn("/api/download?year=1949", page1949)
            self.assertIn('href="/atlas/"', page1949)
            self.assertIn('href="/download/"', page1949)
            self.assertIn("fig-1949-partition-timeline.png", page1949)
            self.assertNotIn("ctamap_1949_public.gpkg", page1949)
            self.assertNotIn("ctamap_1950_public.zip", page1950)
            self.assertNotIn("/downloads/ctamap_1950_public.zip", page1950)
            self.assertNotIn("/atlas/?year=1950", page1950)
            self.assertNotIn("/download/?year=1950", page1950)
            self.assertNotIn("/api/download?year=1950", page1950)
            self.assertIn('href="/atlas/"', page1950)
            self.assertIn('href="/download/"', page1950)
            self.assertIn('data-contract-present="false"', page1950)
            self.assertIn('data-map-available="false"', page1950)
            self.assertIn('data-files-available="false"', page1950)
            self.assertIn("源年份为 1949 年", _text_of(page1950))
            self.assertIn("团队修订公开版", page1950)
            self.assertIn("公开目录说明", _text_of(page1950))
            self.assertNotIn("公开简化", page1950)

            # 明确合同含 1949 时自动输出当年入口与公开下载条目
            contract_path = Path(tmp) / "contract-1949.json"
            contract_path.write_text(json.dumps({
                "schema": "ctamap.public-availability-contract.v1",
                "map": {"years": [1949]},
                "files": {"availableYears": [1949], "downloadsEnabled": True},
            }), encoding="utf-8")
            out_avail = Path(tmp) / "dist-available"
            with mock.patch.object(
                byp,
                "get_config_path",
                side_effect=AssertionError("public mode must not read local config"),
            ):
                rc_avail = byp.main([
                    "--public-root", str(root), "--dist", str(out_avail),
                    "--availability-contract", str(contract_path),
                ])
            self.assertEqual(rc_avail, 0)
            page1949_avail = (out_avail / "years" / "1949" / "index.html").read_text(encoding="utf-8")
            self.assertIn('href="/atlas/?year=1949"', page1949_avail)
            self.assertIn('href="/download/?year=1949"', page1949_avail)
            self.assertIn("/api/download?year=1949&amp;format=gpkg", page1949_avail)
            self.assertIn("ctamap_1949_public.gpkg", page1949_avail)
            self.assertIn("2.0 KB", page1949_avail)
            self.assertIn('href="/downloads/ctamap_1949_public.gpkg"', page1949_avail)
            self.assertIn(
                'href="/atlas/?year=1949&amp;province=110000&amp;level=county">北京市</a>',
                page1949_avail,
            )

            # 公开页不包含本地私有内容/标记；1949 允许正文保留快照/参考/源注，
            # 1950 团队修订公开版页面继续不出现内部研究词。
            for page in (page1949, page1950):
                for secret in (
                    "SECRET_SHA",
                    "SECRET_NOTE",
                    "SECRET_CATALOG",
                    "SECRET_ISLAND",
                    "D:/secret",
                    "file:///",
                    "javascript:",
                    "../secret.zip",
                    "年度研究交付",
                    "内伶仃",
                    "island",
                    "neilingding-island",
                    "NLD",
                    "修正年份标注",
                ):
                    self.assertNotIn(secret, page)
                self.assertNotIn("http://", page)
                self.assertIn(f'rel="canonical" href="{SITE_ORIGIN}/years/', page)
                self.assertIn('name="viewport" content="width=device-width', page)
                self.assertIn("#faf9f5", page)
                self.assertIn("#142f40", page)
                self.assertIn("#087f78", page)
            for secret in ("earlymerge", "分级参考", "证据等级", "原生记录", "快照"):
                self.assertNotIn(secret, page1950)

            # 翻年只链接公开年份
            self.assertIn('href="/years/1950/"', page1949)
            self.assertNotIn('href="/years/1948/"', page1949)
            self.assertIn('href="/years/1949/"', page1950)
            self.assertNotIn('href="/years/1951/"', page1950)

            # 只含公开年份的 sitemap
            sitemap = (root / "sitemap-years.xml").read_text(encoding="utf-8")
            root_xml = ET.fromstring(sitemap)
            ns = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}
            locs = [u.find("sm:loc", ns).text for u in root_xml.findall("sm:url", ns)]
            self.assertEqual(
                locs,
                [f"{SITE_ORIGIN}/years/1949/", f"{SITE_ORIGIN}/years/1950/"],
            )

    def test_public_root_with_explicit_dist_override(self):
        with tempfile.TemporaryDirectory(prefix="ctamap_public_root_dist_") as tmp:
            root = Path(tmp) / "public"
            root.mkdir()
            self._make_public_fixture(root)
            out = Path(tmp) / "dist"
            rc = byp.main(["--public-root", str(root), "--dist", str(out)])
            self.assertEqual(rc, 0)
            self.assertEqual(
                sorted(p.parent.name for p in (out / "years").glob("*/index.html")),
                ["1949", "1950"],
            )
            self.assertFalse((root / "years").exists())
            self.assertFalse((root / "sitemap-years.xml").exists())

    def test_parse_public_download_index_variants_and_sanitizing(self):
        raw = {
            "files": [
                {
                    "year": "1949",
                    "filename": "a.gpkg",
                    "path": "downloads/a.gpkg",
                    "size": 100,
                    "variant": "R1",
                    "private": "SECRET_FIELD",
                },
                {"year": 1950, "name": "../evil.gpkg", "url": "file:///C:/secret"},
                {"year": 1950, "name": "ok.gpkg", "url": "javascript:alert(1)"},
                {
                    "year": 1950,
                    "name": "https-ok.gpkg",
                    "url": "https://example.org/public/https-ok.gpkg",
                },
            ]
        }
        parsed = byp.parse_public_download_index(raw)
        self.assertEqual(
            parsed[1949],
            [
                {
                    "year": 1949,
                    "name": "a.gpkg",
                    "url": "/downloads/a.gpkg",
                    "version": "R1",
                    "bytes": 100,
                }
            ],
        )
        self.assertEqual([e["name"] for e in parsed[1950]], ["ok.gpkg", "https-ok.gpkg"])
        self.assertIsNone(parsed[1950][0]["url"])
        self.assertEqual(
            parsed[1950][1]["url"], "https://example.org/public/https-ok.gpkg"
        )
        self.assertNotIn("SECRET_FIELD", json.dumps(parsed, ensure_ascii=False))

        mapping = byp.parse_public_download_index(
            {"1949": {"name": "b.gpkg", "url": "/downloads/b.gpkg", "bytes": 1}}
        )
        self.assertEqual(mapping[1949][0]["name"], "b.gpkg")
        nested = byp.parse_public_download_index(
            {"years": {"1950": [{"name": "c.gpkg", "url": "downloads/c.gpkg"}]}}
        )
        self.assertEqual(nested[1950][0]["url"], "/downloads/c.gpkg")
        nested_years = byp.parse_public_download_index(
            {"years": [{"year": 1950, "files": [{"name": "d.gpkg", "url": "downloads/d.gpkg"}]}]}
        )
        self.assertEqual(nested_years[1950][0]["name"], "d.gpkg")
        self.assertEqual(nested_years[1950][0]["url"], "/downloads/d.gpkg")
        self.assertNotIn("revision", json.dumps(parsed, ensure_ascii=False))

        # 内部维护批次后缀不得保留在公开文件名或下载地址中。
        stripped = byp.parse_public_download_index(
            {
                "files": [
                    {
                        "year": 2020,
                        "name": "CTAmap_2020_R2_neilingding-island.gpkg",
                        "url": "/downloads/CTAmap_2020_R2_neilingding-island.gpkg",
                        "version": "R2",
                        "bytes": 1024,
                        "revision": "neilingding-island",
                    },
                    {
                        "year": 2021,
                        "name": "T2021_NLD.gpkg",
                        "url": "/downloads/T2021_NLD.gpkg",
                    },
                ]
            }
        )
        self.assertEqual(
            stripped[2020],
            [
                {
                    "year": 2020,
                    "name": "CTAmap_2020_R2.gpkg",
                    "url": "/downloads/CTAmap_2020_R2.gpkg",
                    "version": "R2",
                    "bytes": 1024,
                }
            ],
        )
        self.assertEqual(stripped[2021][0]["name"], "T2021.gpkg")
        self.assertEqual(stripped[2021][0]["url"], "/downloads/T2021.gpkg")

    def test_public_data_escaping_and_catalog_validation(self):
        with tempfile.TemporaryDirectory(prefix="ctamap_public_escape_") as tmp:
            root = Path(tmp)
            self._write_json(
                root / "packages" / "2026" / "catalog.json",
                {
                    "year": 2026,
                    "sourceYear": 2026,
                    "inherited": False,
                    "levels": {
                        "province": [
                            {
                                "code": "110000",
                                "name": '<script>alert("prov")</script>',
                                "count": 1,
                            }
                        ],
                        "prefecture": [
                            {"code": "110000", "name": "北京市", "count": 1}
                        ],
                        "county": [
                            {"code": "110000", "name": "北京市", "count": 2}
                        ],
                    },
                },
            )
            data = byp.collect_public_data(root)
            page = byp.render_public_year_html(data[0], data)
            self.assertNotIn('<script>alert("prov")', page)
            self.assertIn("&lt;script&gt;alert(&quot;prov&quot;)&lt;/script&gt;", page)
            self.assertEqual(page.count("<script"), 1)
            self.assertIn('id="stat-county" data-count="2"', page)
            self.assertIn("公开下载索引中暂无本年条目", page)

            # 校验目录年份不匹配会拒绝
            self._write_json(
                root / "packages" / "2025" / "catalog.json",
                {
                    "year": 2026,
                    "levels": {"province": [], "prefecture": [], "county": []},
                },
            )
            with self.assertRaises(RuntimeError):
                byp.load_public_catalog(root, 2025)


    def test_public_page_hides_island_suffix_and_revision_label(self):
        with tempfile.TemporaryDirectory(prefix="ctamap_public_island_") as tmp:
            root = Path(tmp)
            self._write_json(
                root / "packages" / "2020" / "catalog.json",
                {
                    "year": 2020,
                    "sourceYear": 2020,
                    "inherited": False,
                    "levels": {
                        "province": [{"code": "110000", "name": "北京市", "count": 1}],
                        "prefecture": [{"code": "110000", "name": "北京市", "count": 1}],
                        "county": [{"code": "110000", "name": "北京市", "count": 2}],
                    },
                },
            )
            self._write_json(
                root / "downloads" / "index.json",
                {
                    "files": [
                        {
                            "year": 2020,
                            "name": "CTAmap_2020_R2_neilingding-island.gpkg",
                            "url": "/downloads/CTAmap_2020_R2_neilingding-island.gpkg",
                            "bytes": 1024,
                            "version": "R2",
                            "revision": "neilingding-island",
                        }
                    ]
                },
            )
            contract = root / "contract-2020.json"
            self._write_json(contract, {
                "schema": "ctamap.public-availability-contract.v1",
                "map": {"years": [2020]},
                "files": {"availableYears": [2020], "downloadsEnabled": True},
            })
            rc = byp.main([
                "--public-root", str(root), "--availability-contract", str(contract)
            ])
            self.assertEqual(rc, 0)
            page = (root / "years" / "2020" / "index.html").read_text(encoding="utf-8")
            text = _text_of(page)
            self.assertIn("CTAmap_2020_R2.gpkg", text)
            self.assertIn('href="/downloads/CTAmap_2020_R2.gpkg"', page)
            for token in (
                "内伶仃",
                "island",
                "neilingding-island",
                "NLD",
                "修正年份标注",
                "归属修正",
            ):
                self.assertNotIn(token, page)
                self.assertNotIn(token, text)


class Public2006AvailabilityTest(unittest.TestCase):
    """2006-only availability gate: conservative under 1999 contract, opens per contract flags."""

    @staticmethod
    def _public_data():
        return {
            "year": 2006, "sourceYear": 2006, "inherited": False,
            "display": {"province": 1, "prefecture": 1, "county": 1},
            "provinces": [{"code": "110000", "name": "北京市", "link": True,
                           "prefecture": 1, "county": 1}],
            "others": [], "downloads": [{"year": 2006, "name": "ctamap_2006_public.gpkg",
                                         "url": "/downloads/ctamap_2006_public.gpkg",
                                         "bytes": 2048, "version": "R1"}],
        }

    @staticmethod
    def _local_data():
        return {
            "year": 2006, "display": {"province": 1, "prefecture": 1, "county": 1},
            "native": {"province": 1, "prefecture": 1, "county": 1},
            "provinces": [{"code": "110000", "name": "北京市", "link": True,
                           "prefecture": 1, "county": 1}],
            "others": [], "snapshot": "2006-01-01", "edition": "R1", "quality": "research",
            "evidence_status": "verified", "basis": "", "notes": "",
            "annex_events": 0, "annex_verified": 0, "annex_pending": 0,
            "grade": None, "r2": None, "downloads": [], "sourceYear": 2006, "inherited": False,
        }

    @staticmethod
    def _contract(map_years, file_years, enabled):
        return {
            "schema": "ctamap.public-availability-contract.v1",
            "map": {"years": map_years},
            "files": {"availableYears": file_years, "downloadsEnabled": enabled},
        }

    def _pages(self, contract):
        public = byp.render_public_year_html(self._public_data(), [self._public_data()], contract)
        local = byp.render_year_html(self._local_data(), [self._local_data()], contract)
        return public, local

    def _assert_jiangyuan_preserved(self, page):
        self.assertEqual(page.count('id="jiangyuan-2006-update"'), 1)
        self.assertIn("/img/years/2006/annual-2006-jiangyuan-220625-timeline.png", page)
        self.assertIn("本次校正江源县批复日期；2006 年初仍为江源县；实施日待核。", page)
        self.assertIn("国函〔2006〕44号", page)

    def _assert_common_unavailable(self, page):
        for token in (
            "/atlas/?year=2006", "/download/?year=2006", "/api/download?year=2006",
            "在地图集中查看 2006 年", "前往 2006 年下载页", "下载 2006 年数据",
            "直接下载", "2006 年数据下载", "2006 年公开下载",
            "/downloads/ctamap_2006_public.gpkg",
        ):
            self.assertNotIn(token, page)
        # province filter link is also gated
        self.assertNotIn("/atlas/?year=2006&amp;province=110000", page)
        self.assertIn('href="/atlas/"', page)
        self.assertIn('href="/download/"', page)
        self.assertIn('data-map-available="false"', page)
        self.assertIn('data-files-available="false"', page)

    def test_1999_only_contract_keeps_2006_conservative_in_public_and_local(self):
        contract = self._contract([1999], [], False)
        public, local = self._pages(contract)
        for page in (public, local):
            self._assert_jiangyuan_preserved(page)
            self._assert_common_unavailable(page)
        self.assertNotIn("公开下载条目", public)
        self.assertNotIn("公开下载索引", public)
        self.assertNotIn('id="r2"', local)
        self.assertIn("本次校正江源县批复日期", local)

    def test_no_contract_is_also_conservative_for_2006(self):
        public, local = self._pages(None)
        for page in (public, local):
            self._assert_jiangyuan_preserved(page)
            self._assert_common_unavailable(page)

    def test_2006_map_only_contract_renders_map_but_not_download(self):
        contract = self._contract([2006], [], False)
        public, local = self._pages(contract)
        for page in (public, local):
            self._assert_jiangyuan_preserved(page)
            self.assertIn("/atlas/?year=2006", page)
            self.assertIn('data-map-available="true"', page)
            self.assertIn('data-files-available="false"', page)
            self.assertNotIn("/download/?year=2006", page)
            self.assertNotIn("/api/download?year=2006", page)
            self.assertNotIn("直接下载", page)
            self.assertIn('href="/download/"', page)

    def test_2006_files_only_contract_renders_download_but_not_map(self):
        contract = self._contract([1999], [2006], True)
        public, local = self._pages(contract)
        for page in (public, local):
            self._assert_jiangyuan_preserved(page)
            self.assertNotIn("/atlas/?year=2006", page)
            self.assertIn('data-map-available="false"', page)
            self.assertIn('data-files-available="true"', page)
            self.assertIn("/download/?year=2006", page)
            self.assertIn("/api/download?year=2006&amp;format=gpkg", page)
            self.assertIn("直接下载", page)
            self.assertIn('href="/atlas/"', page)

    def test_2006_open_contract_and_other_years_unchanged(self):
        contract = self._contract([2006], [2006], True)
        public, local = self._pages(contract)
        for page in (public, local):
            self._assert_jiangyuan_preserved(page)
            self.assertIn("/atlas/?year=2006", page)
            self.assertIn("/download/?year=2006", page)
            self.assertIn("/api/download?year=2006&amp;format=gpkg", page)
        # Generic 1999 page also follows the same contract helper (no special-case).
        contract_1999 = self._contract([1999, 2006], [1999, 2006], True)
        data1999 = self._local_data()
        data1999["year"] = 1999
        page1999 = byp.render_year_html(data1999, [data1999], contract_1999)
        self.assertIn("/atlas/?year=1999", page1999)
        self.assertIn("/download/?year=1999", page1999)
        self.assertIn('data-map-available="true"', page1999)
        self.assertIn('data-files-available="true"', page1999)
        pub1999 = self._public_data()
        pub1999["year"] = 1999
        page1999_public = byp.render_public_year_html(pub1999, [pub1999], contract_1999)
        self.assertIn("/atlas/?year=1999", page1999_public)
        self.assertIn("/download/?year=1999", page1999_public)
        self.assertIn('data-map-available="true"', page1999_public)
        self.assertIn('data-files-available="true"', page1999_public)
        # 1949 stays conservative under 1999-only contract.
        data1949 = dict(self._local_data(), year=1949,
                        native={"province": 0, "prefecture": 0, "county": 0})
        page1949 = byp.render_year_html(data1949, [data1949], self._contract([1999], [], False))
        self.assertNotIn("/atlas/?year=1949", page1949)
        self.assertNotIn("/download/?year=1949", page1949)
        self.assertIn("fig-1949-partition-timeline.png", page1949)



class PublicGenericAvailabilityTest(unittest.TestCase):
    """All public years use the shared availability contract; local no-contract stays full."""

    @staticmethod
    def _public_data(year=1950):
        return {
            "year": year, "sourceYear": year, "inherited": False,
            "display": {"province": 1, "prefecture": 1, "county": 1},
            "provinces": [{"code": "110000", "name": "北京市", "link": True,
                           "prefecture": 1, "county": 1}],
            "others": [],
            "downloads": [{"year": year, "name": f"ctamap_{year}_public.gpkg",
                           "url": f"/downloads/ctamap_{year}_public.gpkg",
                           "bytes": 2048, "version": "R1"}],
        }

    @staticmethod
    def _local_data(year=1950):
        return {
            "year": year, "display": {"province": 1, "prefecture": 1, "county": 1},
            "native": {"province": 1, "prefecture": 1, "county": 1},
            "provinces": [{"code": "110000", "name": "北京市", "link": True,
                           "prefecture": 1, "county": 1}],
            "others": [], "snapshot": f"{year}-01-01", "edition": "R1", "quality": "research",
            "evidence_status": "verified", "basis": "", "notes": "",
            "annex_events": 0, "annex_verified": 0, "annex_pending": 0,
            "grade": None, "r2": None, "downloads": [], "sourceYear": year, "inherited": False,
        }

    @staticmethod
    def _contract(map_years, file_years, enabled=True):
        return {
            "schema": "ctamap.public-availability-contract.v1",
            "map": {"years": map_years},
            "files": {"availableYears": file_years, "downloadsEnabled": enabled},
        }

    def _pair(self, year, contract):
        pub = byp.render_public_year_html(self._public_data(year), [self._public_data(year)], contract)
        local = byp.render_year_html(self._local_data(year), [self._local_data(year)], contract)
        return pub, local

    def test_real_1999_only_contract_opens_1999_and_gates_1950(self):
        contract = self._contract([1999], [1999], True)
        pub1999, local1999 = self._pair(1999, contract)
        for page in (pub1999, local1999):
            self.assertIn("/atlas/?year=1999", page)
            self.assertIn("/download/?year=1999", page)
            self.assertIn('data-map-available="true"', page)
            self.assertIn('data-files-available="true"', page)
        pub1950, local1950 = self._pair(1950, contract)
        for page in (pub1950, local1950):
            for token in ("/atlas/?year=1950", "/download/?year=1950",
                          "/api/download?year=1950", "/atlas/?year=1950&amp;province=110000"):
                self.assertNotIn(token, page)
            self.assertIn('href="/atlas/"', page)
            self.assertIn('href="/download/"', page)
            self.assertIn('data-map-available="false"', page)
            self.assertIn('data-files-available="false"', page)
            self.assertIn('data-contract-present="true"', page)
            self.assertIn('id="provinces"', page)
        self.assertIn('id="public-note"', pub1950)
        for section in ('id="version"', 'id="grades"', 'id="r2"'):
            self.assertIn(section, local1950)

    def test_public_without_trusted_contract_only_keeps_hubs(self):
        for contract in (None, {}, {"map": {"years": [1950]},
                                     "files": {"availableYears": [1950], "downloadsEnabled": True}}):
            pub, _ = self._pair(1950, contract)
            for token in ("/atlas/?year=1950", "/download/?year=1950",
                          "/api/download?year=1950", "ctamap_1950_public.gpkg",
                          "/atlas/?year=1950&amp;province=110000"):
                self.assertNotIn(token, pub)
            self.assertIn('href="/atlas/"', pub)
            self.assertIn('href="/download/"', pub)
            self.assertIn('data-contract-present="false"', pub)
            self.assertIn('data-map-available="false"', pub)
            self.assertIn('data-files-available="false"', pub)

    def test_local_without_contract_preserves_full_direct_availability(self):
        local = byp.render_year_html(self._local_data(1950), [self._local_data(1950)], None)
        self.assertIn("/atlas/?year=1950", local)
        self.assertIn("/download/?year=1950", local)
        self.assertIn("/api/download?year=1950&amp;format=gpkg", local)
        self.assertNotIn('id="public-availability"', local)
        for section in ('id="version"', 'id="grades"', 'id="r2"', 'id="provinces"'):
            self.assertIn(section, local)

    def test_map_only_and_files_only_for_1950(self):
        map_only = self._contract([1950], [], False)
        pub_map, local_map = self._pair(1950, map_only)
        for page in (pub_map, local_map):
            self.assertIn("/atlas/?year=1950", page)
            self.assertNotIn("/download/?year=1950", page)
            self.assertNotIn("/api/download?year=1950", page)
            self.assertIn('data-map-available="true"', page)
            self.assertIn('data-files-available="false"', page)
            self.assertIn('href="/download/"', page)
            self.assertIn('id="provinces"', page)
        self.assertIn('id="public-note"', pub_map)
        for section in ('id="version"', 'id="grades"', 'id="r2"'):
            self.assertIn(section, local_map)
        self.assertNotIn('id="downloads"', pub_map)
        self.assertNotIn('class="annual-downloads"', local_map)
        files_only = self._contract([1999], [1950], True)
        pub_files, local_files = self._pair(1950, files_only)
        for page in (pub_files, local_files):
            self.assertNotIn("/atlas/?year=1950", page)
            self.assertIn('href="/atlas/"', page)
            self.assertIn("/download/?year=1950", page)
            self.assertIn("/api/download?year=1950&amp;format=gpkg", page)
            self.assertIn('data-map-available="false"', page)
            self.assertIn('data-files-available="true"', page)
            self.assertIn('id="provinces"', page)
        self.assertIn('id="downloads"', pub_files)
        self.assertIn('class="annual-downloads"', local_files)



class PublicProductWordingTest(unittest.TestCase):
    """公开年度页的当前产品称谓统一为团队修订公开版，不再自称公开简化版。"""

    @staticmethod
    def _public_data(year):
        return {
            "year": year, "sourceYear": year, "inherited": False,
            "display": {"province": 1, "prefecture": 1, "county": 1},
            "provinces": [{"code": "110000", "name": "北京市", "link": True,
                           "prefecture": 1, "county": 1}],
            "others": [],
            "downloads": [{"year": year, "name": f"ctamap_{year}_public.gpkg",
                           "url": f"/downloads/ctamap_{year}_public.gpkg",
                           "bytes": 2048, "version": "R1"}],
        }

    def test_public_pages_use_unified_product_label_in_metadata_and_body(self):
        years = (1950, 2006, 2010)
        all_data = [self._public_data(year) for year in years]
        contract = {
            "schema": "ctamap.public-availability-contract.v1",
            "map": {"years": list(years)},
            "files": {"availableYears": list(years), "downloadsEnabled": True},
        }
        for year in years:
            page = byp.render_public_year_html(
                self._public_data(year), all_data, contract
            )
            for old in ("公开简化版", "公开简化页", "简化版", "简化页", "公开简化"):
                self.assertNotIn(old, page)
            title = re.search(r"<title>(.*?)</title>", page, re.S).group(1)
            desc = re.search(r'<meta name="description" content="(.*?)">', page, re.S).group(1)
            h1 = re.search(r"<h1>(.*?)</h1>", page, re.S).group(1)
            ld = json.loads(
                re.search(r'<script type="application/ld\+json">(.*?)</script>', page, re.S).group(1)
            )
            for text in (title, desc, h1, ld["name"], ld["description"]):
                self.assertIn("团队修订公开版", text)
                self.assertNotIn("公开简化", text)
            self.assertIn("CTAmap 团队修订公开版（1949–2026）", page)
            self.assertIn(f"{year} 年团队修订公开版页面", page)
            self.assertIn("团队修订公开版 · 研究参考", page)
            self.assertIn("公开目录说明", _text_of(page))

    def test_public_1949_special_copy_has_no_obsolete_product_label(self):
        data = self._public_data(1949)
        page = byp.render_public_year_html(data, [data], None)
        self.assertIn("分区名义快照·参考级", page)
        for old in ("公开简化版", "公开简化页", "简化版", "简化页", "公开简化"):
            self.assertNotIn(old, page)


class NativeStatsPublicTest(unittest.TestCase):
    """Native records_total/catalogueOnly/scope breakdown replaces legacy catalog counts."""

    PINS = {
        "manifest": "1" * 64,
        "root_index": "2" * 64,
        "registry": "3" * 64,
    }

    @staticmethod
    def _level(total, co, scope000, scopes):
        return (
            {
                "records_total": total,
                "catalogue_only_ids": co,
                "scopes_with_catalogue_only": sum(1 for v in scopes.values() if v["catalogue_only_ids"]),
                "scope_000000_records": scope000,
                "records_excluding_000000": total - scope000,
                "old_simplified_catalog_equivalent": total - scope000 - co,
            },
            scopes,
        )

    def _make_artifact(self, root: Path) -> tuple[Path, str, dict]:
        stats = {}
        scope_counts = {}
        pins = {}
        for year in YEARS:
            prov, pc = self._level(0, 0, 0, {"110000": {"features": 0, "catalogue_only_ids": 0}})
            pref, rc = self._level(0, 0, 0, {"000000": {"features": 0, "catalogue_only_ids": 0}})
            county, cc = self._level(0, 0, 0, {"000000": {"features": 0, "catalogue_only_ids": 0}})
            if year == 1949:
                prov, pc = self._level(2, 0, 0, {"110000": {"features": 1, "catalogue_only_ids": 0}, "130000": {"features": 1, "catalogue_only_ids": 0}})
                pref, rc = self._level(10, 0, 1, {"000000": {"features": 1, "catalogue_only_ids": 0}, "110000": {"features": 1, "catalogue_only_ids": 0}, "130000": {"features": 8, "catalogue_only_ids": 0}})
                county, cc = self._level(135, 6, 1, {"000000": {"features": 1, "catalogue_only_ids": 0}, "110000": {"features": 9, "catalogue_only_ids": 3}, "130000": {"features": 125, "catalogue_only_ids": 3}})
            elif year == 1950:
                prov, pc = self._level(2, 0, 0, {"110000": {"features": 1, "catalogue_only_ids": 0}, "130000": {"features": 1, "catalogue_only_ids": 0}})
                pref, rc = self._level(10, 0, 1, {"000000": {"features": 1, "catalogue_only_ids": 0}, "110000": {"features": 1, "catalogue_only_ids": 0}, "130000": {"features": 8, "catalogue_only_ids": 0}})
                county, cc = self._level(131, 1, 1, {"000000": {"features": 1, "catalogue_only_ids": 0}, "110000": {"features": 9, "catalogue_only_ids": 0}, "130000": {"features": 121, "catalogue_only_ids": 1}})
            stats[str(year)] = {
                "year": year, "precision": "native", "simplified": False,
                "levels": {"province": prov, "prefecture": pref, "county": county},
            }
            scope_counts[str(year)] = {"province": pc, "prefecture": rc, "county": cc}
            pins[str(year)] = {"bytes": 1, "sha256": "a" * 64}
        digest = hashlib.sha256(json.dumps(stats, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
        artifact = {
            "schema": "ctamap.year_page.native_stats_artifact.v1",
            "created_local": "2026-12-20",
            "precision": "native", "simplified": False, "scope": "full-national",
            "years_checked": 78, "first_year": 1949, "last_year": 2026,
            "native_root": {
                "full_root_manifest_sha256": self.PINS["manifest"],
                "root_index_sha256": self.PINS["root_index"],
                "full_scope_registry_sha256": self.PINS["registry"],
                "years_checked": 78,
            },
            "stats_digest_sha256": digest,
            "per_year_index_pins": pins,
            "stats": stats,
            "scope_counts": scope_counts,
        }
        path = root / "native-stats-fixture.json"
        raw = (json.dumps(artifact, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        path.write_bytes(raw)
        return path, hashlib.sha256(raw).hexdigest(), artifact

    def _env(self, artifact_path: Path, artifact_sha: str):
        return {
            "CTAMAP_NATIVE_STATS_ARTIFACT": str(artifact_path),
            "CTAMAP_NATIVE_STATS_ARTIFACT_SHA256": artifact_sha,
            "CTAMAP_NATIVE_MANIFEST_SHA256": self.PINS["manifest"],
            "CTAMAP_NATIVE_ROOT_INDEX_SHA256": self.PINS["root_index"],
            "CTAMAP_NATIVE_REGISTRY_SHA256": self.PINS["registry"],
        }

    def test_native_stats_public_counts_scope_breakdown_and_historical_note(self):
        with tempfile.TemporaryDirectory(prefix="ctamap_native_stats_") as tmp:
            root = Path(tmp)
            YearPagesTest._make_public_fixture(YearPagesTest(), root)
            artifact_path, artifact_sha, _ = self._make_artifact(root)
            env = self._env(artifact_path, artifact_sha)
            with mock.patch.dict(os.environ, env, clear=False):
                all_data = byp.collect_public_data(root)
                by = {int(x["year"]): x for x in all_data}
                contract = {
                    "schema": "ctamap.public-availability-contract.v1",
                    "map": {"years": [1999]}, "files": {"availableYears": [1999], "downloadsEnabled": True},
                }
                p1949 = byp.render_public_year_html(by[1949], all_data, contract)
                p1950 = byp.render_public_year_html(by[1950], all_data, contract)
            self.assertIn("id=\"stat-province\" data-count=\"2\"", p1949)
            self.assertIn("id=\"stat-prefecture\" data-count=\"10\"", p1949)
            self.assertIn("id=\"stat-county\" data-count=\"135\"", p1949)
            self.assertIn('data-count="135" data-catalogue-only="6" data-stats-source="native-index"', p1949)
            self.assertIn("其中仅名录（catalogueOnly）6 条", p1949)
            self.assertIn("原生原始精度索引 records_total", p1949)
            self.assertIn("旧公开目录统计为历史统计口径", p1949)
            self.assertIn("县级 135", p1949)
            self.assertIn("地级 10", p1949)
            self.assertIn("省级 2", p1949)
            self.assertNotIn("公开目录省级", p1949)
            self.assertIn("data-contract-present=\"true\"", p1949)
            self.assertNotIn("/atlas/?year=1949", p1949)
            self.assertNotIn("/download/?year=1949", p1949)
            # scope 000000 appears in others, 1949 county row uses native 125 not catalog 120
            self.assertIn("<code>000000</code>：地级 1 条、县级 1 条", p1949)
            self.assertIn("河北省</span><code>130000</code></span><span class=\"prov-count\">地级 <b>8</b></span><span class=\"prov-count\">县级 <b>125</b>", p1949)
            # 1950 native county 131 differs from old catalog 130
            self.assertIn("县级 131", p1950)
            self.assertIn('data-count="131" data-catalogue-only="1" data-stats-source="native-index"', p1950)
            # H1 remains the product title, metadata/JSON-LD use native counts
            self.assertIn("<h1>1950 年中国省市县行政区划数据（团队修订公开版）</h1>", p1950)
            ld = json.loads(re.search(r'<script type="application/ld\+json">(.*?)</script>', p1950, re.S).group(1))
            self.assertIn("原生原始精度索引记录", ld["description"])
            self.assertIn("县级 131", ld["description"])

    def test_native_stats_independent_of_map_files_contract(self):
        with tempfile.TemporaryDirectory(prefix="ctamap_native_contract_") as tmp:
            root = Path(tmp)
            YearPagesTest._make_public_fixture(YearPagesTest(), root)
            artifact_path, artifact_sha, _ = self._make_artifact(root)
            env = self._env(artifact_path, artifact_sha)
            c_none = {"schema": "ctamap.public-availability-contract.v1",
                      "map": {"years": []}, "files": {"availableYears": [], "downloadsEnabled": False}}
            c_1999 = {"schema": "ctamap.public-availability-contract.v1",
                      "map": {"years": [1999]}, "files": {"availableYears": [1999], "downloadsEnabled": True}}
            with mock.patch.dict(os.environ, env, clear=False):
                all_data = byp.collect_public_data(root)
                by = {int(x["year"]): x for x in all_data}
                pages = [byp.render_public_year_html(by[1950], all_data, c) for c in (None, c_none, c_1999)]
            for page in pages:
                self.assertIn("id=\"stat-county\" data-count=\"131\"", page)
                self.assertIn("县级 131", page)
                self.assertIn("原生原始精度索引 records_total", page)
            self.assertNotIn('data-contract-present="true"', pages[0])
            self.assertIn('data-contract-present="true"', pages[2])

    def test_native_stats_wrong_pin_or_incomplete_config_fails_before_output(self):
        with tempfile.TemporaryDirectory(prefix="ctamap_native_wrongpin_") as tmp:
            root = Path(tmp)
            YearPagesTest._make_public_fixture(YearPagesTest(), root)
            artifact_path, artifact_sha, _ = self._make_artifact(root)
            base_env = self._env(artifact_path, artifact_sha)
            # Partial env must fail closed.
            for partial in (
                {"CTAMAP_NATIVE_STATS_ARTIFACT": str(artifact_path)},
                {"CTAMAP_NATIVE_STATS_ARTIFACT": "", "CTAMAP_NATIVE_STATS_ARTIFACT_SHA256": artifact_sha},
                {**base_env, "CTAMAP_NATIVE_STATS_ARTIFACT_SHA256": "0" * 64},
                {**base_env, "CTAMAP_NATIVE_MANIFEST_SHA256": "0" * 64},
                {**base_env, "CTAMAP_NATIVE_ROOT_INDEX_SHA256": "0" * 64},
                {**base_env, "CTAMAP_NATIVE_REGISTRY_SHA256": "0" * 64},
                {k: v for k, v in base_env.items() if k != "CTAMAP_NATIVE_REGISTRY_SHA256"},
            ):
                with mock.patch.dict(os.environ, partial, clear=True):
                    with self.assertRaises(RuntimeError):
                        byp.load_native_stats_from_env()
            # Builder CLI wrong pin leaves no output dir.
            env = {**base_env, "CTAMAP_NATIVE_STATS_ARTIFACT_SHA256": "0" * 64}
            with mock.patch.dict(os.environ, env, clear=False):
                rc = 0
                try:
                    with self.assertRaises(RuntimeError):
                        byp.main(["--public-root", str(root), "--dist", str(root / "dist-bad")])
                except AssertionError:
                    raise
            self.assertFalse((root / "dist-bad").exists())
            # Incomplete years artifact rejected.
            bad_art = json.loads(artifact_path.read_text(encoding="utf-8"))
            del bad_art["stats"]["1950"]
            bad_path = root / "bad-artifact.json"
            raw = (json.dumps(bad_art, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
            bad_path.write_bytes(raw)
            with mock.patch.dict(os.environ, {**self._env(bad_path, hashlib.sha256(raw).hexdigest())}, clear=False):
                with self.assertRaises(RuntimeError):
                    byp.collect_public_data(root)


class NativeProvinceNameLookupRegressionTest(unittest.TestCase):
    """Same-year province names win; never borrow other years/levels; missing name shows code only."""

    def test_same_year_province_name_and_missing_name_code_only(self):
        entry = {
            "levels": {
                "province": [
                    {"code": "650000", "name": "新疆维吾尔自治区", "count": 1},
                    {"code": "110000", "name": "北京市", "count": 1},
                ],
                "prefecture": [
                    {"code": "650000", "name": "乌鲁木齐市", "count": 5},
                    {"code": "110000", "name": "北京市", "count": 1},
                    {"code": "710000", "name": "外层级名称不可借", "count": 0},
                ],
                "county": [
                    {"code": "650000", "name": "新疆省旧名不可借", "count": 10},
                    {"code": "110000", "name": "北京市", "count": 2},
                    {"code": "710000", "name": "外层级名称不可借", "count": 0},
                ],
            }
        }
        ystats = {"levels": {
            "prefecture": {"records_total": 6},
            "county": {"records_total": 12},
        }}
        yscopes = {
            "province": {
                "650000": {"features": 1, "catalogue_only_ids": 0},
                "110000": {"features": 1, "catalogue_only_ids": 0},
                "710000": {"features": 1, "catalogue_only_ids": 0},
            },
            "prefecture": {
                "650000": {"features": 5, "catalogue_only_ids": 0},
                "110000": {"features": 1, "catalogue_only_ids": 0},
                "710000": {"features": 0, "catalogue_only_ids": 0},
            },
            "county": {
                "650000": {"features": 10, "catalogue_only_ids": 0},
                "110000": {"features": 2, "catalogue_only_ids": 0},
                "710000": {"features": 0, "catalogue_only_ids": 0},
            },
        }
        provinces, others = byp.build_native_province_directory(entry, ystats, yscopes)
        by_code = {x["code"]: x for x in provinces}
        self.assertEqual(by_code["650000"]["name"], "新疆维吾尔自治区")
        self.assertEqual(by_code["110000"]["name"], "北京市")
        self.assertEqual(by_code["710000"]["name"], "")
        page = byp._render_province_section({
            "year": 1999, "province": provinces, "others": others,
            "provinces": provinces, "native_stats": {"levels": {}},
        }, map_available=False)
        self.assertIn("新疆维吾尔自治区", page)
        self.assertNotIn("新疆省旧名不可借", page)
        self.assertNotIn("乌鲁木齐市", page)
        self.assertNotIn("外层级名称不可借", page)
        self.assertIn('<span class="prov-name"><code>710000</code></span>', page)
        self.assertEqual(page.count("710000</code></span>"), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
