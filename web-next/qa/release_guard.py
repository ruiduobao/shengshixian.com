#!/usr/bin/env python3
"""Check the local dist directory without displaying file contents.

Run: python qa/release_guard.py
Exit codes: 0 clean, 1 findings or incomplete scan, 2 dist missing.
The scan never follows links or reads files identified as sensitive by name.
"""

import os
from pathlib import Path
import re
import stat
import sys

ROOT = Path(__file__).resolve().parent.parent
DIST = ROOT / "dist"
TEXT_EXTENSIONS = {".html", ".htm", ".js", ".mjs", ".cjs", ".css", ".json", ".map", ".txt", ".xml", ".svg", ".webmanifest", ".yaml", ".yml", ".toml"}
MAX_TEXT_BYTES = 16 * 1024 * 1024
DATABASE_EXTENSIONS = {".sqlite", ".sqlite3", ".db", ".db3", ".s3db"}
TOOL_EXTENSIONS = {".py", ".pyc", ".pyo", ".sh", ".bat", ".cmd", ".ps1", ".exe", ".dll"}
SENSITIVE_NAMES = re.compile(r"(?i)(?:^|[._-])(?:credentials?|secrets?|passwords?|private[._-]?key|proposals?|提案|议案)(?:$|[._-])")
WINDOWS_PATH = re.compile(r"(?i)(?<![a-z0-9])(?:[a-z]:[\\/](?:users|documents and settings|地理所)[\\/]|[a-z]:\\(?:[^\\\s\"'<>]+\\){1,})")
UNIX_PATH = re.compile(r"(?<![a-z0-9])/(?:home|Users|root)/[^/\s\"'<>]+/")
PRIVATE_KEY = re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----")
# Require a literal value and avoid common documentation placeholders.
SECRET = re.compile(r"(?i)(?:[\"']?(?:password|passwd|pwd|api[_-]?key|access[_-]?token|client[_-]?secret|secret[_-]?key)[\"']?)\s*[:=]\s*[\"']([^\"'\r\n]{8,})[\"']")
PLACEHOLDER = re.compile(r"(?i)^(?:your[-_ ]|example|dummy|placeholder|changeme|replace|test[-_ ]|<|\$\{|\*+|x{4,}|redacted|none|null)")
PROPOSAL_CONTENT = re.compile(r'(?i)["\'](?:proposals?|提案|议案)["\']\s*:\s*\[\s*\{')


def display_name(relative):
    # Escape controls and suppress names that themselves resemble credentials.
    parts = []
    for part in relative.parts:
        if SECRET.search(part) or PRIVATE_KEY.search(part):
            part = "[redacted-name]"
        parts.append(part.encode("unicode_escape").decode("ascii"))
    return "/".join(parts)


def name_reason(path):
    name = path.name.lower()
    suffix = path.suffix.lower()
    if name == ".env" or name.startswith(".env."):
        return "environment file"
    if suffix in DATABASE_EXTENSIONS or re.search(r"(?i)\.(?:sqlite3?|db3?)(?:-wal|-shm|-journal)$", name):
        return "database file"
    if suffix in {".pem", ".key", ".p12", ".pfx", ".keystore"} or SENSITIVE_NAMES.search(name):
        return "sensitive or proposal data filename"
    if suffix in TOOL_EXTENSIONS or name in {"package-lock.json", "package.json", "vite.config.js"}:
        return "build or executable tool file"
    return None


def main():
    if not DIST.exists():
        print("dist: missing; build the project before running this check")
        return 2
    if DIST.is_symlink() or (hasattr(os.path, "isjunction") and os.path.isjunction(DIST)) or not DIST.is_dir():
        print("dist: not a regular directory")
        return 1
    findings = []

    def report(path, reason):
        findings.append((display_name(path.relative_to(DIST)), reason))

    def walk_error(_error):
        # Do not print exception messages: they may contain machine paths.
        findings.append(("[directory]", "directory could not be read"))

    for current, dirs, files in os.walk(DIST, topdown=True, followlinks=False, onerror=walk_error):
        base = Path(current)
        dirs.sort()
        files.sort()
        keep = []
        for name in dirs:
            path = base / name
            if name.lower() == "legacy":
                continue
            if path.is_symlink() or (hasattr(os.path, "isjunction") and os.path.isjunction(path)):
                report(path, "linked directory not scanned")
            elif name.lower() in {"tools", "server", "__pycache__", ".git", "node_modules"}:
                report(path, "development or tool directory")
            else:
                keep.append(name)
        dirs[:] = keep
        for name in files:
            path = base / name
            try:
                info = path.lstat()
                if not stat.S_ISREG(info.st_mode) or (hasattr(os.path, "isjunction") and os.path.isjunction(path)):
                    report(path, "link or non-regular file not scanned")
                    continue
                reason = name_reason(path)
                if reason:
                    report(path, reason)
                    continue
                if path.suffix.lower() not in TEXT_EXTENSIONS:
                    continue
                if info.st_size > MAX_TEXT_BYTES:
                    report(path, "text file exceeds scan size limit")
                    continue
                with path.open("rb") as stream:
                    data = stream.read(MAX_TEXT_BYTES + 1)
                if len(data) > MAX_TEXT_BYTES:
                    report(path, "text file exceeds scan size limit")
                    continue
                text = data.decode("utf-8", errors="replace")
                if WINDOWS_PATH.search(text) or UNIX_PATH.search(text):
                    report(path, "machine-private path pattern")
                if PRIVATE_KEY.search(text):
                    report(path, "private key pattern")
                if any(not PLACEHOLDER.match(match.group(1).strip()) for match in SECRET.finditer(text)):
                    report(path, "credential assignment pattern")
                # 维护批次名仅供内部核验，不应进入界面、年度页和用户文件名。
                if path.suffix in {'.js', '.html'} and re.search(r'neilingding-island|内伶仃岛归属修正|_NLD\.gpkg', text, re.I):
                    report(path, 'internal revision label')
                if PROPOSAL_CONTENT.search(text):
                    report(path, "proposal record pattern")
            except OSError:
                report(path, "file could not be inspected")

    for name, reason in sorted(findings):
        print(f"{name}: {reason}")
    if findings:
        print(f"FAIL: {len(findings)} finding(s); legacy directories excluded")
        return 1
    print("PASS: dist inspected; legacy directories excluded")
    return 0


if __name__ == "__main__":
    sys.exit(main())
