#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""独立小工具：在真实 Vite 构建的本地 dist 副本中增设隔离“研究勘误”入口 + 白名单清单。

适配实际构建：dist 只需 index.html + assets/（Vite 产物），不要求也不创建
changes/index.html 或 local-test.html 等假 Vue 页面。真实 SPA 由 /changes/ 提供。

默认关闭：必须显式 --local-test；必须显式提供 dist 之外的真实生成目录 --generated-dir；
可用 --changes-index 指向外部冻结 changes/index.json（不复制入 dist/Git，只记 SHA-256）。
只向 dist 副本添加：
  research-errata/index.html
  research-errata/manifest.json
不改 dist/index.html、assets、changes/index.json，不产出自动发布对象。

用法：
  python -I -B -X utf8 add_local_errata_entry.py --local-test \
    --dist-dir <Vite dist 副本> --generated-dir <外部真实生成目录> \
    [--changes-index <冻结 changes/index.json>] [--json]
"""
from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any

HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
EVENT_RE = re.compile(r"^EV_[A-Za-z0-9_]{3,60}$")
REV_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,120}$")
DETAIL_RE = re.compile(r"^review/(EV_[A-Za-z0-9_]{3,60})/([A-Za-z0-9][A-Za-z0-9._-]{2,120})/index\.html$")
TITLE_RE = re.compile(r"<title>(.*?)</title>", re.S)
MISSING_FIELDS_RE = re.compile(r"缺结构化对象绑定字段：([^<；\n]+)")
HOST_PATH_RE = re.compile(r"(?i)(?<![A-Za-z0-9])[A-Za-z]:[\\/]|\\\\[^\\\s]+\\|@(?:work|geo_ctamap|mainline_repo|f_root)/|/(?:Users|home)/[^/\s]+/|(?:^|[\s\"'=(:\[])/(?:d|e|f|z|c)/")
ACTIVE_HTML_RE = re.compile(r"(?i)<\s*(?:script|iframe|object|embed|base)\b|\bon(?:load|error|click)\s*=|(?:href|src)\s*=\s*[\"']\s*(?:javascript|file|data):")


class LocalErrataError(Exception):
    """默认关闭/路径/生成页校验错误。"""


def sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(path.read_bytes())


def _within(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def _safe_rel(rel: Any) -> bool:
    if not isinstance(rel, str) or not rel or len(rel) > 300:
        return False
    if "\\" in rel or rel.startswith("/") or re.match(r"(?i)^[a-z]:", rel):
        return False
    if any(seg in ("", ".", "..") for seg in rel.split("/")):
        return False
    return not any(ord(ch) < 32 for ch in rel)


def _extract_links(index_html: str) -> list[str]:
    links: list[str] = []
    for raw in re.findall(r'''href=["']([^"']+)["']''', index_html):
        href = html.unescape(raw)
        if href.startswith("#") or href.startswith("http://") or href.startswith("https://"):
            continue
        links.append(href)
    return links


def _check_generated_html(text: str) -> None:
    decoded = html.unescape(text)
    if HOST_PATH_RE.search(decoded):
        raise LocalErrataError("生成页面含宿主机路径，拒绝纳入本地入口")
    if ACTIVE_HTML_RE.search(decoded):
        raise LocalErrataError("生成页面含活动内容，拒绝纳入本地入口")


def _atomic_write(path: Path, raw: bytes) -> None:
    # 原子替换，避免沿现有硬链接写入其他文件。
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.errata-', delete=False) as fh:
            temp_path = Path(fh.name)
            fh.write(raw)
        os.replace(temp_path, path)
    finally:
        if temp_path is not None and temp_path.exists():
            temp_path.unlink()


def _item_state(text: str) -> str:
    if "独立审签状态：已核验" in text:
        return "verified"
    if "独立审签状态：文件级通过，但字段不足" in text:
        return "insufficient"
    raise LocalErrataError("生成详情页不含可识别的独立审签状态（已核验/字段不足）")


def _missing_object_fields(text: str) -> list[str]:
    m = MISSING_FIELDS_RE.search(text)
    if not m:
        return []
    out = [x.strip() for x in m.group(1).split("、") if x.strip()]
    return [x for x in out if re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", x)]


def _snapshot(root: Path) -> dict[str, str]:
    return {p.relative_to(root).as_posix(): sha256_file(p) for p in sorted(root.rglob("*")) if p.is_file() and not p.is_symlink()}


def _validate_vite_dist(dist: Path) -> None:
    index = dist / "index.html"
    assets = dist / "assets"
    if index.is_symlink() or not index.is_file():
        raise LocalErrataError("dist 副本缺少 index.html（真实 Vite 构建产物）")
    if assets.is_symlink() or not assets.is_dir():
        raise LocalErrataError("dist 副本缺少 assets/ 目录（真实 Vite 构建产物）")
    if not any(p.is_file() and not p.is_symlink() for p in assets.rglob("*")):
        raise LocalErrataError("dist/assets/ 为空，不像实际 Vite 构建")


def add_entry(dist_dir: Path, generated_dir: Path, local_test: bool,
              changes_index: Path | str | None = None) -> dict[str, Any]:
    if not local_test:
        raise LocalErrataError("默认关闭：需显式 --local-test 才会在本地 dist 副本增设研究勘误入口")
    dist = Path(dist_dir).expanduser().resolve()
    gen = Path(generated_dir).expanduser().resolve()
    if not dist.is_dir():
        raise LocalErrataError("dist 副本目录不存在")
    if any(part.lower() in {'.git', 'public'} for part in dist.parts) or any((p / '.git').exists() for p in (dist, *dist.parents)):
        raise LocalErrataError("输出必须是 Git 工作树和 public 之外的本地 dist 副本")
    _validate_vite_dist(dist)
    if not gen.is_dir():
        raise LocalErrataError("外部生成目录不存在")
    if gen == dist or _within(gen, dist) or _within(dist, gen):
        raise LocalErrataError("--generated-dir 必须是 dist 副本之外的显式外部目录")

    # 公开事件索引：默认取 dist/changes/index.json（如有）；可用 --changes-index 显式外部冻结文件。
    ci_source = "absent"
    ci_path: Path | None = None
    if changes_index is not None:
        supplied_index = Path(changes_index).expanduser()
        if supplied_index.is_symlink() or not supplied_index.is_file():
            raise LocalErrataError("--changes-index 不是存在的普通文件")
        ci_path = supplied_index.resolve()
        ci_source = "explicit_external"
    elif (dist / "changes" / "index.json").is_file() and not (dist / "changes" / "index.json").is_symlink():
        ci_path = dist / "changes" / "index.json"
        ci_source = "dist_static"
    if ci_path is None:
        raise LocalErrataError("缺少 changes/index.json；请用 --changes-index 指定只读索引")
    ci_before = sha256_file(ci_path)

    target_dir = dist / "research-errata"
    target_entry = target_dir / "index.html"
    target_manifest = target_dir / "manifest.json"
    for p in (target_dir, target_entry, target_manifest):
        if p.is_symlink() or (hasattr(p, 'is_junction') and p.is_junction()):
            raise LocalErrataError("拒绝通过符号链接或联接写入 dist 副本")

    gen_index_path = gen / "index.html"
    if gen_index_path.is_symlink() or not gen_index_path.is_file():
        raise LocalErrataError("外部生成目录缺少 index.html")
    gen_index_bytes = gen_index_path.read_bytes()
    try:
        gen_index = gen_index_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise LocalErrataError("生成页不是 UTF-8") from exc
    _check_generated_html(gen_index)
    if "研究勘误与修订本地审阅" not in gen_index and "独立审签核验" not in gen_index:
        raise LocalErrataError("外部生成目录不是已核勘误生成页（缺少核验标记）")
    if "不进入公开站点" not in gen_index or "正式事件索引" not in gen_index:
        raise LocalErrataError("生成页缺少“不进入公开站点/正式事件索引”的隔离声明")

    hrefs = [h for h in _extract_links(gen_index) if DETAIL_RE.fullmatch(h)]
    if not hrefs:
        raise LocalErrataError("生成入口页未找到 review/EV_.../.../index.html 条目链接")
    if len(set(hrefs)) != len(hrefs):
        raise LocalErrataError("生成入口页存在重复条目链接")

    items: list[dict[str, Any]] = []
    whitelist: list[dict[str, Any]] = []
    seen: set[str] = set()
    for rel in hrefs:
        if not _safe_rel(rel):
            raise LocalErrataError("条目链接不是安全相对路径")
        m = DETAIL_RE.fullmatch(rel)
        if not m:
            raise LocalErrataError("条目链接格式非法")
        event_id, revision_root = m.group(1), m.group(2)
        if not EVENT_RE.fullmatch(event_id) or not REV_RE.fullmatch(revision_root):
            raise LocalErrataError("条目 event_id/revision_root 格式非法")
        if event_id in seen:
            raise LocalErrataError("重复 event_id：%s" % event_id)
        seen.add(event_id)
        src = gen / rel
        if src.is_symlink() or not src.is_file() or not _within(src, gen):
            raise LocalErrataError("生成详情文件缺失、越界或为符号链接：%s" % rel)
        raw = src.read_bytes()
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise LocalErrataError("生成详情页不是 UTF-8：%s" % rel) from exc
        _check_generated_html(text)
        state = _item_state(text)
        if state == "insufficient" and "字段不足" not in text:
            raise LocalErrataError("字段不足状态缺少提示文本：%s" % rel)
        title_m = TITLE_RE.search(text)
        title = html.unescape(title_m.group(1)).strip()[:160] if title_m else event_id
        route = "/research-errata/" + rel
        item: dict[str, Any] = {
            "event_id": event_id, "revision_root": revision_root, "state": state,
            "status_label": "已核验" if state == "verified" else "文件级通过·字段不足",
            "title": title, "route": route, "file": rel,
            "bytes": len(raw), "sha256": sha256_bytes(raw),
        }
        if state == "insufficient":
            missing_fields = _missing_object_fields(text)
            if not missing_fields:
                raise LocalErrataError("字段不足详情未列出缺失字段：%s" % rel)
            item["object_binding_missing"] = missing_fields
            item["insufficiency_preserved"] = True
        items.append(item)
        whitelist.append({"file": rel, "route": route, "bytes": len(raw), "sha256": sha256_bytes(raw)})

    main_match = re.search(r"<main\b[^>]*>", gen_index)
    if not main_match:
        raise LocalErrataError("生成入口页缺少预期 main 容器")
    banner = (
        '<div class="local-test-mode-banner" role="note" style="max-width:1160px;margin:16px auto 0;'
        'padding:10px 14px;border:1px dashed #075e59;border-radius:8px;background:#f2fbf9;color:#142b36;'
        'font:13px/1.6 system-ui,sans-serif">本地测试模式（仅本机回环 127.0.0.1 / localhost / ::1） · '
        '研究勘误独立入口，不计入公开事件索引，不代表与现代公开事件相同；入口与真实 Vite SPA /changes/ '
        '的本地构建开关呼应（/research-errata/），外部生成目录由 --generated-dir 显式提供。</div>\n'
    )
    entry_html = gen_index[:main_match.start()] + banner + gen_index[main_match.start():]
    if "本地测试模式" not in entry_html:
        raise LocalErrataError("本地测试横幅未写入")
    entry_bytes = entry_html.encode("utf-8")
    entry_sha = sha256_bytes(entry_bytes)

    before_dist = _snapshot(dist)
    target_dir.mkdir(parents=True, exist_ok=True)
    _atomic_write(target_entry, entry_bytes)
    manifest: dict[str, Any] = {
        "schema": "ctamap.local-research-errata.manifest.v2",
        "mode": "local-test",
        "local_test_only": True,
        "loopback_only": True,
        "publish_allowed": False,
        "generated_dir_external": True,
        "generated_dir_value_included": False,
        "public_event_index_modified": False,
        "vite_spa": {
            "spa_route": "/changes/",
            "static_assets_prefix": "/assets/",
            "changes_index_route": "/changes/index.json",
            "dist_entry": "index.html",
            "fake_changes_pages_required": False,
        },
        "entry": "research-errata/index.html",
        "entry_route": "/research-errata/",
        "entry_sha256": entry_sha,
        "generated_index_sha256": sha256_bytes(gen_index_bytes),
        "public_event_index": {
            "path": "/changes/index.json",
            "present": ci_path is not None,
            "source": ci_source,
            "external_not_copied": ci_source == "explicit_external",
            "before_sha256": ci_before,
            "after_sha256": ci_before,
            "unchanged": True,
        },
        "items": items,
        "whitelist": whitelist,
        "notices": [
            "Local test only; default off; loopback only; no auto publish objects.",
            "Served beside real Vite SPA /changes/ and static /assets/; no fake Changes HTML.",
            "Isolated from public event index; research errata are not modern public events.",
            "Leshan insufficient-field notice is preserved in entry/detail pages.",
        ],
    }
    _atomic_write(target_manifest, (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))

    after_dist = _snapshot(dist)
    after_ci = sha256_file(ci_path) if ci_path is not None else None
    if after_ci != ci_before:
        raise LocalErrataError("公开事件索引 changes/index.json 发生变化，已中止")
    allowed_new = {"research-errata/index.html", "research-errata/manifest.json"}
    for rel, old in before_dist.items():
        if rel in allowed_new:
            continue
        if after_dist.get(rel) != old:
            raise LocalErrataError("既有 dist 文件被意外改动：%s" % rel)
    return {
        "ok": True,
        "mode": "local-test",
        "local_test_only": True,
        "dist_dir": str(dist_dir),
        "entry_sha256": entry_sha,
        "manifest_sha256": sha256_file(target_manifest),
        "items": items,
        "added": ["research-errata/index.html", "research-errata/manifest.json"],
        "public_event_index_unchanged": True,
        "public_event_index_sha256": after_ci,
        "public_event_index_source": ci_source,
        "existing_dist_files_unchanged": True,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="在真实 Vite dist 副本增设隔离研究勘误入口+白名单清单（默认关闭；不建假 Changes 页面）"
    )
    parser.add_argument("--dist-dir", required=True, help="Vite 构建 dist 副本（含 index.html + assets/）")
    parser.add_argument("--generated-dir", required=True, help="显式外部真实生成目录（dist 之外）")
    parser.add_argument("--changes-index", default=None, help="可选：外部冻结 changes/index.json（只读，不复制）")
    parser.add_argument("--local-test", action="store_true", help="显式启用本机测试模式（默认关闭）")
    parser.add_argument("--json", action="store_true", help="输出 JSON 摘要")
    args = parser.parse_args(argv)
    try:
        res = add_entry(Path(args.dist_dir), Path(args.generated_dir), args.local_test,
                        Path(args.changes_index) if args.changes_index else None)
    except LocalErrataError as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        else:
            print("未启用/未写入：%s" % exc, file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print("已在 Vite dist 副本增设隔离研究勘误入口（默认关闭；仅 --local-test；不写公开事件索引）：")
        print("  research-errata/index.html sha256=%s" % res["entry_sha256"])
        print("  research-errata/manifest.json sha256=%s" % res["manifest_sha256"])
        for it in res["items"]:
            print("  - %s / %s：%s" % (it["event_id"], it["revision_root"], it["status_label"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
