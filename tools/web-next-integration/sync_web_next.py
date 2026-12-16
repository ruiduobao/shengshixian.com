#!/usr/bin/env python3
"""Safely sync CTAmap_web_next dev sources into <repo>/web-next.

Default is a dry-run. Nothing is copied unless --apply is given.
Never touches node_modules, dist, runtime, real research data, dotenv/secrets,
nested .git, or files larger than --max-mib.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import sys
from pathlib import Path

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

DEFAULT_DST = Path(__file__).resolve().parents[2] / "web-next"

EXCLUDE_DIRS = {
    "node_modules", "dist", ".vite", ".cache", "runtime", "logs",
    ".venv", "venv", "__pycache__", ".git", "CTAmap-site-backup",
    "data", "datasets", "uploads", "tmp", ".tmp", "legacy",
    ".pytest_cache", ".mypy_cache", "test-results", "playwright-report",
    "coverage", "htmlcov", "_tmp", "temp", "scratch", ".run",
}
# generated/local paths: never copied into the committed tree
RELATIVE_EXCLUDES = ("public/home/map", "public/changes")
EXCLUDE_FILE_RE = re.compile(
    r"(?ix)^("
    r"\.env(?:\.(?!example$).*)?|"
    r".*~|"
    r".*\.(?:pem|key|p12|pfx|log|sqlite3?|db|gpkg|shp|shx|dbf|prj|cpg|"
    r"tif|tiff|nc|h5|parquet|zip|7z|rar|tar|gz|pyc|pyo|bak|orig|swp|swo|"
    r"part|partial|rej|tmp(?:\.[^/]*)?)|"
    r"(?:tmp|temp|scratch|debug)[._-].*\.(?:py|js|mjs|cjs|sh|cmd|ps1|bat)|"
    r".*[._-](?:tmp|temp|scratch|debug)[._-].*\.(?:py|js|mjs|cjs|sh|cmd|ps1|bat)|"
    r"(?:tmp|temp|scratch|debug)\.(?:py|js|mjs|cjs|sh|cmd|ps1|bat)"
    r")$"
)
SKIP_ALWAYS = {".gitignore", ".gitattributes"}
SKIP_RELATIVE_FILES = {
    # generated reports that embed machine-absolute paths
    "legacy-tools/fix_manifest.json",
    "legacy-tools/mirror_report.json",
}
MAX_DEFAULT_MIB = 1.0
WARN_MIB = 0.3

# hard secret / credential / personal-path signatures
HARD_PATTERNS = [
    ("private-key", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----")),
    ("github-token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}\b")),
    ("github-pat", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{40,}\b")),
    ("aws-key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("api-secret", re.compile(r"\bsk-[A-Za-z0-9_-]{24,}\b")),
    ("personal-path", re.compile(
        r"(?i)(?:(?<![A-Za-z0-9])[A-Za-z]:[\\/]+(?:Users[\\/][^\\/\s\"']+|地理所|CTAmap_web_next|CTAmap_web_integration)"
        r"|(?<![A-Za-z0-9_.])/(?:Users|home)/[^/\s\"']+)")),
]
# local loopback dev URLs alone are not personal paths; strip before path scan
LOOPBACK_RE = re.compile(r"https?://(?:127\.0\.0\.1|localhost)(?::\d+)?")
TEXT_SUFFIXES = {
    ".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx", ".vue", ".css", ".scss",
    ".styl", ".html", ".htm", ".json", ".md", ".py", ".yml", ".yaml",
    ".toml", ".txt", ".svg", ".xml", ".map", ".sh", ".cjs",
}


def is_text(p: Path) -> bool:
    return p.suffix.lower() in TEXT_SUFFIXES or p.name in {"LICENSE", "README"}


def scan_text(p: Path, rel: str):
    """Return list of (kind, path, line_no, snippet)."""
    hits = []
    try:
        data = p.read_bytes()
    except OSError as exc:
        return [("unreadable", rel, 0, str(exc))]
    if b"\x00" in data[:4096]:
        return hits
    text = data.decode("utf-8", "replace")
    for idx, line in enumerate(text.splitlines(), 1):
        scrubbed = LOOPBACK_RE.sub("", line)
        for kind, rx in HARD_PATTERNS:
            if rx.search(scrubbed):
                hits.append((kind, rel, idx, line.strip()[:140]))
    return hits


def collect(src: Path, dst: Path, max_bytes: int, skip_prefixes=()):
    include, excluded, flagged, skipped_special = [], [], [], []
    for root, dirs, files in os.walk(src, followlinks=False):
        root_p = Path(root)
        rel_root = root_p.relative_to(src)
        # prune excluded dirs / symlink dirs
        keep = []
        for d in sorted(dirs):
            dp = root_p / d
            rel_d = (rel_root / d).as_posix()
            if (d in EXCLUDE_DIRS or dp.is_symlink() or (dp / ".git").exists()
                    or rel_d in RELATIVE_EXCLUDES
                    or any(rel_d == s or rel_d.startswith(s.rstrip("/") + "/") for s in skip_prefixes)):
                excluded.append(rel_d + "/")
            else:
                keep.append(d)
        dirs[:] = keep
        for f in sorted(files):
            fp = root_p / f
            rel = rel_root / f
            rel_s = rel.as_posix()
            if fp.is_symlink():
                flagged.append((rel_s, "symlink skipped"))
                continue
            if any(rel_s == s or rel_s.startswith(s.rstrip('/') + '/') for s in skip_prefixes):
                excluded.append(rel_s + " (explicitly skipped)")
                continue
            if f in SKIP_ALWAYS:
                skipped_special.append(rel_s)
                continue
            if rel_s in SKIP_RELATIVE_FILES:
                excluded.append(rel_s + " (generated, contains local paths)")
                continue
            if f in EXCLUDE_DIRS or EXCLUDE_FILE_RE.match(f):
                excluded.append(rel_s)
                continue
            if (fp / ".git").exists():
                excluded.append(rel_s)
                continue
            size = fp.stat().st_size
            if size > max_bytes:
                flagged.append((rel_s, f"too large: {size / 1048576:.2f} MiB"))
                continue
            hits = scan_text(fp, rel_s) if is_text(fp) else []
            if hits:
                for kind, r, ln, snip in hits:
                    flagged.append((r, f"{kind} line {ln}: {snip}"))
                continue
            if size > WARN_MIB * 1048576:
                flagged.append((rel_s, f"large-but-allowed: {size / 1024:.0f} KiB"))
            include.append((fp, dst / rel, rel_s, size))
    return include, excluded, flagged, skipped_special


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--src", type=Path, required=True, help="path to CTAmap_web_next workspace")
    ap.add_argument("--dst", type=Path, default=DEFAULT_DST)
    ap.add_argument("--apply", action="store_true", help="actually copy")
    ap.add_argument("--delete", action="store_true",
                    help="with --apply, remove dst files not present in src (never .gitignore/.gitkeep)")
    ap.add_argument("--with-legacy", action="store_true",
                    help="also copy SRC/legacy as local ignored web-next/legacy (not committed)")
    ap.add_argument("--no-local-config", action="store_true",
                    help="do not copy SRC/runtime/paths.json to web-next/runtime/paths.json")
    ap.add_argument("--max-mib", type=float, default=MAX_DEFAULT_MIB)
    ap.add_argument("--skip", action="append", default=[], metavar="PREFIX",
                    help="skip a source-relative dir/prefix for this run (repeatable)")
    args = ap.parse_args()

    src = args.src.resolve()
    dst = args.dst.resolve()
    if not src.is_dir():
        print(f"ERROR: src not found: {src}", file=sys.stderr)
        return 2
    print(f"SRC: {src}")
    print(f"DST: {dst}")
    print(f"MODE: {'APPLY' if args.apply else 'DRY-RUN'}")

    max_bytes = int(args.max_mib * 1048576)
    include, excluded, flagged, skipped_special = collect(src, dst, max_bytes, args.skip)
    for cfg_name in ("runtime/paths.example.json",):
        cfg = src / cfg_name
        if cfg.is_file() and cfg.stat().st_size <= max_bytes:
            hits = scan_text(cfg, cfg_name)
            if hits:
                for kind, r, ln, snip in hits:
                    flagged.append((r, f"{kind} line {ln}: {snip}"))
            else:
                include.append((cfg, dst / cfg_name, cfg_name, cfg.stat().st_size))
    total = sum(s for _, _, _, s in include)
    print(f"\nWOULD COPY: {len(include)} files, {total / 1024:.1f} KiB")
    for _, _, rel, size in include:
        print(f"  + {rel} ({size} B)")

    if excluded:
        print(f"\nEXCLUDED ({len(excluded)}):")
        for e in excluded:
            print(f"  - {e}")
    if skipped_special:
        print(f"\nSKIPPED SPECIAL ({len(skipped_special)}): {', '.join(skipped_special)}")
    if flagged:
        print(f"\nFLAGGED / BLOCKED ({len(flagged)}):")
        for rel, why in flagged:
            print(f"  ! {rel}: {why}")

    paths_cfg = src / "runtime" / "paths.json"
    legacy_src = src / "legacy"
    local_lines = []
    if not args.no_local_config:
        local_lines.append(
            "runtime/paths.json <- SRC/runtime/paths.json"
            + ("" if paths_cfg.is_file() else "  [MISSING, skipped]")
        )
    if args.with_legacy:
        local_lines.append(
            "legacy/ (ignored local mirror) <- SRC/legacy/"
            + ("" if legacy_src.is_dir() else "  [MISSING, skipped]")
        )
    if local_lines:
        print("\nLOCAL-IGNORED (never committed):")
        for ln in local_lines:
            print(f"  ~ {ln}")

    if not args.apply:
        print("\nDry-run only; re-run with --apply after review.")
        return 1 if flagged else 0

    if flagged:
        print("\nRefusing --apply while items are FLAGGED/BLOCKED. Resolve first.", file=sys.stderr)
        return 1

    for sp, dp, rel, _ in include:
        dp.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(sp, dp)

    if args.delete:
        keep = {dp.resolve() for _, dp, _, _ in include}
        keep |= {(dst / ".gitignore").resolve()}
        removed = 0
        for p in sorted(dst.rglob("*")):
            if p.is_file() and p.resolve() not in keep:
                if p.name in {".gitignore", ".gitkeep"}:
                    continue
                p.unlink()
                removed += 1
        print(f"\nDeleted {removed} stale files in dst.")

    if not args.no_local_config and paths_cfg.is_file():
        cfg_dst = dst / "runtime" / "paths.json"
        cfg_dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(paths_cfg, cfg_dst)
        print(f"Copied local-ignored {cfg_dst}")

    if args.with_legacy and legacy_src.is_dir():
        leg_dst = dst / "legacy"
        print(f"Copying ignored legacy mirror ({sum(f.stat().st_size for f in legacy_src.rglob('*') if f.is_file()) / 1048576:.1f} MiB)...")
        shutil.copytree(legacy_src, leg_dst, dirs_exist_ok=True, symlinks=False)
        print(f"Copied local-ignored {leg_dst}")

    print(f"\nApplied {len(include)} files into {dst}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
