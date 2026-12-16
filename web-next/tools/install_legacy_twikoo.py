#!/usr/bin/env python3
"""Add the optional production-domain Twikoo loader to a built legacy mirror.

Usage: python tools/install_legacy_twikoo.py PATH/TO/legacy
This modifies only the explicitly supplied local build directory. Run after
regenerating it. Include the loader on every HTML entry point so client-side
navigation from a non-article route can still reach an eligible route. Local
preview still requires the separate legacy_comments.py response protection.
"""
import argparse
import re
from pathlib import Path

MARKER = b'<!-- ctamap-legacy-twikoo-loader -->'
TAG = (MARKER + b'\n<script defer data-ctamap-twikoo-loader '
       b'src="/assets/ctamap-legacy-comments/twikoo.js"></script>\n')
HEAD_END = re.compile(br'</head\s*>', re.IGNORECASE)
SOURCE = Path(__file__).resolve().parent / 'legacy-theme' / 'twikoo.js'


def install(root):
    root = Path(root).resolve()
    if root.name.lower() != 'legacy' or not root.is_dir():
        raise ValueError('expected an existing local legacy directory')
    # Avoid following symlinked paths out of the explicitly selected build.
    pages = []
    for path in root.rglob('*.html'):
        if path.is_symlink() or any((root / p).is_symlink() for p in path.relative_to(root).parents if str(p) != '.'):
            continue
        if root not in path.resolve().parents:
            continue
        data = path.read_bytes()
        if MARKER in data:
            pages.append((path, data, False))
            continue
        match = HEAD_END.search(data)
        if match:
            pages.append((path, data[:match.start()] + TAG + data[match.start():], True))
    if not pages:
        return (0, 0)
    asset = root / 'assets' / 'ctamap-legacy-comments' / 'twikoo.js'
    # Refuse symlinked destination components, including an existing asset.
    for part in (asset, asset.parent, asset.parent.parent):
        if part.is_symlink():
            raise ValueError('symlinked asset destination is not supported')
    asset.parent.mkdir(parents=True, exist_ok=True)
    asset.write_bytes(SOURCE.read_bytes())
    changed = 0
    for path, data, needs_write in pages:
        if needs_write:
            path.write_bytes(data)
            changed += 1
    return len(pages), changed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('legacy', type=Path, help='local built legacy directory')
    args = parser.parse_args()
    try:
        matched, changed = install(args.legacy)
    except ValueError as exc:
        parser.error(str(exc))
    print(f'HTML entry points: {matched}; newly updated: {changed}')


if __name__ == '__main__':
    main()
