#!/usr/bin/env python3
"""Pre-commit / pre-merge gate for the web-next/ directory.

Checks: forbidden tracked artifacts, nested git, large files, secrets,
personal absolute paths, and build reproducibility basics (package.json +
lockfile + local script targets exist). Exit code 0 only if clean.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

REPO = Path(__file__).resolve().parents[2]
MAX_MIB = 1.0
FORBIDDEN_DIRS = {
    "node_modules", "dist", ".vite", ".cache", "logs", ".venv",
    "venv", "__pycache__", ".git", "data", "datasets", "uploads", "legacy",
    ".pytest_cache", ".mypy_cache", "test-results", "playwright-report",
    "coverage", "htmlcov", "_tmp", "temp", "scratch", "tmp", ".tmp", ".run",
}
FORBIDDEN_PREFIXES = (
    "web-next/public/home/map/",
    "web-next/public/changes/",
)
ALLOWED_RUNTIME_FILES = {"web-next/runtime/paths.example.json"}
FORBIDDEN_SUFFIX = {
    ".log", ".sqlite", ".sqlite3", ".db", ".gpkg", ".shp", ".shx", ".dbf",
    ".tif", ".tiff", ".nc", ".h5", ".parquet", ".zip", ".7z", ".rar", ".tar",
    ".gz", ".pyc", ".pyo", ".pem", ".key", ".p12", ".pfx",
}
SECRET_PATTERNS = [
    ("private-key", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----")),
    ("github-token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}\b")),
    ("github-pat", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{40,}\b")),
    ("aws-key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("api-secret", re.compile(r"\bsk-[A-Za-z0-9_-]{24,}\b")),
    ("personal-path", re.compile(
        r"(?i)(?:(?<![A-Za-z0-9])[A-Za-z]:[\\/]+(?:Users[\\/][^\\/\s\"']+|地理所|CTAmap_web_next|CTAmap_web_integration)"
        r"|(?<![A-Za-z0-9_.])/(?:Users|home)/[^/\s\"']+)")),
]
LOOPBACK_RE = re.compile(r"https?://(?:127\.0\.0\.1|localhost)(?::\d+)?")
TEXT_SUFFIX = {
    ".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx", ".vue", ".css", ".scss",
    ".styl", ".html", ".htm", ".json", ".md", ".py", ".yml", ".yaml",
    ".toml", ".txt", ".svg", ".xml", ".map", ".sh",
}


def run(*cmd):
    return subprocess.run(cmd, cwd=REPO, capture_output=True, text=True)


def list_web_next_files():
    """Committed at HEAD + staged + untracked-unignored files under web-next/."""
    files = set()
    for cmd in (
        ["git", "ls-files", "-z", "--", "web-next"],
        ["git", "ls-files", "-z", "--others", "--exclude-standard", "--", "web-next"],
    ):
        r = run(*cmd)
        if r.returncode != 0:
            print(f"git ls-files failed: {r.stderr.strip()}", file=sys.stderr)
        for rel in r.stdout.split("\0"):
            if rel:
                files.add(rel)
    return sorted(files)


def is_text(p: Path) -> bool:
    return p.suffix.lower() in TEXT_SUFFIX or p.name in {"LICENSE", "README"}


def check():
    errors, warnings = [], []
    files = list_web_next_files()
    if not files:
        errors.append("web-next/ has no files yet")
        return errors, warnings

    total = 0
    for rel in files:
        p = REPO / rel
        if not p.exists():
            continue  # tracked but deleted in working tree
        parts = Path(rel).parts
        for part in parts[:-1]:
            if part in FORBIDDEN_DIRS:
                errors.append(f"forbidden dir tracked: {rel}")
                break
        if p.name == ".git" or (p / ".git").exists():
            errors.append(f"nested git repo: {rel}")
        if rel.startswith(FORBIDDEN_PREFIXES):
            errors.append(f"generated/local path tracked: {rel}")
        if rel.startswith("web-next/runtime/") and rel not in ALLOWED_RUNTIME_FILES:
            errors.append(f"private runtime file tracked: {rel}")
        if p.name.startswith(".env") and p.name != ".env.example":
            errors.append(f"dotenv tracked: {rel}")
        stem = p.stem.lower()
        temp_script = (stem in {"tmp", "temp", "scratch", "debug"} or
                       any(stem.startswith(x) for x in ("tmp_", "temp_", "scratch_", "debug_", "_tmp", "_temp")) or
                       any(tok in stem.split("_") or tok in stem.split(".") for tok in ("tmp", "temp", "scratch")))
        if (p.suffix.lower() in FORBIDDEN_SUFFIX or ".tmp" in p.name or temp_script
                or p.name.endswith(("~", ".swp", ".swo", ".bak", ".orig", ".part", ".partial", ".rej"))):
            errors.append(f"forbidden artifact tracked: {rel}")
        size = p.stat().st_size
        total += size
        if size > MAX_MIB * 1048576:
            errors.append(f"file > {MAX_MIB:g} MiB: {rel} ({size / 1048576:.2f} MiB)")
        if is_text(p):
            text = p.read_bytes().decode("utf-8", "replace")
            for idx, line in enumerate(text.splitlines(), 1):
                scrubbed = LOOPBACK_RE.sub("", line)
                for kind, rx in SECRET_PATTERNS:
                    if rx.search(scrubbed):
                        errors.append(f"{kind}: {rel}:{idx}: {line.strip()[:120]}")

    # reproducibility: package.json + lockfile + referenced local script targets
    pkg_path = REPO / "web-next" / "package.json"
    lock_path = REPO / "web-next" / "package-lock.json"
    if not pkg_path.is_file():
        errors.append("missing web-next/package.json")
    else:
        try:
            pkg = json.loads(pkg_path.read_text(encoding="utf-8"))
        except Exception as exc:
            errors.append(f"invalid package.json: {exc}")
            pkg = {}
        if not lock_path.is_file():
            errors.append("missing web-next/package-lock.json")
        else:
            try:
                lock = json.loads(lock_path.read_text(encoding="utf-8"))
                root = lock.get("packages", {}).get("", {})
                if lock.get("name") != pkg.get("name"):
                    errors.append("package-lock name != package.json name")
                deps = set(pkg.get("dependencies") or {}) | set(pkg.get("devDependencies") or {})
                locked = set(root.get("dependencies") or {}) | set(root.get("devDependencies") or {})
                missing = sorted(deps - locked)
                if missing:
                    errors.append(f"package-lock missing deps: {', '.join(missing)}")
            except Exception as exc:
                errors.append(f"invalid package-lock.json: {exc}")
        for name, script in (pkg.get("scripts") or {}).items():
            for m in re.finditer(r"(?:node|python3?|bash|sh)\s+([^\s&|;]+\.(?:py|mjs|cjs|js|sh))", str(script)):
                target = REPO / "web-next" / m.group(1)
                if not target.is_file():
                    errors.append(f"npm script '{name}' references missing local file: {m.group(1)}")

    print(f"web-next files: {len(files)}, total {total / 1024:.1f} KiB")
    for w in warnings:
        print(f"WARN: {w}")
    for e in errors:
        print(f"ERROR: {e}")
    if not errors:
        print("OK: web-next gate passed")
    return errors, warnings


if __name__ == "__main__":
    errs, _ = check()
    sys.exit(1 if errs else 0)
