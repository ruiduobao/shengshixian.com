#!/usr/bin/env python3
"""Apply the optional reading theme to a built legacy/ VuePress mirror.

Run after generating the mirror: python tools/style_legacy.py [path/to/legacy]
Only recognizable vdoing article pages are edited. Existing markup is retained.
"""
from __future__ import annotations

import argparse
import re
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
THEME = Path(__file__).resolve().parent / "legacy-theme"
MARKER = "<!-- ctamap-legacy-reading-theme -->"
HEAD = MARKER + '\n<link rel="stylesheet" href="/assets/ctamap-legacy-reading/reading.css">\n'
SCRIPT = '<script defer src="/assets/ctamap-legacy-reading/reading.js"></script>\n'
OLD_ASSET_PREFIX = '/legacy/_ctamap-theme/'
ASSET_PREFIX = '/assets/ctamap-legacy-reading/'


def is_article(path: Path, root: Path, text: str) -> bool:
    parts = [p.lower() for p in path.relative_to(root).parts]
    if "crowd" in parts or "404" in parts or parts[-1] == "404.html":
        return False
    # vdoing renders ArticleInfo only when frontmatter.article is not false.
    # Requiring the normal content wrapper also excludes custom layouts.
    return (bool(re.search(r'class=["\'][^"\']*\barticleInfo-wrap\b', text))
            and bool(re.search(r'class=["\'][^"\']*\bcontent-wrapper\b', text))
            and bool(re.search(r'class=["\'][^"\']*\btheme-vdoing-content\b', text))
            and bool(re.search(r'</head\s*>', text, re.I))
            and bool(re.search(r'</body\s*>', text, re.I)))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("legacy", nargs="?", type=Path, default=ROOT / "legacy")
    args = parser.parse_args()
    root = args.legacy.resolve()
    if root.name.lower() != "legacy" or not root.is_dir():
        parser.error(f"expected an existing legacy/ directory: {root}")
    changed = matched = 0
    for path in root.rglob("*.html"):
        if path.is_symlink():
            continue
        with path.open("r", encoding="utf-8", newline="") as stream:
            text = stream.read()
        if not is_article(path, root, text):
            continue
        matched += 1
        original = text
        if MARKER in text:
            text = text.replace(OLD_ASSET_PREFIX + 'reading.css', ASSET_PREFIX + 'reading.css')
            text = text.replace(OLD_ASSET_PREFIX + 'reading.js', ASSET_PREFIX + 'reading.js')
        else:
            text = re.sub(r'</head\s*>', lambda m: HEAD + m.group(), text, count=1, flags=re.I)
            text = re.sub(r'</body\s*>', lambda m: SCRIPT + m.group(), text, count=1, flags=re.I)
        if text != original:
            with path.open("w", encoding="utf-8", newline="") as stream:
                stream.write(text)
            changed += 1
    if matched:
        target = root / "assets" / "ctamap-legacy-reading"
        target.mkdir(parents=True, exist_ok=True)
        for name in ("reading.css", "reading.js"):
            shutil.copyfile(THEME / name, target / name)
    print(f"Legacy articles: {matched}; newly styled: {changed}; assets: {'copied' if matched else 'not copied'}")


if __name__ == "__main__":
    main()
