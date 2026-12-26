#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Generate lossless WebP siblings for the annual /years/ timeline figures.

Why: the ``/years/YYYY/`` pages embed one large PNG each (2000×1248, typically
330–470 KB).  These are flat vector-like text/timeline images, so *lossless*
WebP compresses them by ~65% with **zero** pixel change (verified by
re-decoding and comparing every pixel).  ``tools/build_year_pages.py``
references the sibling ``.webp`` through ``<picture><source type="image/webp">``
only when the file actually exists, so pages never link a missing asset and the
PNG stays the canonical, byte-pinned input.

The PNG bytes/SHA pins in ``build_year_pages.py`` / ``year_page_content/*.json``
are untouched: this script only *adds* derived files next to the originals.

Usage:
  python -I -B -X utf8 tools/build_year_page_webp.py            # write missing/stale
  python -I -B -X utf8 tools/build_year_page_webp.py --check    # verify only, no writes
  python -I -B -X utf8 tools/build_year_page_webp.py --out-dir <dir>  # write elsewhere

Ordering: run this BEFORE ``vite build`` (so the copies land in ``dist/img``)
and before ``tools/build_year_pages.py`` (which decides whether to emit
``<picture>`` from file presence).  ``npm run build:year-images`` wraps it.

Notes
-----
* Only ``public/img/years/**/*.png`` is considered; other PNGs (favicon, etc.)
  are out of scope.
* ``1999`` is skipped: ``/img/years/1999/annual-1999-macau-820000-prefecture.png``
  is a pinned public figure whose page fragment is byte-fixed by
  ``tools/annual-media/1999/*`` and ``cloud/package_site.py``; it must not gain
  a sibling reference.
* Idempotent: a ``.webp`` newer than its ``.png`` is left alone.
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

SITE_ROOT = Path(__file__).resolve().parent.parent
IMAGES_ROOT = SITE_ROOT / "public" / "img" / "years"
SKIP_YEARS = frozenset({"1999"})


def _iter_pngs(images_root: Path, skip_years=frozenset()) -> list[Path]:
    found = []
    for path in sorted(images_root.rglob("*.png")):
        if path.suffix.lower() != ".png":
            continue
        parts = path.relative_to(images_root).parts
        if parts and parts[0] in skip_years:
            continue
        if ".." in parts:
            continue
        found.append(path)
    return found


def _load_pillow():
    try:
        from PIL import Image, ImageChops, features  # noqa: F401
    except ImportError as exc:  # pragma: no cover - environment guard
        raise SystemExit(
            "需要 Pillow（pip install pillow）才能生成 WebP；未做任何改动。"
        ) from exc
    if not features.check("webp"):  # pragma: no cover - environment guard
        raise SystemExit("当前 Pillow 构建不含 WebP 支持；未做任何改动。")
    return Image, ImageChops


def _encode_lossless(Image, src: Path, dst: Path) -> None:
    with Image.open(src) as im:
        im.load()
        if im.mode in ("RGBA", "LA", "P"):
            converted = im.convert("RGBA")
        else:
            converted = im.convert("RGB")
        converted.save(dst, "WEBP", lossless=True, method=6, exact=True)


def _verify_lossless(Image, ImageChops, src: Path, dst: Path) -> tuple[int, int]:
    with Image.open(src) as a:
        a.load()
        with Image.open(dst) as b:
            b.load()
            if a.size != b.size:
                raise SystemExit(f"尺寸不一致：{dst.name} {b.size} != {a.size}")
            amode = "RGBA" if a.mode in ("RGBA", "LA", "P") else "RGB"
            aa = a.convert(amode)
            bb = b.convert(amode)
            if ImageChops.difference(aa, bb).getbbox() is not None:
                raise SystemExit(f"解码像素不一致（非无损）：{dst.name}")
    return a.size


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="生成年度页图件的无损 WebP 兄弟文件")
    parser.add_argument("--check", action="store_true", help="只校验（缺失/过期即失败），不写文件")
    parser.add_argument("--out-dir", help="输出根目录（默认就地写在 public/img/years/ 下）")
    parser.add_argument("--images-root", help="PNG 源目录（默认 public/img/years）")
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args(argv)

    images_root = Path(args.images_root).expanduser().resolve() if args.images_root else IMAGES_ROOT
    if not images_root.is_dir():
        print(f"ERROR: 图件目录不存在：{images_root}", file=sys.stderr)
        return 1
    out_root = Path(args.out_dir).expanduser().resolve() if args.out_dir else images_root
    Image, ImageChops = _load_pillow()

    pngs = _iter_pngs(images_root, SKIP_YEARS)
    if not pngs:
        print(f"ERROR: 未找到任何年度 PNG：{images_root}", file=sys.stderr)
        return 1

    written = 0
    skipped = 0
    stale = 0
    total_png = 0
    total_webp = 0
    rows = []
    for src in pngs:
        rel = src.relative_to(images_root)
        dst = out_root / rel.with_suffix(".webp")
        png_bytes = src.stat().st_size
        total_png += png_bytes
        if dst.is_file() and dst.stat().st_mtime >= src.stat().st_mtime:
            skipped += 1
            total_webp += dst.stat().st_size
            rows.append((rel.as_posix(), png_bytes, dst.stat().st_size, "existing"))
            continue
        if args.check:
            stale += 1
            print(f"MISSING {rel.as_posix()}", file=sys.stderr)
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        _encode_lossless(Image, src, dst)
        size = _verify_lossless(Image, ImageChops, src, dst)
        webp_bytes = dst.stat().st_size
        total_webp += webp_bytes
        written += 1
        rows.append((rel.as_posix(), png_bytes, webp_bytes, f"{size[0]}x{size[1]}"))
        if not args.quiet:
            print(f"{rel.as_posix()}: {png_bytes} -> {webp_bytes} B "
                  f"(-{100 * (1 - webp_bytes / png_bytes):.1f}%) {size[0]}x{size[1]}")

    pct = (100 * (1 - total_webp / total_png)) if total_png else 0.0
    print(
        f"summary: files={len(pngs)} written={written} skipped={skipped} "
        f"png_total={total_png} webp_total={total_webp} saved={total_png - total_webp} B "
        f"(-{pct:.1f}%) out={out_root}"
    )
    if args.check and stale:
        print(f"ERROR: {stale} 个 WebP 缺失或过期（先运行本脚本生成）", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
