#!/usr/bin/env python3
"""Read-only Cloudflare environment preflight for CTAmap web-next.

Reads runtime/cloudflare.env or environment variables for only
CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN.  All requests are GETs to
https://api.cloudflare.com; redirects are refused.  Output reports only
present/missing flags and never prints credentials or full IDs.
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import ssl
import sys
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ENV_FILE = ROOT / "runtime" / "cloudflare.env"
API_PREFIX = "https://api.cloudflare.com/client/v4"
ACCOUNT_SUFFIX = "40c9"
PROJECT = "shengshixian"
CUSTOM_DOMAIN = "www.shengshixian.com"
CREDENTIAL_KEYS = ("CLOUDFLARE_ACCOUNT_ID", "CLOUDFLARE_API_TOKEN")


class RedirectRefused(RuntimeError):
    pass


def validate_url(url: str) -> None:
    parsed = urllib.parse.urlsplit(url)
    if (
        parsed.scheme != "https"
        or parsed.hostname != "api.cloudflare.com"
        or parsed.port not in (None, 443)
        or parsed.username
        or parsed.password
        or not parsed.path.startswith("/client/v4/")
    ):
        raise ValueError("blocked non-official URL")


def _http_get(url: str, token: str, connection_factory) -> tuple[int, object]:
    validate_url(url)
    parsed = urllib.parse.urlsplit(url)
    target = parsed.path + (("?" + parsed.query) if parsed.query else "")
    conn = connection_factory()
    try:
        conn.request("GET", target, headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "User-Agent": "ctamap-readonly-preflight",
        })
        response = conn.getresponse()
        body = response.read(2_000_000)
        if 300 <= response.status < 400:
            raise RedirectRefused("redirect refused")
        try:
            data = json.loads(body)
        except (ValueError, UnicodeDecodeError):
            data = None
        return response.status, data
    finally:
        conn.close()


def default_get(url: str, token: str):
    def factory():
        return http.client.HTTPSConnection(
            "api.cloudflare.com", 443, timeout=15,
            context=ssl.create_default_context(),
        )
    return _http_get(url, token, factory)


def load_credentials(env_file: Path, environ) -> tuple[str, str]:
    values: dict[str, str] = {}
    if env_file.is_file():
        try:
            text = env_file.read_text(encoding="utf-8")
        except OSError:
            text = ""
        for raw in text.splitlines():
            line = raw.strip()
            if line.startswith("export "):
                line = line[7:].strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            if key in CREDENTIAL_KEYS:
                values[key] = value.strip().strip('"').strip("'")
    for key in CREDENTIAL_KEYS:
        if not values.get(key) and environ.get(key):
            values[key] = environ[key].strip()
    return values.get(CREDENTIAL_KEYS[0], ""), values.get(CREDENTIAL_KEYS[1], "")


def _walk_bindings(node, field: str) -> list[dict]:
    found: list[dict] = []
    stack = [node]
    while stack:
        current = stack.pop()
        if isinstance(current, dict):
            for key, value in current.items():
                if key == field and isinstance(value, list):
                    found.extend(item for item in value if isinstance(item, dict))
                if isinstance(value, (dict, list)):
                    stack.append(value)
        elif isinstance(current, list):
            stack.extend(current)
    return found


def _binding_match(node, field: str, binding: str):
    for item in _walk_bindings(node, field):
        if item.get("binding") == binding or item.get("name") == binding:
            return item
    return None


def run(env_file=DEFAULT_ENV_FILE, environ=None, get=default_get, out=sys.stdout) -> int:
    account, token = load_credentials(
        Path(env_file), os.environ if environ is None else environ
    )
    if not account or not token:
        print("凭据: 缺失（CLOUDFLARE_ACCOUNT_ID/CLOUDFLARE_API_TOKEN 未就绪），未执行预检。", file=out)
        return 2
    if not account.lower().endswith(ACCOUNT_SUFFIX):
        print(f"目标账户尾号{ACCOUNT_SUFFIX}: 不匹配；未执行预检。", file=out)
        return 1

    base = f"{API_PREFIX}/accounts/{urllib.parse.quote(account, safe='')}"

    def call(path: str):
        try:
            status, body = get(f"{base}/{path}", token)
        except Exception:
            return False, None
        if status != 200 or not isinstance(body, dict) or body.get("success") is not True:
            return False, None
        return True, body.get("result")

    pages_ok, project = call(f"pages/projects/{PROJECT}")
    domains_ok, domains = call(f"pages/projects/{PROJECT}/domains")
    domain_ok = bool(
        domains_ok
        and isinstance(domains, list)
        and any(
            isinstance(item, dict)
            and str(item.get("name") or item.get("domain") or "").lower() == CUSTOM_DOMAIN
            and str(item.get("status") or "active").lower() == "active"
            for item in domains
        )
    )

    d1_ok, d1_data = call("d1/database")
    r2_ok, r2_data = call("r2/buckets")
    access_ok, _ = call("access/apps")

    d1_ids: set[str] = set()
    d1_names: set[str] = set()
    if d1_ok and isinstance(d1_data, list):
        for database in d1_data:
            if not isinstance(database, dict):
                continue
            for key in ("uuid", "id"):
                if database.get(key):
                    d1_ids.add(str(database[key]))
            if database.get("name"):
                d1_names.add(str(database["name"]))

    r2_names: set[str] = set()
    if r2_ok:
        buckets = r2_data.get("buckets", []) if isinstance(r2_data, dict) else r2_data
        if isinstance(buckets, list):
            for bucket in buckets:
                if isinstance(bucket, dict) and bucket.get("name"):
                    r2_names.add(str(bucket["name"]))
                elif isinstance(bucket, str):
                    r2_names.add(bucket)

    d1_entry = _binding_match(project, "d1_databases", "DB") if pages_ok else None
    r2_entry = _binding_match(project, "r2_buckets", "DATA") if pages_ok else None
    d1_target = str(
        d1_entry.get("database_id") or d1_entry.get("id") or d1_entry.get("database") or ""
    ) if d1_entry else ""
    r2_target = str(
        r2_entry.get("bucket_name") or r2_entry.get("bucket") or ""
    ) if r2_entry else ""
    d1_binding = bool(
        d1_entry and d1_ok
        and (not d1_target or d1_target in d1_ids or d1_target in d1_names)
    )
    r2_binding = bool(
        r2_entry and r2_ok and (not r2_target or r2_target in r2_names)
    )

    flags = [
        (f"Pages项目{PROJECT}", pages_ok),
        (f"自定义域{CUSTOM_DOMAIN}", domain_ok),
        ("Pages绑定D1 DB", d1_binding),
        ("Pages绑定R2 DATA", r2_binding),
        ("D1读取权限", d1_ok),
        ("R2读取权限", r2_ok),
        ("Access读取权限", access_ok),
    ]
    print(f"目标账户尾号{ACCOUNT_SUFFIX}: 匹配", file=out)
    for label, present in flags:
        print(f"{label}: {'具备' if present else '缺失'}", file=out)
    print("写权限: 未验证（只读预检不测试或推断）", file=out)
    missing = [label for label, present in flags if not present]
    print("缺项: " + ("无" if not missing else "; ".join(missing)), file=out)
    return 0 if not missing else 1


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Read-only Cloudflare environment preflight")
    parser.add_argument("--env-file", type=Path, default=DEFAULT_ENV_FILE)
    args = parser.parse_args(argv)
    return run(env_file=args.env_file)


if __name__ == "__main__":
    raise SystemExit(main())
