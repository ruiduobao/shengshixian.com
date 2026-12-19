#!/usr/bin/env python3
"""卫星底图（SatelliteTiles.vue / TopologyCanvas.vue 卫星控件）桌面+手机浏览器联调测试。

    python -B qa/e2e/satellite_browser.py [--port 8912 | --base-url http://127.0.0.1:8912]
                                          [--dist <built-directory>] [--live-tiles]
                                          [--headed] [--slow-mo N] [--no-sandbox] [--keep-temp]

覆盖范围（桌面 1440x900 与手机 390x844 两套上下文）：
  1. 底图开关：has-satellite 类、瓦片挂载/卸载；编辑页默认卫星图源为
     esri-world-imagery（Esri World Imagery，直接 XYZ，不受其他图源影响），
     Google（mt1 lyrs=s）与高德（webst01 style=6）作为直接 XYZ 图源可切换。
  2. 图源归属：Esri 完整归属标记、Google/高德/EOX/NASA 归属随切换更新。
  3. 图源切换：Esri/Google/高德、EOX 2024/2018、NASA Terra/Aqua（固定日期 2024-07-01），
     切换后瓦片请求按新图层发出，失败提示随之清除。
  4. 瓦片加载与失败：--live-tiles 时放行 Esri/EOX/NASA 真实瓦片并用 Pillow 校验
     “非纯黑/非纯白/非纯灰”（旧版默认日期黑图不会被误判）；离线模式则本地伪造 PNG，
     并可注入 404 验证 role=status 失败提示与恢复。
  5. 缩放（按钮/滚轮/手机双指捏合）：transform 变化、瓦片层级随缩放升降且不超过
     图源 maxZoom（Esri 19 / Google 19 / 高德 18 / EOX 14 / NASA 9），瓦片经纬度范围
     落在广东一带。
  6. 原位不导航：卫星面板无 layerdownload 外链；连续切换/操作不改变编辑页 URL、
     不新开页面，视野/选中要素/草稿/原始 WGS84 要素路径保持不变。
  7. 编辑不丢操作：开关/图源/透明度/缩放前后，已产生的顶点移动、加点操作计数
     （保存 · N）与要素路径 d 完全不变；Ctrl+Z / Ctrl+Y 完整恢复。
  8. 透明度（不透明度）滑杆：驱动 g.satellite-tiles opacity 与文案同步；0% 卸载瓦片。
  9. 无行政层数据场景：模拟 /api 503 时仍可按默认中国视野开关/切换三家 XYZ 图源出图，
     不伪造要素、不修改选中/几何、失败仍在面板内提示。
  10. 保存表单：编辑后“依据/修改理由”可填写、提交按钮可用（只填写，不提交，
     不写任何协作库）。

安全模型（与 qa/e2e/topology_browser.py 一致）：
  * 默认由 harness 在 127.0.0.1 空闲端口（--port 可指定）启动一次性服务，提案库指向
    qa/.run 下一次性 sqlite；也可 --base-url 复用已运行的隔离本地服务（需环境变量
    CTAMAP_REVIEW_TOKEN，永不打印）。本测试只发 GET 读接口，不提交提案、不写业务库。
  * 浏览器上下文默认禁止一切外网请求（install_network_guard）；瓦片请求由本地路由
    拦截（后注册优先）。仅当显式传入 --live-tiles 时，Esri
    （server.arcgisonline.com）、EOX（tiles.maps.eox.at）与 NASA
    （gibs.earthdata.nasa.gov）影像域名由测试侧 Python 拉取并回填，其余外网域名仍被
    阻断并记录。
  * 临时文件（浏览器 profile、Python tempdir、Pillow 校验均在内存）全部限制在 D 盘
    qa/.run 下；截图写入 runtime/screenshots/。
退出码：0=全部通过，1=断言失败，2=环境/组件未就绪（BLOCKED）。
"""
from __future__ import annotations

import argparse
import io
import math
import os
import re
import struct
import sys
import tempfile
import time
import zlib
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import harness  # noqa: E402
from harness import (  # noqa: E402
    HarnessError,
    IsolatedSite,
    PageLog,
    attach_monitors,
    install_network_guard,
    screenshot,
)
from playwright.sync_api import sync_playwright  # noqa: E402

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

YEAR, PROVINCE, LEVEL = 2026, "440000", "county"
SCOPE = urlencode({"year": YEAR, "level": LEVEL, "province": PROVINCE})
CANVAS = '[data-testid="topology-canvas"]'
SATELLITE_GROUP = '[role="group"][aria-label="卫星影像"]'
SOURCE_SELECT = 'select[aria-label="卫星图源"]'
OPACITY_SLIDER = 'input[aria-label="卫星影像不透明度"]'
DEFAULT_SOURCE = "esri-world-imagery"
ESRI_ATTRIBUTION = "Source: Esri, Vantor, Earthstar Geographics, and the GIS User Community"
ATTRIBUTIONS = {
    "esri-world-imagery": ESRI_ATTRIBUTION,
    "google-satellite": "Imagery © Google",
    "amap-satellite": "© 高德地图（AMap）",
    "eox-s2cloudless-2024": "EOxCloudless",
    "eox-s2cloudless-2018": "EOxCloudless",
    "nasa-modis-terra": "NASA Global Imagery Browse Services",
    "nasa-modis-aqua": "NASA Global Imagery Browse Services",
}
TILE_HOST_PATTERNS = (
    "**/server.arcgisonline.com/**",
    "**/mt1.google.com/**",
    "**/webst01.is.autonavi.com/**",
    "**/gibs.earthdata.nasa.gov/**",
    "**/tiles.maps.eox.at/**",
)
ESRI_RE = re.compile(r"/ArcGIS/rest/services/World_Imagery/MapServer/tile/(\d+)/(\d+)/(\d+)$")
NASA_RE = re.compile(
    r"/wmts/epsg3857/best/([A-Za-z_]+)/default/(?:default|\d{4}-\d{2}-\d{2})"
    r"/GoogleMapsCompatible_Level9/(\d+)/(\d+)/(\d+)\.jpg$"
)
EOX_RE = re.compile(r"/wmts/1\.0\.0/(s2cloudless-\d{4})_3857/default/g/(\d+)/(\d+)/(\d+)\.jpg$")
SOURCES = {
    "esri-world-imagery": {"provider": "esri", "layer": "World_Imagery", "max_zoom": 19},
    "google-satellite": {"provider": "google", "layer": "lyrs=s", "max_zoom": 19},
    "amap-satellite": {"provider": "amap", "layer": "style=6", "max_zoom": 18},
    "eox-s2cloudless-2024": {"provider": "eox", "layer": "s2cloudless-2024", "max_zoom": 14},
    "eox-s2cloudless-2018": {"provider": "eox", "layer": "s2cloudless-2018", "max_zoom": 14},
    "nasa-modis-terra": {"provider": "nasa", "layer": "MODIS_Terra_CorrectedReflectance_TrueColor", "max_zoom": 9},
    "nasa-modis-aqua": {"provider": "nasa", "layer": "MODIS_Aqua_CorrectedReflectance_TrueColor", "max_zoom": 9},
}
ERROR_TEXT = "部分卫星影像加载失败"
GD_BOX = (112.0, 20.0, 118.5, 26.0)  # lon0, lat0, lon1, lat1（宽松的广东范围）
# 视口比行政区边界更宽（fitAll 留白 + 比例失配），瓦片覆盖按视口级范围校验。
VIEW_BOX = (104.0, 15.0, 124.0, 30.0)
# 无行政层数据时编辑画布默认中国视野，瓦片覆盖应按该范围校验。
CHINA_VIEW_BOX = (50.0, 0.0, 170.0, 75.0)
TILE_HOSTS = (
    "server.arcgisonline.com",
    "mt1.google.com",
    "webst01.is.autonavi.com",
    "gibs.earthdata.nasa.gov",
    "tiles.maps.eox.at",
)
CURRENT_PAGE = [None]
WARNINGS = []


class Blocked(Exception):
    pass


def warn(message):
    WARNINGS.append(message)
    print(f"WARN {message}", flush=True)


def require(condition, message):
    if not condition:
        raise AssertionError(message)
    print("PASS", message, flush=True)


def merc_y_to_lat(t):
    return math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * t))))


def parse_tile_url(url):
    parts = urlsplit(url)
    path = parts.path
    query = parse_qs(parts.query)
    match = ESRI_RE.search(path)
    if match:
        z, y, x = match.groups()
        return {"provider": "esri", "layer": "World_Imagery", "z": int(z), "x": int(x), "y": int(y)}
    if parts.hostname == "mt1.google.com" and path.startswith("/vt"):
        params = query or parse_qs(path[3:].lstrip("/"))
        try:
            z = int(params["z"][0]); x = int(params["x"][0]); y = int(params["y"][0])
            lyrs = params.get("lyrs", ["s"])[0]
        except (KeyError, ValueError):
            return None
        return {"provider": "google", "layer": f"lyrs={lyrs}", "z": z, "x": x, "y": y}
    if parts.hostname == "webst01.is.autonavi.com" and path.startswith("/appmaptile"):
        try:
            z = int(query["z"][0]); x = int(query["x"][0]); y = int(query["y"][0])
            style = query.get("style", ["6"])[0]
        except (KeyError, ValueError):
            return None
        return {"provider": "amap", "layer": f"style={style}", "z": z, "x": x, "y": y}
    match = NASA_RE.search(path)
    if match:
        layer, z, y, x = match.groups()
        return {"provider": "nasa", "layer": layer, "z": int(z), "x": int(x), "y": int(y)}
    match = EOX_RE.search(path)
    if match:
        layer, z, y, x = match.groups()
        return {"provider": "eox", "layer": layer, "z": int(z), "x": int(x), "y": int(y)}
    return None


def tile_png(rgb):
    """本地生成纯色 256x256 PNG（stdlib），用于离线伪造瓦片。"""
    width = height = 256
    row = b"\x00" + bytes(rgb) * width
    raw = row * height

    def chunk(tag, data):
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
            + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))


def imagery_stats(body):
    """Pillow 解码瓦片：返回 (mean_luma, std_luma)。非纯黑/白/灰判定用。"""
    from PIL import Image, ImageStat

    image = Image.open(io.BytesIO(body)).convert("L").resize((64, 64))
    stat = ImageStat.Stat(image)
    return stat.mean[0], stat.stddev[0]


def live_fetch(url, origin, timeout=20.0, attempts=6):
    """Python 侧拉取真实瓦片（走系统代理环境变量；driver 直连在本网络不可用）。

    本机到影像服务器的 TLS 握手间歇性被重置（SSL UNEXPECTED_EOF），故对传输类错误
    指数退避重试；HTTP 4xx/5xx 属服务响应，不重试、如实返回。
    """
    import random
    import time as _time
    import urllib.error
    import urllib.request

    headers = {
        "User-Agent": "Mozilla/5.0",
        "Referer": origin + "/",
        "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
    }
    last_error = None
    for attempt in range(attempts):
        try:
            request = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return (response.status,
                        response.headers.get("Content-Type", "image/jpeg"),
                        response.read())
        except urllib.error.HTTPError as exc:
            return exc.code, exc.headers.get("Content-Type", "text/plain"), exc.read()
        except Exception as exc:  # 传输层错误：退避后重试
            last_error = exc
            _time.sleep(min(3.0, 0.3 * (2 ** attempt)) + random.random() * 0.2)
    raise last_error


class TileStub:
    """接管卫星瓦片请求：后注册路由优先于隔离守卫，除显式放行的影像域名外不出网。

    mode: 'ok' -> 200 本地 PNG；'fail' -> 404（触发 tile-error）；
          'live' -> route.fetch 放行 EOX/NASA 真实瓦片并留存样本供 Pillow 校验。
    """

    def __init__(self):
        self.requests = []
        self.samples = []
        self.resolved = 0  # 已完成 fetch/伪造的瓦片数（live 模式下用于等待在途请求）
        self.mode = "ok"

    def install(self, context):
        for pattern in TILE_HOST_PATTERNS:
            context.route(pattern, self._handle)

    def _handle(self, route):
        url = route.request.url
        info = parse_tile_url(url)
        if info is None:
            route.fulfill(status=404, body=b"not-a-tile")
            return
        self.requests.append({**info, "url": url})
        if self.mode == "fail":
            self.resolved += 1
            route.fulfill(status=404, content_type="text/plain", body="stubbed tile failure")
            return
        if self.mode == "live":
            try:
                origin = f"{urlsplit(url).scheme}://{urlsplit(url).netloc}"
                status, content_type, body = live_fetch(url, origin)
                self.resolved += 1
                if len(self.samples) < 64 and status == 200:
                    self.samples.append({**info, "status": status, "body": body})
                route.fulfill(status=status, content_type=content_type, body=body)
            except Exception as exc:  # 网络/超时：如实转为 504，由页面显示失败提示
                self.resolved += 1
                self.samples.append({**info, "status": 0, "body": b"", "error": str(exc)[:120]})
                route.fulfill(status=504, content_type="text/plain", body="live fetch failed")
            return
        self.resolved += 1
        rgb = ((info["x"] * 53) % 256, (info["y"] * 89) % 256, (info["z"] * 37 + 60) % 256)
        route.fulfill(status=200, content_type="image/png", body=tile_png(rgb))

    def clear(self):
        self.requests.clear()
        self.samples.clear()
        self.resolved = 0


def context_page(browser, site, stub, mobile=False):
    options = {
        "viewport": {"width": 390, "height": 844} if mobile else {"width": 1440, "height": 900},
        "locale": "zh-CN",
        "is_mobile": mobile,
        "has_touch": mobile,
    }
    context = browser.new_context(**options)
    log = PageLog()
    install_network_guard(context, site.base_url, log)
    stub.install(context)  # 必须在守卫之后注册，瓦片路由才优先接管
    page = context.new_page()
    attach_monitors(page, log)
    CURRENT_PAGE[0] = page
    return context, page, log


# ---------------------------------------------------------------------------
# 页面辅助
# ---------------------------------------------------------------------------


def open_editor(page, site):
    response = page.goto(site.base_url + "/edit/?" + SCOPE, wait_until="domcontentloaded")
    require(response is not None and response.ok, "打开 /edit/")
    page.get_by_test_id("topology-canvas").wait_for(state="visible", timeout=30000)
    # 卫星控件随 TopologyCanvas 一起渲染，与图层数据无关，可先检查以便组件未就绪时快速 BLOCKED。
    if page.locator(SATELLITE_GROUP).count() == 0:
        raise Blocked("编辑画布没有卫星影像控件：当前构建未包含 TopologyCanvas/SatelliteTiles 卫星部分，请先重建后联调")
    page.locator(f"{CANVAS} [data-feature-id]").first.wait_for(timeout=90000)
    require(page.get_by_role("region", name="边界地图").is_visible(), "进入即见边界地图")
    require(page.get_by_role("group", name="地图工具").is_visible(), "地图工具可见")


def tile_canvases(page):
    return page.locator(f"{CANVAS} g.satellite-tiles canvas")


def tile_opacity(page):
    return page.evaluate(
        """() => { const g = document.querySelector('[data-testid="topology-canvas"] g.satellite-tiles');
                   return g ? Number(g.getAttribute('opacity')) : null; }"""
    )


def has_satellite_class(page):
    return page.evaluate(
        """() => document.querySelector('[data-testid="topology-canvas"]')?.classList.contains('has-satellite') || false"""
    )


def canvas_transform(page):
    return page.evaluate(
        """() => document.querySelector('[data-testid="topology-canvas"] > g')?.getAttribute('transform') || ''"""
    )


def save_text(page):
    return "".join(page.locator("button.save-button").inner_text().split())


def wait_save(page, expected, timeout=15000):
    page.wait_for_function(
        """n => { const b = document.querySelector('button.save-button');
                  return b && b.textContent.replace(/\\s+/g, '') === n; }""",
        arg=expected,
        timeout=timeout,
    )


def feature_paths(page):
    return page.evaluate(
        """() => { const out = {};
           for (const el of document.querySelectorAll('[data-testid="topology-canvas"] [data-feature-id]'))
             out[el.dataset.featureId] = el.getAttribute('d');
           return out; }"""
    )


def error_status(page):
    return page.locator(f'{SATELLITE_GROUP} small[role="status"]')


def wait_tiles(page, stub, min_canvases=1, timeout=45.0):
    deadline = time.monotonic() + timeout
    last = (0, 0)
    while time.monotonic() < deadline:
        canvases = tile_canvases(page).count()
        last = (canvases, len(stub.requests))
        if canvases >= min_canvases and len(stub.requests) >= 1:
            # 等待在途瓦片请求落定（sync Playwright 在页面调用间才处理路由回调）。
            while stub.resolved < len(stub.requests) and time.monotonic() < deadline:
                page.wait_for_timeout(200)
            page.wait_for_timeout(300)  # 留出 image onload/onerror 与同批其余请求
            return
        page.wait_for_timeout(200)
    raise AssertionError(
        f"卫星瓦片未在 {timeout:.0f}s 内挂载/请求（canvases={last[0]}, requests={last[1]}）"
    )


def set_range(page, locator, value):
    locator.evaluate(
        """(el, value) => {
             const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
             setter.call(el, String(value));
             el.dispatchEvent(new Event('input', {bubbles: true}));
             el.dispatchEvent(new Event('change', {bubbles: true}));
           }""",
        value,
    )


def require_clickable(page, locator, label):
    """元素中心必须命中自身或其容器；被遮挡时返回 False 并给出遮挡方诊断。"""
    info = locator.evaluate(
        """el => {
             const r = el.getBoundingClientRect();
             const x = Math.max(1, Math.min(innerWidth - 1, r.left + r.width / 2));
             const y = Math.max(1, Math.min(innerHeight - 1, r.top + r.height / 2));
             const hit = document.elementFromPoint(x, y);
             const desc = n => n ? n.tagName.toLowerCase()
                 + (n.getAttribute && n.getAttribute('aria-label') ? '[' + n.getAttribute('aria-label') + ']' : '')
                 + (typeof n.className === 'string' && n.className ? '.' + n.className.split(/\\s+/).slice(0, 2).join('.') : '')
                 + ' "' + (n.textContent || '').trim().slice(0, 16) + '"' : 'null';
             return {rect: {x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height)},
                     hit: desc(hit),
                     covered: !(hit === el || (hit && el.contains(hit)) || (hit && hit.contains(el)))};
           }"""
    )
    if info["covered"]:
        warn(f"{label} 中心被遮挡：rect={info['rect']}, elementFromPoint={info['hit']}（改用键盘路径并请修复遮挡）")
        return False
    require(True, f"{label} 可点击且未被遮挡（rect={info['rect']}）")
    return True


def enable_satellite(page, checkbox):
    """优先真实点击；被工具栏等遮挡时退化为键盘 Space（可访问路径），并记 WARN。"""
    if require_clickable(page, checkbox, "卫星影像开关"):
        checkbox.check()
    else:
        checkbox.focus()
        page.keyboard.press(" ")
    page.wait_for_function(
        """() => document.querySelector('[role="group"][aria-label="卫星影像"] input[type=checkbox]')?.checked""",
        timeout=5000,
    )
    require(True, "卫星影像开关已置为开启")


def require_no_tile_error(page, stub, label):
    if error_status(page).count():
        summary = "; ".join(
            f"{s['provider']} z={s['z']} x={s['x']} y={s['y']} status={s['status']} "
            f"{len(s.get('body') or b'')}B {s.get('error', '')[:80]}"
            for s in stub.samples[:5]
        ) or "无样本"
        raise AssertionError(
            f"{label}: 出现瓦片失败提示（resolved={stub.resolved}/{len(stub.requests)}）样本 {summary}"
        )
    require(True, f"{label}: 无瓦片失败提示")


def assert_tile_requests(label, stub, source_id=None, min_count=1, view_box=None):
    """聚合校验并只输出一条 PASS 汇总（失败时给出逐条细节）。"""
    expected = SOURCES.get(source_id) if source_id else None
    box = view_box or VIEW_BOX
    reqs = list(stub.requests)
    problems = []
    if len(reqs) < min_count:
        problems.append(f"瓦片请求数不足（{len(reqs)} < {min_count}）")
    z_values = set()
    for r in reqs:
        max_zoom = expected["max_zoom"] if expected else SOURCES[DEFAULT_SOURCE]["max_zoom"]
        n = 2 ** r["z"]
        lon0 = r["x"] / n * 360 - 180
        lon1 = (r["x"] + 1) / n * 360 - 180
        lat1 = merc_y_to_lat(r["y"] / n)
        lat0 = merc_y_to_lat((r["y"] + 1) / n)
        if not 0 <= r["z"] <= max_zoom:
            problems.append(f"z={r['z']} 超过图源 maxZoom={max_zoom}")
        if not (0 <= r["x"] < n and 0 <= r["y"] < n):
            problems.append(f"坐标越界 z={r['z']} x={r['x']} y={r['y']}")
        if not (lon0 < box[2] and lon1 > box[0] and lat0 < box[3] and lat1 > box[1]):
            problems.append(f"覆盖范围偏离当前视口 z={r['z']} x={r['x']} y={r['y']}")
        if expected and (r["provider"] != expected["provider"] or r["layer"] != expected["layer"]):
            problems.append(f"图源不符（provider={r['provider']} layer={r['layer']}）")
        z_values.add(r["z"])
    require(not problems, f"{label}: {len(reqs)} 个瓦片请求全部有效"
                          f"（z={sorted(z_values)}, 图源={source_id or '任意'}）；问题 {problems[:6]}")
    return reqs


def assert_live_imagery(label, stub, source_id=None, min_tiles=2):
    """Pillow 校验真实影像：非纯黑、非纯白、非纯灰（有实际内容）。仅校验与本机相关的样本。"""
    related = [s for s in stub.samples if not source_id or (
        s["provider"] == SOURCES[source_id]["provider"] and s["layer"] == SOURCES[source_id]["layer"])]
    broken = [s for s in related if s.get("status") != 200]
    if broken:
        detail = "; ".join(f"{s['provider']}/{s['layer']} z={s['z']} x={s['x']} y={s['y']} "
                           f"status={s['status']} {s.get('error', '')[:60]}" for s in broken[:4])
        raise AssertionError(f"{label}: 真实瓦片存在非 200 响应（{len(broken)}/{len(related)}）：{detail}")
    require(len(related) >= 1, f"{label}: 捕获到该图源的真实瓦片样本（{len(related)} 个）")
    checked, summaries = 0, []
    for sample in related[:4]:
        mean, std = imagery_stats(sample["body"])
        checked += 1
        summaries.append(f"z{sample['z']}/x{sample['x']}/y{sample['y']} mean={mean:.1f} std={std:.1f}")
        vivid = 3.0 < mean < 252.0 and std >= 1.0
        require(vivid, f"{label}: {sample['provider']}/{sample['layer']} {summaries[-1]} 非纯黑/白/灰")
    require(checked >= min(min_tiles, len(related)),
            f"{label}: 已解码 {checked} 个真实瓦片均有影像内容（{'; '.join(summaries[:3])}）")


def assert_clean(page_label, log, *, allow_fragments=()):
    console = [e for e in log.console_errors if not any(p in e for p in allow_fragments)]
    requests = [f for f in log.failed_requests if not any(p in f for p in allow_fragments)]
    require(not log.page_errors, f"{page_label}: 无脚本异常 {log.page_errors[:2]}")
    require(not console, f"{page_label}: 无意外控制台错误 {console[:3]}")
    require(not requests, f"{page_label}: 无意外失败请求 {requests[:3]}")
    require(not log.blocked_external, f"{page_label}: 无被阻断的外网请求 {log.blocked_external[:3]}")


def assert_inline_panel(page, context, label):
    """卫星面板原位操作：无外跳链接、不新开页面。"""
    group = page.locator(SATELLITE_GROUP)
    require(group.locator("a[href]").count() == 0, f"{label}: 卫星面板无外跳链接")
    require("layerdownload.ruiduobao.com" not in group.inner_html(), f"{label}: 面板不含图层下载外链")
    require(len(context.pages) == 1, f"{label}: 操作保持单页（未新开页面）")


def assert_source_metadata(page, source_id, label):
    """校验当前图源选择、归属标记、显示层基准标记与原位 URL。"""
    select = page.locator(SOURCE_SELECT)
    require(select.input_value() == source_id, f"{label}: 当前图源为 {source_id}")
    group_text = page.locator(SATELLITE_GROUP).inner_text()
    require(ATTRIBUTIONS[source_id] in group_text, f"{label}: 展示 {source_id} 对应归属标记")
    datum = page.evaluate(
        "() => document.querySelector('[data-testid=\"topology-canvas\"] g.satellite-tiles')?.dataset.datum"
    )
    expected_datum = "gcj02" if source_id == "amap-satellite" else "wgs84"
    require(datum == expected_datum, f"{label}: 显示层基准标记为 {expected_datum}（实际 {datum}）")
    source_attr = page.evaluate(
        "() => document.querySelector('[data-testid=\"topology-canvas\"] g.satellite-tiles')?.dataset.sourceId"
    )
    require(source_attr == source_id, f"{label}: 显示层图源标记为 {source_id}（实际 {source_attr}）")


# ---------------------------------------------------------------------------
# 交互片段
# ---------------------------------------------------------------------------


VERTEX_SCAN_JS = r"""
() => {
  const out = [];
  for (const el of document.querySelectorAll('[data-testid="topology-vertex"]')) {
    const pt = el.ownerSVGElement.createSVGPoint();
    pt.x = +el.getAttribute('cx'); pt.y = +el.getAttribute('cy');
    const q = pt.matrixTransform(el.getScreenCTM());
    if (q.x < 8 || q.y < 8 || q.x > innerWidth - 8 || q.y > innerHeight - 8) continue;
    if (document.elementFromPoint(q.x, q.y) !== el) continue;
    out.push({x: q.x, y: q.y});
  }
  return out;
}
"""

EDGE_SCAN_JS = r"""
() => {
  const out = [];
  for (const el of document.querySelectorAll('[data-testid="topology-edge"]')) {
    const r = el.getBoundingClientRect();
    const x = r.left + r.width / 2, y = r.top + r.height / 2;
    if (r.width <= 1 && r.height <= 1) continue;
    if (x < 8 || y < 8 || x > innerWidth - 8 || y > innerHeight - 8) continue;
    if (document.elementFromPoint(x, y) !== el) continue;
    out.push({x, y});
  }
  return out;
}
"""


def select_by_search(page, term):
    search = page.get_by_placeholder(re.compile("搜索地区名称或代码"))
    search.fill(term)
    page.locator(".results button").first.click()
    page.wait_for_function(
        "() => new URL(location.href).searchParams.get('featureId')", timeout=30000
    )
    require(True, f"搜索“{term}”并选中地区（featureId 已写入 URL）")


def drag_first_vertex(page, dx=7, dy=5):
    points = page.evaluate(VERTEX_SCAN_JS)
    if not points:
        fit = page.get_by_role("button", name="回到选区")
        if fit.count() and fit.is_enabled():
            fit.click()
            page.wait_for_timeout(400)
            points = page.evaluate(VERTEX_SCAN_JS)
    require(bool(points), "移动点模式下存在屏幕可见且可命中的共享顶点")
    point = points[len(points) // 2]
    page.mouse.move(point["x"], point["y"])
    page.mouse.down()
    page.mouse.move(point["x"] + dx, point["y"] + dy, steps=6)
    page.mouse.up()
    return point


def wheel_zoom(page):
    box = page.get_by_test_id("topology-canvas").bounding_box()
    if not box:
        raise AssertionError("画布 bounding_box 不可用")
    page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    page.mouse.wheel(0, -600)
    page.wait_for_timeout(250)


# ---------------------------------------------------------------------------
# 桌面流程
# ---------------------------------------------------------------------------


def desktop_flow(browser, site, stub, live):
    context, page, log = context_page(browser, site, stub)
    try:
        open_editor(page, site)
        initial_url = page.url
        group = page.locator(SATELLITE_GROUP)
        checkbox = group.locator('input[type="checkbox"]')
        source_select = group.locator(SOURCE_SELECT)
        slider = group.locator(OPACITY_SLIDER)
        stub.mode = "live" if live else "ok"
        assert_inline_panel(page, context, "桌面进入编辑页")

        require(checkbox.is_visible(), "卫星影像开关可见")
        require(not checkbox.is_checked(), "卫星影像默认关闭")
        require(tile_canvases(page).count() == 0, "关闭状态下没有卫星瓦片")
        require(not has_satellite_class(page), "关闭状态下画布无 has-satellite 类")

        # -- 开启底图（默认 Esri World Imagery） ------------------------------
        stub.clear()
        enable_satellite(page, checkbox)
        wait_tiles(page, stub)
        require(has_satellite_class(page), "开启后画布进入卫星模式（has-satellite）")
        require(source_select.is_visible(), "图源选择可见")
        require(page.url == initial_url, "开启卫星不改变编辑页 URL（原位显示）")
        option_ids = source_select.evaluate("el => [...el.options].map(o => o.value)")
        require(option_ids and option_ids[0] == DEFAULT_SOURCE, f"Esri World Imagery 为编辑页首个图源选项 {option_ids[:4]}")
        require("google-satellite" in option_ids and "amap-satellite" in option_ids,
                "提供 Google 与高德直接 XYZ 卫星图源选项")
        require("eox-s2cloudless-2024" in option_ids and "eox-s2cloudless-2018" in option_ids,
                f"本机回环构建保留 EOX 图源选项 {option_ids}")
        require("nasa-modis-terra" in option_ids and "nasa-modis-aqua" in option_ids,
                "提供 NASA 固定日期图源选项")
        require(source_select.input_value() == DEFAULT_SOURCE, "默认图源为 Esri World Imagery")
        for source_id in (DEFAULT_SOURCE, "google-satellite", "amap-satellite"):
            require(source_select.locator(f'option[value="{source_id}"]').is_enabled(),
                    f"{source_id} 列表项正常可用")
        group_text = group.inner_text()
        require(ESRI_ATTRIBUTION in group_text, "显示 Esri 完整影像署名/来源")
        require("现代影像不代表历史界线" in group_text, "显示现代影像不代表历史界线提示")
        assert_inline_panel(page, context, "桌面开启卫星")
        assert_source_metadata(page, DEFAULT_SOURCE, "桌面默认 Esri")
        require_no_tile_error(page, stub, "桌面开启 Esri World Imagery")
        assert_tile_requests("桌面 Esri World Imagery", stub, source_id=DEFAULT_SOURCE)
        if live:
            assert_live_imagery("桌面 Esri World Imagery 真实影像", stub, source_id=DEFAULT_SOURCE)
        screenshot(page, "satellite/desktop-enabled.png")

        # -- 图源切换：Esri 默认 -> EOX 2018 -> Esri -> NASA Terra -> NASA Aqua --
        stub.clear()
        source_select.select_option("eox-s2cloudless-2018")
        wait_tiles(page, stub)
        assert_tile_requests("桌面切换 EOX 2018", stub, source_id="eox-s2cloudless-2018")
        if live:
            assert_live_imagery("桌面 EOX 2018 真实影像", stub, source_id="eox-s2cloudless-2018")
        require(error_status(page).count() == 0, "切换 EOX 2018 后失败提示保持清除")
        assert_source_metadata(page, "eox-s2cloudless-2018", "桌面 EOX 2018")
        stub.clear()
        source_select.select_option(DEFAULT_SOURCE)
        wait_tiles(page, stub)
        require_no_tile_error(page, stub, "切回 Esri")
        assert_source_metadata(page, DEFAULT_SOURCE, "桌面切回 Esri")
        require(page.url == initial_url, "图源切换不改变编辑页 URL（原位显示）")

        # NASA 图源（固定日期）：live 模式下若本网络不可达则记 WARN，不影响 EOX 结论。
        nasa_ok = True
        stub.clear()
        source_select.select_option("nasa-modis-terra")
        wait_tiles(page, stub)
        assert_tile_requests("桌面切换 NASA Terra", stub, source_id="nasa-modis-terra")
        if live:
            broken = [s for s in stub.samples if s.get("status") != 200]
            if broken:
                nasa_ok = False
                warn(f"NASA 图源在本网络不可达（status={broken[0].get('status')} "
                     f"{broken[0].get('error', '')[:60]}），跳过 NASA 影像内容校验")
        stub.clear()
        source_select.select_option("nasa-modis-aqua")
        wait_tiles(page, stub)
        assert_tile_requests("桌面切换 NASA Aqua", stub, source_id="nasa-modis-aqua")
        if live and nasa_ok:
            assert_live_imagery("桌面 NASA Aqua 真实影像", stub, source_id="nasa-modis-aqua")
        if nasa_ok:
            require(error_status(page).count() == 0, "切换图源后失败提示保持清除")
        else:
            warn("NASA 不可达期间页面出现失败提示属预期行为，不计为缺陷")
        # 回到可用的 EOX 图源，保证后续编辑/缩放阶段影像可见
        stub.clear()
        source_select.select_option("eox-s2cloudless-2024")
        wait_tiles(page, stub)
        require(error_status(page).count() == 0, "回到 EOX 图源后失败提示清除")

        # -- 不透明度 ---------------------------------------------------------
        set_range(page, slider, 0.4)
        require(abs(tile_opacity(page) - 0.4) < 1e-6, "不透明度滑杆同步 g.satellite-tiles opacity=0.4")
        page.wait_for_function(
            """() => document.querySelector('[role="group"][aria-label="卫星影像"]')
                 .innerText.includes('不透明度 40%')""", timeout=5000,
        )
        require(True, "不透明度文案显示 40%")
        slider.focus()
        page.keyboard.press("ArrowRight")
        require(abs(tile_opacity(page) - 0.45) < 1e-6, "键盘 ArrowRight 不透明度步进到 0.45")
        set_range(page, slider, 0)
        page.wait_for_function(
            "() => document.querySelectorAll('[data-testid=\"topology-canvas\"] g.satellite-tiles canvas').length === 0",
            timeout=10000,
        )
        require(True, "不透明度 0% 时瓦片全部卸载")
        set_range(page, slider, 0.75)
        wait_tiles(page, stub)
        require(abs(tile_opacity(page) - 0.75) < 1e-6, "不透明度恢复 0.75 后瓦片重新挂载")

        # -- 编辑不丢操作：两次操作贯穿卫星交互与缩放 ------------------------
        select_by_search(page, "南山")
        page.get_by_role("button", name="拖点（2）", exact=True).click()
        zoom_in = page.get_by_role("button", name="画布放大")
        zoom_out = page.get_by_role("button", name="画布缩小")
        original_paths = feature_paths(page)
        require(len(original_paths) > 1, "所选范围要素已渲染")

        stub.clear()
        drag_first_vertex(page)
        wait_save(page, "提交修改·1")
        require(page.locator('button[aria-label="撤销（Ctrl+Z）"]').is_enabled(), "顶点拖动产生撤销记录")
        moved_paths = feature_paths(page)
        require(any(moved_paths[k] != v for k, v in original_paths.items()), "拖动后边界路径发生变化")

        page.get_by_role("button", name="加点（3）", exact=True).click()
        edges = page.evaluate(EDGE_SCAN_JS)
        require(bool(edges), "增加点模式下存在屏幕可见的共享线段")
        page.mouse.click(edges[0]["x"], edges[0]["y"])
        page.wait_for_timeout(700)  # 单击线段后 400ms 自动落点
        wait_save(page, "提交修改·2")
        after_two_paths = feature_paths(page)
        require(any(after_two_paths[k] != moved_paths.get(k, v) for k, v in original_paths.items()),
                "加点操作再次改变边界")

        # 保存表单：填写依据与理由，提交按钮可用（不提交，不写协作库）
        page.locator("button.save-button").click()
        source_field = page.get_by_placeholder("例如：民政部公告链接、年鉴页码或资料说明")
        reason_field = page.get_by_placeholder("简单说明原因，方便审核人员理解")
        source_field.fill("隔离联调测试：本地边界核对")
        reason_field.fill("隔离联调：验证卫星底图下编辑与保存表单")
        submit = page.get_by_role("button", name="提交修改，等待审核")
        require(submit.is_enabled(), "保存表单填写后提交修改按钮可用（未点击提交）")
        screenshot(page, "satellite/desktop-save-form.png")

        # -- 连续切换：原位不导航、视野/选中/草稿/原始 WGS84 全部保持 --------
        selected_before = page.evaluate("() => new URL(location.href).searchParams.get('featureId')")
        url_before_switch = page.url
        transform_before_switch = canvas_transform(page)
        require(bool(selected_before), "连续切换前已选中地区")
        switch_plan = [
            ("切到 Esri", DEFAULT_SOURCE),
            ("切到 EOX 2024", "eox-s2cloudless-2024"),
            ("切回 Esri", DEFAULT_SOURCE),
        ] if live else [
            ("切到 Esri", DEFAULT_SOURCE),
            ("切到 Google", "google-satellite"),
            ("切到高德", "amap-satellite"),
            ("切到 EOX 2024", "eox-s2cloudless-2024"),
            ("切到 EOX 2018", "eox-s2cloudless-2018"),
            ("再切回 Esri", DEFAULT_SOURCE),
        ]
        for label_step, source_id in switch_plan:
            stub.clear()
            source_select.select_option(source_id)
            wait_tiles(page, stub)
            assert_source_metadata(page, source_id, f"连续切换/{label_step}")
            assert_tile_requests(f"连续切换/{label_step}", stub, source_id=source_id)
            require(page.url == url_before_switch, f"{label_step}: 原位切换不改变 URL")
            require(page.evaluate("() => new URL(location.href).searchParams.get('featureId')") == selected_before,
                    f"{label_step}: 选中地区保持")
            require(canvas_transform(page) == transform_before_switch, f"{label_step}: 编辑视野 transform 保持")
            require(save_text(page) == "提交修改·2", f"{label_step}: 草稿操作计数保持")
            require(feature_paths(page) == after_two_paths, f"{label_step}: 原始 WGS84 要素路径逐字节不变")
            require_no_tile_error(page, stub, label_step)
        assert_inline_panel(page, context, "连续切换后")
        screenshot(page, "satellite/desktop-switch-preserved.png")

        # 卫星交互 + 缩放不丢操作、不改边界
        for label_step, action in (
            ("切换到 EOX 2024", lambda: source_select.select_option("eox-s2cloudless-2024")),
            ("不透明度调低", lambda: set_range(page, slider, 0.3)),
            ("不透明度调高", lambda: set_range(page, slider, 0.9)),
            ("画布放大", zoom_in.click),
            ("画布缩小", zoom_out.click),
            ("滚轮放大", lambda: wheel_zoom(page)),
            ("关闭卫星", checkbox.uncheck),
            ("重新开启卫星", lambda: enable_satellite(page, checkbox)),
        ):
            action()
            page.wait_for_timeout(300)
            require(save_text(page) == "提交修改·2", f"{label_step}后操作计数仍为 2")
            require(feature_paths(page) == after_two_paths, f"{label_step}后要素边界逐字节不变")

        # 缩放带动瓦片层级变化
        stub.clear()
        for _ in range(2):
            zoom_in.click()
        page.wait_for_timeout(800)
        z_in = max((r["z"] for r in stub.requests), default=None)
        require(z_in is not None, "放大后重新请求卫星瓦片")
        stub.clear()
        for _ in range(4):
            zoom_out.click()
        page.wait_for_timeout(800)
        z_levels = sorted({r["z"] for r in stub.requests})
        z_out = min(z_levels) if z_levels else None
        require(z_out is not None, "缩小后重新请求卫星瓦片")
        require(z_out < z_in, f"瓦片层级随缩放下降（放大 z={z_in} -> 缩小最低层 z={z_out}，请求层={z_levels}）")
        assert_inline_panel(page, context, "桌面缩放后")

        # 撤销/重做完整恢复
        page.keyboard.press("Control+z")
        page.keyboard.press("Control+z")
        wait_save(page, "提交修改")
        require(feature_paths(page) == original_paths, "撤销两次后边界完全恢复原始状态")
        require(not page.locator('button[aria-label="重做（Ctrl+Shift+Z 或 Ctrl+Y）"]').is_disabled(),
                "撤销后重做可用")
        page.keyboard.press("Control+y")
        page.keyboard.press("Control+y")
        wait_save(page, "提交修改·2")
        require(feature_paths(page) == after_two_paths, "重做两次后边界与操作结果一致")

        # -- 瓦片失败与恢复（仅离线伪造模式） --------------------------------
        if not live:
            log.console_errors.clear()
            source_select.select_option(DEFAULT_SOURCE)
            wait_tiles(page, stub)
            stub.mode = "fail"
            stub.clear()
            checkbox.uncheck()
            checkbox.check()
            error_status(page).wait_for(state="visible", timeout=20000)
            require(ERROR_TEXT in error_status(page).inner_text(), "Esri 瓦片 404 后在面板内显示加载失败提示")
            require("切换图源" in error_status(page).inner_text(), "加载失败提示留在编辑卫星面板内并指引切换图源")
            require(page.url == url_before_switch, "加载失败提示不触发跳转")
            assert_tile_requests("桌面 Esri 失败注入", stub, source_id=DEFAULT_SOURCE)
            strays = [e for e in log.console_errors if "Failed to load resource" not in e]
            require(not strays, f"失败注入期间无意外控制台错误 {strays[:2]}")
            screenshot(page, "satellite/desktop-tile-error.png")
            stub.mode = "ok"
            stub.clear()
            checkbox.uncheck()
            checkbox.check()
            wait_tiles(page, stub)
            page.wait_for_function(
                "() => !document.querySelector('[role=\"group\"][aria-label=\"卫星影像\"] small[role=\"status\"]')",
                timeout=15000,
            )
            require(True, "恢复正常后失败提示消失且瓦片重新挂载")

        allow = ("Failed to load resource",) + TILE_HOSTS if live else ("Failed to load resource",)
        assert_clean("桌面卫星流程", log, allow_fragments=allow)
        screenshot(page, "satellite/desktop-final.png")
    finally:
        CURRENT_PAGE[0] = None
        context.close()


# ---------------------------------------------------------------------------
# 手机流程
# ---------------------------------------------------------------------------


def pinch_zoom(context, page, factor=2.0, steps=4):
    # 选一个未被卫星控件/工具栏/消息区遮挡的画布中心，避免 foreignObject.stop 吞掉双指事件。
    center = page.evaluate(
        """() => {
             const svg = document.querySelector('[data-testid="topology-canvas"]');
             if (!svg) return null;
             const r = svg.getBoundingClientRect();
             const ok = (x, y) => {
               if (x < 8 || y < 8 || x > innerWidth - 8 || y > innerHeight - 8) return false;
               const el = document.elementFromPoint(x, y);
               if (!el) return false;
               if (el.closest('.toolbar, .map-messages, foreignObject')) return false;
               return svg === el || svg.contains(el);
             };
             for (let fy = 0.15; fy <= 0.85; fy += 0.05) {
               for (let fx = 0.15; fx <= 0.85; fx += 0.05) {
                 const cx = r.left + r.width * fx, cy = r.top + r.height * fy;
                 if ([[cx - 45, cy - 30], [cx + 45, cy + 30], [cx, cy]].every(([x, y]) => ok(x, y))) return {cx, cy};
               }
             }
             return null;
           }"""
    )
    if not center:
        raise AssertionError("画布不可用或无未被遮挡的双指捏合区域")
    cx, cy = center["cx"], center["cy"]
    session = context.new_cdp_session(page)

    def points(scale):
        return [
            {"x": cx - 45 * scale, "y": cy - 30 * scale, "id": 11},
            {"x": cx + 45 * scale, "y": cy + 30 * scale, "id": 12},
        ]

    try:
        session.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": points(1.0)})
        for i in range(1, steps + 1):
            scale = 1.0 + (factor - 1.0) * i / steps
            session.send("Input.dispatchTouchEvent", {"type": "touchMove", "touchPoints": points(scale)})
        session.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
    finally:
        session.detach()


def mobile_flow(browser, site, stub, live):
    context, page, log = context_page(browser, site, stub, mobile=True)
    try:
        open_editor(page, site)
        initial_url = page.url
        group = page.locator(SATELLITE_GROUP)
        checkbox = group.locator('input[type="checkbox"]')
        source_select = group.locator(SOURCE_SELECT)
        slider = group.locator(OPACITY_SLIDER)
        stub.mode = "live" if live else "ok"
        layout = page.evaluate(
            "() => ({vw: document.documentElement.clientWidth,"
            "       sw: document.documentElement.scrollWidth})"
        )
        require(layout["sw"] <= layout["vw"] + 1, f"手机编辑页无横向溢出 {layout}")

        stub.clear()
        enable_satellite(page, checkbox)
        wait_tiles(page, stub)
        require(has_satellite_class(page), "手机开启卫星底图（has-satellite）")
        require(source_select.input_value() == DEFAULT_SOURCE, "手机默认图源为 Esri World Imagery")
        require(page.url == initial_url, "手机开启卫星不导航")
        assert_inline_panel(page, context, "手机开启卫星")
        assert_source_metadata(page, DEFAULT_SOURCE, "手机默认 Esri")
        assert_tile_requests("手机 Esri World Imagery", stub, source_id=DEFAULT_SOURCE)
        if live:
            assert_live_imagery("手机 Esri World Imagery 真实影像", stub, source_id=DEFAULT_SOURCE)

        rects = page.evaluate(
            """() => {
                 const group = document.querySelector('[role="group"][aria-label="卫星影像"]');
                 const out = {viewport: {w: innerWidth, h: innerHeight}};
                 for (const [key, sel] of [
                   ['checkbox', 'input[type=checkbox]'],
                   ['select', 'select[aria-label=卫星图源]'],
                   ['slider', 'input[aria-label=卫星影像不透明度]']]) {
                   const el = group.querySelector(sel);
                   if (!el) continue;
                   const r = el.getBoundingClientRect();
                   out[key] = {x: Math.round(r.x), y: Math.round(r.y),
                               right: Math.round(r.right), bottom: Math.round(r.bottom),
                               w: Math.round(r.width), h: Math.round(r.height)};
                 }
                 return out;
               }"""
        )
        for key in ("checkbox", "select", "slider"):
            rect = rects.get(key)
            require(bool(rect), f"手机卫星控件可见：{key} {rect}")
            inside = rect["x"] >= -1 and rect["y"] >= -1 and rect["right"] <= rects["viewport"]["w"] + 1 \
                and rect["bottom"] <= rects["viewport"]["h"] + 1
            require(inside, f"手机卫星控件 {key} 完整位于视口内 {rect}")
        require(group.inner_text().count("卫星") >= 1, "手机卫星面板可见")
        screenshot(page, "satellite/mobile-enabled.png")

        set_range(page, slider, 0.5)
        require(abs(tile_opacity(page) - 0.5) < 1e-6, "手机不透明度滑杆同步 opacity=0.5")

        before_switch_transform = canvas_transform(page)
        before_switch_url = page.url
        stub.clear()
        source_select.select_option("eox-s2cloudless-2018")
        wait_tiles(page, stub)
        assert_tile_requests("手机切换 EOX 2018", stub, source_id="eox-s2cloudless-2018")
        assert_source_metadata(page, "eox-s2cloudless-2018", "手机 EOX 2018")
        require(page.url == before_switch_url, "手机切换图源不导航")
        require(canvas_transform(page) == before_switch_transform, "手机切换图源保持视野")
        if not live:
            for mobile_source in ("google-satellite", "amap-satellite"):
                stub.clear()
                source_select.select_option(mobile_source)
                wait_tiles(page, stub)
                assert_source_metadata(page, mobile_source, f"手机切换 {mobile_source}")
                assert_tile_requests(f"手机切换 {mobile_source}", stub, source_id=mobile_source)
                require(page.url == before_switch_url, f"手机切换 {mobile_source} 不导航")
                require(canvas_transform(page) == before_switch_transform, f"手机切换 {mobile_source} 保持视野")
            stub.clear()
            source_select.select_option("eox-s2cloudless-2018")
            wait_tiles(page, stub)

        # 触摸点选地区
        hit = page.evaluate(
            """() => {
                 const svg = document.querySelector('[data-testid="topology-canvas"]');
                 if (!svg) return null;
                 const r = svg.getBoundingClientRect();
                 for (let y = Math.max(r.top + 8, 8); y < Math.min(r.bottom - 8, innerHeight); y += 8)
                   for (let x = Math.max(r.left + 8, 8); x < Math.min(r.right - 8, innerWidth); x += 8) {
                     const el = document.elementFromPoint(x, y);
                     if (el && el.matches && el.matches('[data-feature-id]')) return {x, y, id: el.dataset.featureId};
                   }
                 return null;
               }"""
        )
        require(bool(hit), "手机找到可点选的地区")
        page.touchscreen.tap(hit["x"], hit["y"])
        page.wait_for_function(
            "(id) => new URL(location.href).searchParams.get('featureId') === id",
            arg=hit["id"], timeout=15000,
        )
        require(True, "手机触摸点选地区并更新 URL featureId")
        selected_id = hit["id"]

        # 双指捏合缩放：transform 变化且瓦片重新请求
        before_transform = canvas_transform(page)
        stub.clear()
        pinch_zoom(context, page)
        page.wait_for_timeout(600)
        after_transform = canvas_transform(page)
        require(after_transform != before_transform, "手机捏合缩放改变画布 transform")
        require(page.evaluate("() => new URL(location.href).searchParams.get('featureId')") == selected_id, "手机捏合缩放保持选中地区")
        require(bool(stub.requests), "捏合缩放后重新请求卫星瓦片")
        assert_tile_requests("手机捏合后瓦片", stub, source_id="eox-s2cloudless-2018")

        # 卫星开启下编辑且不丢操作
        page.get_by_role("button", name="拖点（2）", exact=True).click()
        original_paths = feature_paths(page)
        drag_first_vertex(page, dx=8, dy=6)
        wait_save(page, "提交修改·1")
        moved_paths = feature_paths(page)
        require(any(moved_paths[k] != v for k, v in original_paths.items()), "手机拖动顶点改变边界")
        checkbox.uncheck()
        require(save_text(page) == "提交修改·1", "手机关闭卫星底图后操作不丢失")
        require(feature_paths(page) == moved_paths, "手机关闭卫星底图后边界不变")
        enable_satellite(page, checkbox)
        wait_tiles(page, stub)
        require(save_text(page) == "提交修改·1", "手机重新开启卫星底图后操作不丢失")
        page.evaluate("() => document.activeElement && document.activeElement.blur && document.activeElement.blur()")
        page.keyboard.press("Control+z")
        wait_save(page, "提交修改")
        require(feature_paths(page) == original_paths, "手机撤销后边界恢复原始状态")
        require(error_status(page).count() == 0, "手机全程无瓦片失败提示")

        allow = ("Failed to load resource",) + TILE_HOSTS if live else ("Failed to load resource",)
        assert_clean("手机卫星流程", log, allow_fragments=allow)
        screenshot(page, "satellite/mobile-final.png")
    finally:
        CURRENT_PAGE[0] = None
        context.close()


# ---------------------------------------------------------------------------
# 无行政层数据（DATA 503）场景
# ---------------------------------------------------------------------------


def open_no_data_editor(page, site):
    response = page.goto(site.base_url + "/edit/?" + SCOPE, wait_until="domcontentloaded")
    require(response is not None and response.ok, "无数据场景打开 /edit/")
    page.get_by_test_id("topology-canvas").wait_for(state="visible", timeout=30000)
    require(page.locator(SATELLITE_GROUP).count() >= 1, "无数据场景卫星面板仍渲染")
    page.locator('.map-messages [role="alert"]').wait_for(state="visible", timeout=30000)
    require(page.locator(f"{CANVAS} [data-feature-id]").count() == 0, "无数据场景不渲染行政区要素")


def no_data_flow(browser, site, stub):
    """模拟 /api 503：行政层无响应时仍按默认中国视野开关/切换三家 XYZ 图源。"""
    context, page, log = context_page(browser, site, stub)
    try:
        def api_unavailable(route, request):
            route.fulfill(status=503, headers={"Content-Type": "application/json; charset=utf-8"},
                          body='{"error":"simulated DATA 503"}')
        context.route(re.compile(r".*/api/.*"), api_unavailable)
        open_no_data_editor(page, site)
        start_url = page.url
        group = page.locator(SATELLITE_GROUP)
        checkbox = group.locator('input[type="checkbox"]')
        source_select = group.locator(SOURCE_SELECT)
        stub.mode = "ok"
        stub.clear()
        enable_satellite(page, checkbox)
        wait_tiles(page, stub)
        require(has_satellite_class(page), "无数据场景仍可开启卫星底图")
        require(source_select.input_value() == DEFAULT_SOURCE, "无数据场景默认图源仍为 Esri World Imagery")
        require(page.url == start_url, "无数据场景开启卫星不导航")
        assert_inline_panel(page, context, "无数据场景开启卫星")
        assert_source_metadata(page, DEFAULT_SOURCE, "无数据场景 Esri")
        assert_tile_requests("无数据场景 Esri", stub, source_id=DEFAULT_SOURCE, view_box=CHINA_VIEW_BOX)
        require(max(r["z"] for r in stub.requests) >= 3, "无数据场景按默认视野计算底图瓦片层级")
        screenshot(page, "satellite/no-data-enabled.png")

        for label_step, source_id in (
            ("Google", "google-satellite"),
            ("高德", "amap-satellite"),
            ("Esri", DEFAULT_SOURCE),
        ):
            stub.clear()
            source_select.select_option(source_id)
            wait_tiles(page, stub)
            assert_source_metadata(page, source_id, f"无数据场景切到 {label_step}")
            assert_tile_requests(f"无数据场景切到 {label_step}", stub, source_id=source_id, view_box=CHINA_VIEW_BOX)
            require(page.url == start_url, f"无数据场景切到 {label_step} 不导航")
            require_no_tile_error(page, stub, f"无数据场景 {label_step}")

        # 无数据场景下的失败提示仍只留在面板内。
        stub.mode = "fail"
        stub.clear()
        checkbox.uncheck()
        checkbox.check()
        error_status(page).wait_for(state="visible", timeout=20000)
        require(ERROR_TEXT in error_status(page).inner_text(), "无数据场景瓦片失败仍在面板内提示")
        require(page.url == start_url, "无数据场景瓦片失败不跳转")
        stub.mode = "ok"
        stub.clear()
        checkbox.uncheck()
        checkbox.check()
        wait_tiles(page, stub)
        page.wait_for_function(
            "() => !document.querySelector('[role=\"group\"][aria-label=\"卫星影像\"] small[role=\"status\"]')",
            timeout=15000,
        )
        require(True, "无数据场景瓦片恢复后提示消失")

        allow = ("Failed to load resource",)
        require(not log.page_errors, f"无数据场景无脚本异常 {log.page_errors[:2]}")
        console = [e for e in log.console_errors if not any(p in e for p in allow)]
        require(not console, f"无数据场景无意外控制台错误 {console[:2]}")
        require(not log.blocked_external, f"无数据场景无被阻断的外网请求 {log.blocked_external[:2]}")
        require(len(context.pages) == 1, "无数据场景操作保持单页")
        screenshot(page, "satellite/no-data-final.png")
    finally:
        CURRENT_PAGE[0] = None
        context.close()


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


def main():
    parser = argparse.ArgumentParser(description="卫星底图桌面/手机浏览器联调测试")
    parser.add_argument("--dist", type=Path, default=None, help="要服务的构建目录（默认 <root>/dist）")
    parser.add_argument("--base-url", default=None,
                        help="复用已运行的隔离本地服务（如 http://127.0.0.1:8912），"
                             "需环境变量 CTAMAP_REVIEW_TOKEN（harness 约定，本测试不打印、仅发 GET 不提交）")
    parser.add_argument("--port", type=int, default=None, help="隔离本地服务端口（默认自动挑选空闲端口）")
    parser.add_argument("--live-tiles", action="store_true",
                        help="放行 Esri/EOX/NASA 真实影像并用 Pillow 校验非纯黑/白（其余外网仍被阻断）")
    parser.add_argument("--headed", action="store_true")
    parser.add_argument("--slow-mo", type=int, default=0)
    parser.add_argument("--no-sandbox", action="store_true")
    parser.add_argument("--keep-temp", action="store_true")
    args = parser.parse_args()
    try:
        # 临时目录全部限制在 D 盘：浏览器 profile、Playwright/Python 临时文件均走 qa/.run。
        if HERE.drive.upper() != "D:":
            raise Blocked("测试脚本必须位于 D 盘，以保证临时文件与隔离数据库位于 D 盘")
        run_root = HERE / ".run"
        run_root.mkdir(parents=True, exist_ok=True)
        temp_root = Path(tempfile.mkdtemp(prefix="satellite-browser-", dir=str(run_root)))
        for name in ("TEMP", "TMP", "TMPDIR"):
            os.environ[name] = str(temp_root)
        tempfile.tempdir = str(temp_root)
        print(f"浏览器/Python 临时目录: {temp_root}", flush=True)
        if args.live_tiles:
            try:
                import PIL  # noqa: F401
            except ImportError:
                raise Blocked("--live-tiles 需要 Pillow 解码真实瓦片（pip install pillow）")

        token = None
        if args.base_url:
            parsed = urlsplit(args.base_url)
            if parsed.scheme != "http" or parsed.hostname not in harness.LOOPBACK_HOSTS:
                raise Blocked("--base-url 仅允许本机回环地址")
            token = os.environ.get("CTAMAP_REVIEW_TOKEN", "")
            if not token:
                raise Blocked("复用 --base-url 需要 CTAMAP_REVIEW_TOKEN 环境变量（本测试不会打印它，也不提交任何写请求）")

        try:
            site = IsolatedSite(port=args.port, dist=args.dist, keep_temp=args.keep_temp,
                                reuse_base_url=args.base_url, review_token=token)
            site.start()
        except HarnessError as exc:
            raise Blocked(f"隔离服务不可用：{exc}")
        exit_code = 0
        try:
            for line in site.logs:
                print(line, flush=True)
            stub = TileStub()
            with sync_playwright() as pw:
                launch_args = ["--disable-background-networking", "--disable-component-update"]
                if args.no_sandbox:
                    launch_args.append("--no-sandbox")
                browser = pw.chromium.launch(
                    headless=not args.headed, slow_mo=args.slow_mo or 0, args=launch_args
                )
                try:
                    desktop_flow(browser, site, stub, live=args.live_tiles)
                    mobile_flow(browser, site, stub, live=args.live_tiles)
                    no_data_flow(browser, site, stub)
                finally:
                    browser.close()
        except Exception:
            exit_code = 1
            raise
        finally:
            try:
                site.stop()
            except Exception as exc:
                print(f"WARN 隔离服务停止异常：{exc}", flush=True)
        print("PASS 全部卫星底图浏览器检查")
        if WARNINGS:
            print("WARNINGS:")
            for item in WARNINGS:
                print(f"  - {item}")
        return exit_code
    except Blocked as exc:
        print(f"BLOCKED {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        page = CURRENT_PAGE[0]
        if page is not None:
            try:
                stamp = time.strftime("%Y%m%d-%H%M%S")
                path = screenshot(page, f"satellite/failure-{stamp}.png")
                print(f"失败截图: {path}", flush=True)
            except Exception:
                pass
        print(f"FAIL {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
