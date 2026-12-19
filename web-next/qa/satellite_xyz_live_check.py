#!/usr/bin/env python3
"""低负荷真实三源 XYZ 检查（各 1 张瓦片，普通公开 GET，无代理/无批抓）。

用法：
  python -B qa/satellite_xyz_live_check.py [--out DIR] [--z 14]

检查 Esri / Google / 高德 三个常用公开 XYZ 模板：
  - HTTP 200、Content-Type 为 image/*、字节数非空、SHA-256；
  - Pillow 统计非纯黑/白/灰（真实影像内容）；
  - 与 Esri 同一 z/x/y 瓦片做相关系数位移估计：Google 应与 Esri 对齐（WGS84），
    高德应存在明显偏移（GCJ-02），用于判断显示层是否需要坐标对齐。
仅取 3 张瓦片；失败如实输出，不重试批量、不换源伪装成功。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

LON, LAT = 116.397, 39.909  # 北京城区，固定瓦片便于复测


def tile_xy(lon: float, lat: float, z: int) -> tuple[int, int]:
    n = 2 ** z
    x = int((lon + 180) / 360 * n)
    y = int((1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * n)
    return x, y


def urls_for(z: int, x: int, y: int) -> dict[str, str]:
    return {
        "esri": f"https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
        "google": f"https://mt1.google.com/vt/lyrs=s&x={x}&y={y}&z={z}",
        "amap": f"https://webst01.is.autonavi.com/appmaptile?style=6&x={x}&y={y}&z={z}",
    }


def fetch_once(url: str, timeout: float = 20.0) -> tuple[int, str, bytes]:
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0",
        "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.headers.get("Content-Type", ""), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers.get("Content-Type", "text/plain"), exc.read()


def image_stats(body: bytes) -> dict:
    from PIL import Image, ImageStat
    img = Image.open(__import__("io").BytesIO(body))
    rgb = img.convert("RGB")
    stat = ImageStat.Stat(rgb)
    gray = img.convert("L").resize((256, 256))
    return {
        "size": list(img.size),
        "mean": [round(v, 2) for v in stat.mean],
        "std": [round(v, 2) for v in stat.stddev],
        "gray": gray,
    }


def best_shift(a, b, max_shift: int = 120):
    """在重叠区域搜索整数位移 (dx, dy)：b[y+dy, x+dx] 与 a[y, x] 的归一化相关最大。"""
    import numpy as np
    A = np.asarray(a, dtype=np.float64)
    B = np.asarray(b, dtype=np.float64)
    A = (A - A.mean()) / (A.std() + 1e-9)
    B = (B - B.mean()) / (B.std() + 1e-9)
    best = (-2.0, 0, 0)
    S = A.shape[0]
    for dy in range(-max_shift, max_shift + 1):
        ya0, ya1 = max(0, -dy), min(S, S - dy)
        yb0, yb1 = max(0, dy), min(S, S + dy)
        if ya1 - ya0 < 100:
            continue
        for dx in range(-max_shift, max_shift + 1):
            xa0, xa1 = max(0, -dx), min(S, S - dx)
            xb0, xb1 = max(0, dx), min(S, S + dx)
            if xa1 - xa0 < 100:
                continue
            sa = A[ya0:ya1, xa0:xa1]
            sb = B[yb0:yb1, xb0:xb1]
            denom = math.sqrt(float((sa * sa).sum()) * float((sb * sb).sum()) + 1e-12)
            corr = float((sa * sb).sum()) / denom
            if corr > best[0]:
                best = (corr, dx, dy)
    return {"corr": round(best[0], 4), "dx": best[1], "dy": best[2]}


def main() -> int:
    ap = argparse.ArgumentParser(description="低负荷真实三源 XYZ 检查（各 1 张瓦片）")
    ap.add_argument("--out", type=Path, default=None)
    ap.add_argument("--z", type=int, default=14)
    args = ap.parse_args()
    x, y = tile_xy(LON, LAT, args.z)
    urls = urls_for(args.z, x, y)
    out_dir = args.out
    if out_dir:
        out_dir.mkdir(parents=True, exist_ok=True)
    report = {"schema": "ctamap.satellite-xyz-live-check.v1",
              "center": {"lon": LON, "lat": LAT}, "tile": {"z": args.z, "x": x, "y": y},
              "sources": {}, "alignment": {}}
    images = {}
    ok = True
    for name, url in urls.items():
        t0 = time.time()
        try:
            status, ctype, body = fetch_once(url)
        except Exception as exc:
            status, ctype, body = 0, "", b""
            report["sources"][name] = {"url": url, "status": 0, "error": str(exc)[:200],
                                       "seconds": round(time.time() - t0, 2)}
            print(f"FAIL {name}: {type(exc).__name__}: {str(exc)[:160]}", flush=True)
            ok = False
            continue
        entry = {
            "url": url, "status": status, "content_type": ctype, "bytes": len(body),
            "sha256": hashlib.sha256(body).hexdigest(),
            "seconds": round(time.time() - t0, 2),
        }
        good = status == 200 and ctype.lower().startswith("image/") and len(body) > 0
        if good:
            try:
                stats = image_stats(body)
                entry["image"] = {k: stats[k] for k in ("size", "mean", "std")}
                vivid = 3.0 < sum(stats["mean"]) / 3.0 < 252.0 and max(stats["std"]) >= 1.0
                entry["vivid"] = vivid
                images[name] = stats["gray"]
                good = good and vivid
            except Exception as exc:
                entry["image_error"] = str(exc)[:160]
                good = False
        if out_dir and body:
            ext = "jpg" if "jpeg" in ctype.lower() else ("png" if "png" in ctype.lower() else "bin")
            (out_dir / f"{name}.{ext}").write_bytes(body)
        report["sources"][name] = entry
        ok = ok and good
        print(f"{'PASS' if good else 'FAIL'} {name}: status={status} type={ctype} bytes={len(body)} "
              f"sha256={entry['sha256'][:16]} stats={entry.get('image')}", flush=True)
    if "esri" in images:
        for name in ("google", "amap"):
            if name in images:
                try:
                    shift = best_shift(images["esri"], images[name])
                    report["alignment"][name] = shift
                    print(f"ALIGN esri-vs-{name}: corr={shift['corr']} dx={shift['dx']} dy={shift['dy']}", flush=True)
                except Exception as exc:
                    report["alignment"][name] = {"error": str(exc)[:160]}
    if "google" in report["alignment"]:
        g = report["alignment"]["google"]
        if not (abs(g.get("dx", 999)) <= 2 and abs(g.get("dy", 999)) <= 2):
            print("FAIL google alignment vs Esri exceeds 2px", flush=True)
            ok = False
    if "amap" in report["alignment"]:
        a = report["alignment"]["amap"]
        if not (math.hypot(a.get("dx", 0), a.get("dy", 0)) >= 20):
            print("FAIL amap expected GCJ-02 offset >=20px vs Esri", flush=True)
            ok = False
    report["ok"] = ok
    if out_dir:
        (out_dir / "live-check.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("ALL PASS" if ok else "FAILED", flush=True)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
