#!/usr/bin/env python3
"""Pre-commit / pre-merge gate for the web-next/ directory.

Checks: forbidden tracked artifacts, nested git, large files, secrets,
personal absolute paths, and build reproducibility basics (package.json +
lockfile + local script targets exist). Exit code 0 only if clean.
"""

from __future__ import annotations

import argparse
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


def _git_raw(*cmd):
    proc = subprocess.run(["git", *cmd], cwd=REPO, capture_output=True)
    return proc.returncode, proc.stdout, proc.stderr.decode("utf-8", "replace")


def check_checkout_binding(commit, tree_root, line_endings):
    """Read-only exact-commit binding for an exported/checkout tree.

    Reads git object database (rev-parse/ls-tree/cat-file) and regular files
    under tree_root. Writes nothing. Requires explicit line_endings:
      raw      : export bytes must equal exact Git blob bytes (git archive/raw export).
      checkout : bytes must equal blob or its LF->CRLF whole-file transform
                 (normal core.autocrlf checkout); any other difference fails.
    Missing/extra tracked files, invalid commit, or unsupported entries fail closed.
    """
    errors, notes = [], []
    if tree_root is None:
        return ["checkout-binding requires --tree <export-dir>"], notes
    if line_endings not in ("raw", "checkout"):
        return ["checkout-binding requires explicit --line-endings raw|checkout"], notes
    rc, out, _ = _git_raw("rev-parse", "--verify", f"{commit}^{{commit}}")
    full = out.decode("ascii", "replace").strip()
    if rc != 0 or len(full) != 40 or any(ch not in "0123456789abcdefABCDEF" for ch in full):
        return ["checkout-binding invalid commit id"], notes
    rc, out, _ = _git_raw("rev-parse", f"{full}^{{tree}}")
    tree = out.decode("ascii", "replace").strip()
    if rc != 0 or len(tree) != 40:
        return ["checkout-binding commit tree unavailable"], notes
    rc, raw, _ = _git_raw("ls-tree", "-r", "-z", full, "--", "web-next")
    if rc != 0:
        return ["checkout-binding git ls-tree failed"], notes
    expected = {}
    for row in raw.split(b"\0"):
        if not row:
            continue
        meta, rel = row.split(b"\t", 1)
        mode, kind, oid = meta.decode("ascii").split()
        path = rel.decode("utf-8", "strict")
        if not path.startswith("web-next/") or kind != "blob" or mode not in ("100644", "100755"):
            errors.append(f"checkout-binding unsupported tracked entry: {path}")
            continue
        expected[path] = oid
    if not expected:
        return ["checkout-binding empty tracked web-next selection"], notes
    actual = {}
    for item in sorted(tree_root.rglob("*")):
        rel = item.relative_to(tree_root).as_posix()
        if item.is_symlink():
            errors.append(f"checkout-binding symlink not allowed: web-next/{rel}")
            continue
        if item.is_file():
            actual["web-next/" + rel] = item
    for path in sorted(set(expected) - set(actual)):
        errors.append(f"checkout-binding missing tracked file: {path}")
    for path in sorted(set(actual) - set(expected)):
        errors.append(f"checkout-binding extra untracked file: {path}")
    crlf_transformed = 0
    for path in sorted(set(expected) & set(actual)):
        rc, blob, _ = _git_raw("cat-file", "blob", expected[path])
        if rc != 0:
            errors.append(f"checkout-binding git blob unavailable: {path}")
            continue
        data = actual[path].read_bytes()
        if data == blob:
            continue
        if line_endings == "checkout" and data == blob.replace(b"\n", b"\r\n"):
            crlf_transformed += 1
            continue
        errors.append(f"checkout-binding blob mismatch ({line_endings}): {path}")
    if not errors:
        notes.append(
            f"checkout-binding ok commit={full} tree={tree} mode={line_endings} "
            f"files={len(expected)} crlf_transformed={crlf_transformed} read_only=true")
    return errors, notes


def _validate_export_file(rel, p, errors):
    """Apply the same tracked-file directory/artifact/secret rules on an export tree."""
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
    if size > MAX_MIB * 1048576:
        errors.append(f"file > {MAX_MIB:g} MiB: {rel} ({size / 1048576:.2f} MiB)")
    if is_text(p):
        text = p.read_bytes().decode("utf-8", "replace")
        for idx, line in enumerate(text.splitlines(), 1):
            scrubbed = LOOPBACK_RE.sub("", line)
            for kind, rx in SECRET_PATTERNS:
                if rx.search(scrubbed):
                    errors.append(f"{kind}: {rel}:{idx}: {line.strip()[:120]}")


def _check_export_package(tree_root, errors):
    pkg_path = tree_root / "package.json"
    lock_path = tree_root / "package-lock.json"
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
                target = tree_root / m.group(1)
                if not target.is_file():
                    errors.append(f"npm script '{name}' references missing local file: {m.group(1)}")


def check_export_tree(tree_root, commit, line_endings):
    """Explicit commit binding path: fixed Git tree + explicit export root only.

    Does not call git ls-files or read a worktree, so it works against a bare
    repository. Keeps directory/artifact/secret/package readiness checks on the
    exported tree plus exact tracked-file/companion binding.
    """
    bind_errors, notes = check_checkout_binding(commit, tree_root, line_endings)
    errors = list(bind_errors)
    files = []
    total = 0
    for item in sorted(tree_root.rglob("*")):
        if item.is_symlink():
            continue
        if item.is_file():
            rel = "web-next/" + item.relative_to(tree_root).as_posix()
            files.append(rel)
            _validate_export_file(rel, item, errors)
            total += item.stat().st_size
    _check_export_package(tree_root, errors)
    print(f"web-next files: {len(files)}, total {total / 1024:.1f} KiB")
    for e in errors:
        print(f"ERROR: {e}")
    for note in notes:
        print(f"NOTE: {note}")
    if not errors:
        print("OK: web-next export gate passed")
    return errors, notes


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="web-next pre-commit/pre-merge gate (read-only)")
    ap.add_argument("--repo", type=Path, default=None,
                    help="override repository root (worktree root or bare repository for --commit)")
    ap.add_argument("--tree", type=Path, default=None,
                    help="materialized web-next export/checkout root for --commit binding")
    ap.add_argument("--commit", default=None,
                    help="with --tree: verify exact tracked blobs of this commit (read-only)")
    ap.add_argument("--line-endings", dest="lineEndings", choices=("raw", "checkout"), default=None,
                    help="explicit boundary for --commit: raw byte-exact export or checkout LF->CRLF")
    args = ap.parse_args()
    if args.repo is not None:
        REPO = args.repo.resolve()
    if args.commit or args.lineEndings:
        errs = []
        if not args.commit:
            msg = "checkout-binding --line-endings requires --commit"
            errs.append(msg); print("ERROR: " + msg)
        elif args.tree is None:
            msg = "checkout-binding --commit requires --tree <export-dir>"
            errs.append(msg); print("ERROR: " + msg)
        elif args.lineEndings is None:
            msg = "checkout-binding --commit requires explicit --line-endings raw|checkout"
            errs.append(msg); print("ERROR: " + msg)
        else:
            errs, _notes = check_export_tree(args.tree.resolve(), args.commit, args.lineEndings)
        sys.exit(1 if errs else 0)
    errs, _ = check()
    sys.exit(1 if errs else 0)
